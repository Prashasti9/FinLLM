"""Supervised transaction classifier (XGBoost), tracked and registered with MLflow.

Labels: the answer key of other simulated banks (seeds 1-8 to train, 9 to pick the alert threshold).
Test: this bank (the pipeline's data, seed 42), which the model never sees during training.
In production the labels would come from analysts' decisions on past alerts (task 5).

    finllm train            train, evaluate against the rules + anomaly model, log to MLflow
    mlflow ui --backend-store-uri sqlite:///data/mlflow.db      browse the runs
"""
import argparse

import mlflow
import numpy as np
import pandas as pd
from sklearn.metrics import average_precision_score, precision_recall_curve
from xgboost import XGBClassifier

from finllm import config
from finllm.detection import detect
from finllm.detection.simulate import generate
from finllm.storage import db

MLFLOW_URI = f"sqlite:///{config.BASE_DIR / 'data' / 'mlflow.db'}"
ARTIFACTS = (config.BASE_DIR / "mlruns").as_uri()
EXPERIMENT = "finllm-transaction-classifier"
MODEL_NAME = "finllm-txn-classifier"
TRAIN_SEEDS = list(range(1, 9))
VALID_SEED = 9
MIN_PRECISION = 0.9      # alert threshold: highest recall on the validation bank with precision >= 90%
FEEDBACK_WEIGHT = 5      # an analyst label counts 5x a simulated-bank label: it is this bank, and it is checked
HOLDOUT_FROM = "2026-08-15"   # retraining uses labels before this date; both models are compared after it
REFERENCE_FILE = config.BASE_DIR / "data" / "models" / "reference_features.joblib"

TYPES = ["payment", "transfer", "deposit", "withdrawal"]
CHANNELS = ["card", "online", "branch", "atm", "wire"]
FEATURES = (["log_amount", "log_ratio", "tx_last_hour", "days_since_last", "night", "big_out_7d",
             "near_threshold", "near_threshold_7d", "new_recipient", "foreign", "round_amount", "payments_7d"]
            + [f"type_{t}" for t in TYPES] + [f"channel_{c}" for c in CHANNELS])


def features(df):
    """Behavioural features per transaction, using each customer's past only."""
    df = detect.add_features(df.sort_values(["timestamp", "txn_id"]).reset_index(drop=True))
    df["payments_7d"] = 0
    for _, idx in df.groupby("customer_id").groups.items():
        pay = df.loc[idx][df.loc[idx, "type"].eq("payment")]
        if len(pay):
            df.loc[pay.index, "payments_7d"] = detect.count_in_window(pay["timestamp"], np.timedelta64(7, "D"))
    out = pd.DataFrame({
        "log_amount": np.log1p(df["amount"]),
        "log_ratio": np.log(df["amount_ratio"].clip(lower=1e-3)),
        "tx_last_hour": df["tx_last_hour"],
        "days_since_last": df["days_since_last"],
        "night": (df["hour"] < 6).astype(int),
        "big_out_7d": df["big_out_7d"],
        "near_threshold": df["near_threshold"].astype(int),
        "near_threshold_7d": df["near_threshold_7d"],
        "new_recipient": df["new_recipient"].astype(int),
        "foreign": df["foreign"].astype(int),
        "round_amount": (df["amount"] % 50 == 0).astype(int),
        "payments_7d": df["payments_7d"],
    })
    for t in TYPES:
        out[f"type_{t}"] = df["type"].eq(t).astype(int)
    for c in CHANNELS:
        out[f"channel_{c}"] = df["channel"].eq(c).astype(int) if "channel" in df else 0
    return df, out[FEATURES]


def bank(seed):
    df, _ = generate(seed)
    df, X = features(df)
    return df, X, df["pattern"].ne("normal").astype(int)


def this_bank():
    """The pipeline's own data and answer key (never used for training)."""
    tx = detect.load()
    truth = db.load_table("answer_key")
    df, X = features(tx)
    y = df["txn_id"].map(truth.set_index("txn_id")["pattern"]).ne("normal").astype(int)
    return df, X, y


def baseline_flags(test_df):
    """Rules + anomaly model on this bank, without the supervised model."""
    scored = detect.score(detect.load(), detect.load_anomaly_model(), None)
    return test_df["txn_id"].isin(scored.loc[scored["flagged"], "txn_id"]).to_numpy()


def pick_threshold(y, prob, min_precision=MIN_PRECISION):
    precision, recall, thresholds = precision_recall_curve(y, prob)
    ok = precision[:-1] >= min_precision
    if not ok.any():
        return 0.5
    best = np.argmax(np.where(ok, recall[:-1], -1))
    return float(thresholds[best])


def scores(y, flagged, customers):
    tp = int((flagged & (y == 1)).sum())
    caught = set(customers[(y == 1) & flagged])
    return {"precision": tp / max(int(flagged.sum()), 1), "recall": tp / max(int(y.sum()), 1),
            "false_alarms": int((flagged & (y == 0)).sum()),
            "customers_caught": len(caught), "customers_suspicious": customers[y == 1].nunique()}


def champion_pr_auc(client):
    try:
        mv = client.get_model_version_by_alias(MODEL_NAME, "champion")
        return float(client.get_run(mv.run_id).data.metrics["test_pr_auc"])
    except Exception:
        return None


def train(params=None):
    params = {"n_estimators": 300, "max_depth": 4, "learning_rate": 0.05, "subsample": 0.9,
              "colsample_bytree": 0.9, "min_child_weight": 1, **(params or {})}
    parts = [bank(s) for s in TRAIN_SEEDS]
    X_train = pd.concat([p[1] for p in parts], ignore_index=True)
    y_train = pd.concat([p[2] for p in parts], ignore_index=True)
    _, X_valid, y_valid = bank(VALID_SEED)
    test_df, X_test, y_test = this_bank()

    params["scale_pos_weight"] = round(float((y_train == 0).sum() / max((y_train == 1).sum(), 1)), 1)
    model = XGBClassifier(**params, eval_metric="aucpr", random_state=42)
    model.fit(X_train, y_train)

    threshold = pick_threshold(y_valid, model.predict_proba(X_valid)[:, 1])
    prob = model.predict_proba(X_test)[:, 1]
    flagged = prob >= threshold
    m = scores(y_test, flagged, test_df["customer_id"])
    m["pr_auc"] = float(average_precision_score(y_test, prob))

    # baseline: rules + anomaly model (no supervised model) on the same transactions
    baseline = baseline_flags(test_df)
    b = scores(y_test, baseline, test_df["customer_id"])
    combined = scores(y_test, baseline | flagged, test_df["customer_id"])

    test_df = test_df.assign(pattern=test_df["txn_id"].map(db.load_table("answer_key").set_index("txn_id")["pattern"]))
    by_pattern = {p: f"{int(flagged[(test_df.pattern == p).to_numpy()].sum())}/{int((test_df.pattern == p).sum())}"
                  for p in sorted(test_df.pattern.unique()) if p != "normal"}

    client = _mlflow()
    previous = champion_pr_auc(client)
    with mlflow.start_run() as run:
        mlflow.log_params({**params, "train_seeds": ",".join(map(str, TRAIN_SEEDS)), "valid_seed": VALID_SEED,
                           "train_rows": len(X_train), "train_positives": int(y_train.sum()),
                           "threshold": round(threshold, 4), "min_precision": MIN_PRECISION})
        mlflow.log_metrics({f"test_{k}": v for k, v in m.items()})
        mlflow.log_metrics({f"baseline_{k}": v for k, v in b.items()})
        mlflow.log_metrics({f"combined_{k}": v for k, v in combined.items()})
        mlflow.log_dict(by_pattern, "recall_by_pattern.json")
        importance = pd.Series(model.feature_importances_, index=FEATURES).sort_values(ascending=False)
        mlflow.log_dict(importance.round(4).to_dict(), "feature_importance.json")
        info = mlflow.xgboost.log_model(model, name="model", input_example=X_test.head(3),
                                        registered_model_name=MODEL_NAME)
        version = info.registered_model_version
        promoted = previous is None or m["pr_auc"] > previous
        client.set_model_version_tag(MODEL_NAME, version, "threshold", f"{threshold:.4f}")
        client.set_model_version_tag(MODEL_NAME, version, "feedback_labels", "0")
        if promoted:
            client.set_registered_model_alias(MODEL_NAME, "champion", version)
            save_reference(X_train)

    print(f"MLflow run {run.info.run_id[:8]}, model {MODEL_NAME} version {version}"
          f"{' promoted to champion' if promoted else f' kept as challenger (champion PR-AUC {previous:.3f})'}")
    print(f"Trained on {len(TRAIN_SEEDS)} other simulated banks ({len(X_train):,} rows, {int(y_train.sum())} suspicious); "
          f"threshold {threshold:.3f} chosen on bank {VALID_SEED}; tested on this bank\n")
    print(f"{'':<26}{'precision':>10}{'recall':>8}{'false alarms':>14}{'customers':>11}")
    for name, s in [("Rules + anomaly model", b), ("Supervised model", m), ("Either", combined)]:
        print(f"{name:<26}{s['precision']:>10.0%}{s['recall']:>8.0%}{s['false_alarms']:>14}"
              f"{s['customers_caught']:>6}/{s['customers_suspicious']}")
    print(f"\nSupervised PR-AUC: {m['pr_auc']:.3f}")
    print("Supervised recall by pattern: " + ", ".join(f"{k} {v}" for k, v in by_pattern.items()))
    print("Top features: " + ", ".join(importance.index[:5]))
    return m, b, combined


_champion = {}


def save_reference(X):
    """Training feature sample that drift monitoring compares new days against."""
    import joblib
    REFERENCE_FILE.parent.mkdir(parents=True, exist_ok=True)
    joblib.dump(X.sample(min(len(X), 20000), random_state=42).reset_index(drop=True), REFERENCE_FILE)


def load_reference():
    """The saved training sample; built once from the simulated banks if missing."""
    import joblib
    if not REFERENCE_FILE.exists():
        save_reference(pd.concat([bank(s)[1] for s in TRAIN_SEEDS], ignore_index=True))
    return joblib.load(REFERENCE_FILE)


def _mlflow():
    mlflow.set_tracking_uri(MLFLOW_URI)
    if mlflow.get_experiment_by_name(EXPERIMENT) is None:
        mlflow.create_experiment(EXPERIMENT, artifact_location=ARTIFACTS)
    mlflow.set_experiment(EXPERIMENT)
    return mlflow.MlflowClient()


def feedback_rows(test_df, X_test, before):
    """This bank's transactions that analysts labeled, limited to transactions before the holdout."""
    con = db.connect()
    labels = pd.read_sql("SELECT txn_id, label, decided_by FROM analyst_labels WHERE txn_timestamp < ?",
                         con, params=(before,))
    con.close()
    keep = test_df["txn_id"].isin(labels["txn_id"]).to_numpy()
    y = test_df.loc[keep, "txn_id"].map(labels.set_index("txn_id")["label"]).astype(int)
    return X_test[keep].reset_index(drop=True), y.reset_index(drop=True), labels


def holdout_metrics(model, threshold, X, y, customers):
    prob = model.predict_proba(X)[:, 1]
    m = scores(y, prob >= threshold, customers)
    m["pr_auc"] = float(average_precision_score(y, prob)) if y.sum() else float("nan")
    return m


def is_better(challenger, champion):
    """Holdout rule: higher PR-AUC; on a tie (to 3 decimals), fewer false alarms, then higher recall.
    A challenger must beat the champion, not just match it."""
    if champion is None:
        return True
    key = lambda m: (round(m["pr_auc"], 3), -m["false_alarms"], round(m["recall"], 3))
    return key(challenger) > key(champion)


def history_guard(challenger_flags, champion_flags, labels):
    """Second rule, on the reviewed period before the holdout:
    - extra alerts: alerts on transactions not confirmed suspicious must not increase
      (each one is analyst work, and the holdout cannot see them);
    - reviewed false alarms: transactions analysts marked normal must not be flagged more often.
    Returns (passed, details). Flags are boolean arrays over the same transactions; labels is
    an array of 1 (confirmed), 0 (marked normal) or -1 (not reviewed)."""
    unconfirmed = labels != 1
    details = {"alerts_unconfirmed_challenger": int((challenger_flags & unconfirmed).sum()),
               "alerts_unconfirmed_champion": int((champion_flags & unconfirmed).sum()),
               "reviewed_normal_flagged_challenger": int((challenger_flags & (labels == 0)).sum()),
               "reviewed_normal_flagged_champion": int((champion_flags & (labels == 0)).sum())}
    passed = (details["alerts_unconfirmed_challenger"] <= details["alerts_unconfirmed_champion"]
              and details["reviewed_normal_flagged_challenger"] <= details["reviewed_normal_flagged_champion"])
    return passed, details


def retrain(params=None, holdout_from=HOLDOUT_FROM, trigger="manual"):
    """Retrain with analyst labels added to the simulated banks; promote only if better on the holdout."""
    params = {"n_estimators": 300, "max_depth": 4, "learning_rate": 0.05, "subsample": 0.9,
              "colsample_bytree": 0.9, "min_child_weight": 1, **(params or {})}
    parts = [bank(s) for s in TRAIN_SEEDS]
    X_banks = pd.concat([p[1] for p in parts], ignore_index=True)
    y_banks = pd.concat([p[2] for p in parts], ignore_index=True)
    _, X_valid, y_valid = bank(VALID_SEED)
    test_df, X_test, y_test = this_bank()
    X_fb, y_fb, labels = feedback_rows(test_df, X_test, holdout_from)

    X_train = pd.concat([X_banks, X_fb], ignore_index=True)
    y_train = pd.concat([y_banks, y_fb], ignore_index=True)
    weight = np.r_[np.ones(len(X_banks)), np.full(len(X_fb), FEEDBACK_WEIGHT)]
    params["scale_pos_weight"] = round(float((y_train == 0).sum() / max((y_train == 1).sum(), 1)), 1)
    model = XGBClassifier(**params, eval_metric="aucpr", random_state=42)
    model.fit(X_train, y_train, sample_weight=weight)
    threshold = pick_threshold(y_valid, model.predict_proba(X_valid)[:, 1])

    hold = (test_df["timestamp"] >= pd.Timestamp(holdout_from)).to_numpy()
    X_h, y_h, cust_h = X_test[hold], y_test[hold], test_df.loc[hold, "customer_id"]
    challenger = holdout_metrics(model, threshold, X_h, y_h, cust_h)
    champ = load_champion()
    champion = holdout_metrics(champ[0], champ[1], X_h, y_h, cust_h) if champ else None
    holdout_ok = is_better(challenger, champion)

    past = ~hold                                   # the reviewed period the holdout does not cover
    label_of = labels.set_index("txn_id")["label"] if len(labels) else pd.Series(dtype=int)
    past_labels = test_df.loc[past, "txn_id"].map(label_of).fillna(-1).astype(int).to_numpy()
    ch_flags = model.predict_proba(X_test[past])[:, 1] >= threshold
    cp_flags = (champ[0].predict_proba(X_test[past])[:, 1] >= champ[1]) if champ else np.zeros(len(ch_flags), bool)
    history_ok, history = history_guard(ch_flags, cp_flags, past_labels) if champ else (True, {})
    promoted = holdout_ok and history_ok
    reason = ("better on the holdout and no new alerts on reviewed history" if promoted else
              "not better on the holdout" if not holdout_ok else
              "adds alerts on the reviewed period before the holdout")

    client = _mlflow()
    with mlflow.start_run(run_name=f"retrain-{trigger}") as run:
        mlflow.set_tags({"trigger": trigger, "kind": "retrain", "decision": reason})
        mlflow.log_params({**params, "train_seeds": ",".join(map(str, TRAIN_SEEDS)), "valid_seed": VALID_SEED,
                           "feedback_labels": len(X_fb), "feedback_positive": int(y_fb.sum()),
                           "feedback_weight": FEEDBACK_WEIGHT, "holdout_from": holdout_from,
                           "threshold": round(threshold, 4), "champion_before": champ[2] if champ else "none"})
        mlflow.log_metrics({f"holdout_{k}": v for k, v in challenger.items()})
        if champion:
            mlflow.log_metrics({f"champion_holdout_{k}": v for k, v in champion.items()})
        mlflow.log_metric("promoted", int(promoted))
        if history:
            mlflow.log_metrics({f"history_{k}": v for k, v in history.items()})
        info = mlflow.xgboost.log_model(model, name="model", input_example=X_test.head(3),
                                        registered_model_name=MODEL_NAME)
        version = info.registered_model_version
        client.set_model_version_tag(MODEL_NAME, version, "threshold", f"{threshold:.4f}")
        client.set_model_version_tag(MODEL_NAME, version, "feedback_labels", str(len(X_fb)))
        if promoted:
            client.set_registered_model_alias(MODEL_NAME, "champion", version)
            save_reference(X_banks)
    _champion.clear()

    print(f"MLflow run {run.info.run_id[:8]} ({trigger}): version {version} "
          f"{'PROMOTED to champion' if promoted else 'kept as challenger'} ({reason})")
    print(f"Analyst labels used: {len(X_fb)} transactions before {holdout_from} "
          f"({int(y_fb.sum())} suspicious, {len(X_fb) - int(y_fb.sum())} false alarm), weight {FEEDBACK_WEIGHT}x")
    print(f"Holdout: this bank from {holdout_from} ({int(hold.sum())} transactions, {int(y_h.sum())} suspicious)\n")
    print(f"{'':<14}{'PR-AUC':>8}{'precision':>11}{'recall':>8}{'false alarms':>14}")
    for name, m in [(champ[2] if champ else "champion", champion), (f"xgb-v{version}", challenger)]:
        if m:
            print(f"{name:<14}{m['pr_auc']:>8.3f}{m['precision']:>11.0%}{m['recall']:>8.0%}{m['false_alarms']:>14}")
    if history:
        print(f"\nReviewed period before {holdout_from}:")
        print(f"  alerts not confirmed suspicious: champion {history['alerts_unconfirmed_champion']}, "
              f"new version {history['alerts_unconfirmed_challenger']}")
        print(f"  transactions analysts marked normal, still flagged: champion "
              f"{history['reviewed_normal_flagged_champion']}, new version {history['reviewed_normal_flagged_challenger']}")
    return {"version": version, "promoted": promoted, "challenger": challenger, "champion": champion,
            "feedback_labels": len(X_fb), "reason": reason, "history": history}


def load_champion():
    """(model, threshold, label) for the registered champion, or None if none is registered yet."""
    if "value" not in _champion:
        try:
            mlflow.set_tracking_uri(MLFLOW_URI)
            client = mlflow.MlflowClient()
            mv = client.get_model_version_by_alias(MODEL_NAME, "champion")
            model = mlflow.xgboost.load_model(f"models:/{MODEL_NAME}@champion")
            _champion["value"] = (model, float(mv.tags["threshold"]), f"xgb-v{mv.version}")
        except Exception:
            _champion["value"] = None
    return _champion["value"]


def unseen_pattern_test(params=None):
    """Leave one pattern out of training: can the model catch a typology it was never labeled on?"""
    params = {"n_estimators": 300, "max_depth": 4, "learning_rate": 0.05, "subsample": 0.9,
              "colsample_bytree": 0.9, **(params or {})}
    parts = [bank(s) for s in TRAIN_SEEDS]
    D = pd.concat([p[0] for p in parts], ignore_index=True)
    X = pd.concat([p[1] for p in parts], ignore_index=True)
    y = pd.concat([p[2] for p in parts], ignore_index=True)
    vd, vX, vy = bank(VALID_SEED)
    td, tX, _ = this_bank()
    pattern = td["txn_id"].map(db.load_table("answer_key").set_index("txn_id")["pattern"]).to_numpy()
    base = baseline_flags(td)

    mlflow.set_tracking_uri(MLFLOW_URI)
    if mlflow.get_experiment_by_name(EXPERIMENT) is None:
        mlflow.create_experiment(EXPERIMENT, artifact_location=ARTIFACTS)
    mlflow.set_experiment(EXPERIMENT)
    print(f"{'pattern left out of training':<30}{'supervised':>12}{'rules + anomaly':>18}")
    with mlflow.start_run(run_name="unseen-pattern-test"):
        for pat in sorted(p for p in set(pattern) if p != "normal"):
            keep = (D["pattern"] != pat).to_numpy()
            pos = int(y[keep].sum())
            model = XGBClassifier(**params, scale_pos_weight=round((keep.sum() - pos) / max(pos, 1), 1),
                                  random_state=42).fit(X[keep], y[keep])
            vk = (vd["pattern"] != pat).to_numpy()
            thr = pick_threshold(vy[vk], model.predict_proba(vX[vk])[:, 1])
            hit = model.predict_proba(tX)[:, 1] >= thr
            sel = pattern == pat
            mlflow.log_metric(f"unseen_recall_{pat}", float(hit[sel].mean()))
            mlflow.log_metric(f"baseline_recall_{pat}", float(base[sel].mean()))
            print(f"{pat:<30}{f'{hit[sel].sum()}/{sel.sum()}':>12}{f'{base[sel].sum()}/{sel.sum()}':>18}")


def main():
    ap = argparse.ArgumentParser(description="Train and register the supervised classifier")
    ap.add_argument("--unseen", action="store_true", help="also run the leave-one-pattern-out test")
    ap.add_argument("--retrain", action="store_true", help="retrain with analyst labels, promote only if better")
    args = ap.parse_args()
    if args.retrain:
        retrain()
        return
    train()
    if args.unseen:
        print()
        unseen_pattern_test()


if __name__ == "__main__":
    main()
