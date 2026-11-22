import joblib
import numpy as np
import pandas as pd
from sklearn.ensemble import IsolationForest

from finllm import config
from finllm.storage import db

DATA_DIR = config.BASE_DIR / "data" / "transactions"

STRONG = {"REPEATED_NEAR_CTR_THRESHOLD", "LARGE_VS_HISTORY", "NEW_RECIPIENT_LARGE",
          "HIGH_VELOCITY", "DORMANT_REACTIVATION"}
WEAK = {"NEAR_CTR_THRESHOLD", "NEW_RECIPIENT", "FOREIGN_DESTINATION", "NIGHT_ACTIVITY"}


def load():
    """Transactions from SQLite (no answer key in that table). Falls back to the CSV if needed."""
    df = db.load_table("transactions", parse_dates=["timestamp"])
    if df is None:
        df = pd.read_csv(DATA_DIR / "transactions.csv", parse_dates=["timestamp"])
    df = df.drop(columns=["pattern"], errors="ignore")    # the answer key - never used for detection
    return df.sort_values(["timestamp", "txn_id"]).reset_index(drop=True)


def count_in_window(times, window):
    """For each event, how many of this customer's events fall in (t - window, t], including itself."""
    t = times.values
    return np.arange(1, len(t) + 1) - np.searchsorted(t, t - window, side="right")


def add_features(df):
    g = df.groupby("customer_id")

    df["prior_median"] = g["amount"].transform(lambda s: s.shift().expanding().median())
    df["amount_ratio"] = (df["amount"] / df["prior_median"]).fillna(1.0)
    df["days_since_last"] = g["timestamp"].diff().dt.total_seconds().div(86400).fillna(0)
    df["new_recipient"] = df["type"].eq("transfer") & (
        df.groupby(["customer_id", "recipient_id"]).cumcount() == 0)

    # NEW: outgoing payment/transfer at least 3x this customer's usual size
    df["big_outgoing"] = df["type"].isin(["payment", "transfer"]) & (df["amount_ratio"] >= 3)

    df["foreign"] = df["country"].ne("US")
    df["hour"] = df["timestamp"].dt.hour
    df["near_threshold"] = df["type"].eq("deposit") & df["amount"].between(9000, 9999.99)

    df["tx_last_hour"] = 0
    df["near_threshold_7d"] = 0
    df["big_out_7d"] = 0                    # NEW: how many big outgoing in the last 7 days
    for _, idx in g.groups.items():
        df.loc[idx, "tx_last_hour"] = count_in_window(df.loc[idx, "timestamp"], np.timedelta64(60, "m"))
        nt = df.loc[idx][df.loc[idx, "near_threshold"]]
        if len(nt):
            df.loc[nt.index, "near_threshold_7d"] = count_in_window(nt["timestamp"], np.timedelta64(7, "D"))
        bo = df.loc[idx][df.loc[idx, "big_outgoing"]]
        if len(bo):
            df.loc[bo.index, "big_out_7d"] = count_in_window(bo["timestamp"], np.timedelta64(7, "D"))
    return df


def apply_rules(df):
    reasons = [[] for _ in range(len(df))]

    def tag(mask, code):
        for i in np.flatnonzero(mask.values):
            reasons[i].append(code)

    tag(df["near_threshold"] & (df["near_threshold_7d"] >= 2), "REPEATED_NEAR_CTR_THRESHOLD")
    tag(df["near_threshold"] & (df["near_threshold_7d"] < 2), "NEAR_CTR_THRESHOLD")
    tag(df["amount_ratio"] >= 10, "LARGE_VS_HISTORY")
    tag(df["new_recipient"] & (df["amount_ratio"] >= 5), "NEW_RECIPIENT_LARGE")
    tag(df["new_recipient"] & (df["amount_ratio"] < 5), "NEW_RECIPIENT")
    tag(df["tx_last_hour"] >= 5, "HIGH_VELOCITY")
    tag(df["days_since_last"] >= 30, "DORMANT_REACTIVATION")
    tag(df["foreign"], "FOREIGN_DESTINATION")
    tag(df["hour"] < 6, "NIGHT_ACTIVITY")

    df["reasons"] = reasons
    df["n_strong"] = df["reasons"].apply(lambda r: sum(x in STRONG for x in r))
    df["n_weak"] = df["reasons"].apply(lambda r: sum(x in WEAK for x in r))
    df["rule_flag"] = (df["n_strong"] >= 1) | (df["n_weak"] >= 2)
    return df


MODEL_DIR = config.BASE_DIR / "data" / "models"
MODEL_FILE = MODEL_DIR / "anomaly_model.joblib"
TRAIN_DAYS = 30            # the anomaly model learns "normal" from the first 30 days only
ALERT_RATE = 0.001         # alert on scores below the 0.1% least typical training transactions
RAW_COLS = ["txn_id", "timestamp", "customer_id", "type", "amount", "recipient_id", "channel", "country"]
FLAG_COLS = ["txn_id", "timestamp", "customer_id", "type", "amount", "recipient_id",
             "country", "risk_score", "source", "reasons_text", "model_version"]


def ml_matrix(df):
    return pd.DataFrame({
        "log_amount": np.log1p(df["amount"]),
        "log_ratio": np.log(df["amount_ratio"].clip(lower=1e-3)),
        "tx_last_hour": df["tx_last_hour"],
        "days_since_last": df["days_since_last"],
        "night": (df["hour"] < 6).astype(int),
        "big_out_7d": df["big_out_7d"],
    })


def train_anomaly_model(df, train_days=TRAIN_DAYS, alert_rate=ALERT_RATE):
    """Fit the Isolation Forest on the first `train_days` days only and save it with its metadata.

    The alert threshold is set from the training scores: anything less typical than the
    `alert_rate` least typical training transactions is flagged.
    """
    start = df["timestamp"].min().normalize()
    cutoff = start + pd.Timedelta(days=train_days)
    train = df[df["timestamp"] < cutoff]
    model = IsolationForest(n_estimators=200, random_state=42).fit(ml_matrix(train))
    threshold = float(np.quantile(model.score_samples(ml_matrix(train)), alert_rate))
    bundle = {"model": model, "threshold": threshold, "alert_rate": alert_rate, "version": f"iforest-{cutoff:%Y%m%d}",
              "trained_from": f"{start:%Y-%m-%d}", "trained_to": f"{cutoff - pd.Timedelta(days=1):%Y-%m-%d}",
              "rows": len(train), "train_amounts": train["amount"].to_numpy()}
    MODEL_DIR.mkdir(parents=True, exist_ok=True)
    joblib.dump(bundle, MODEL_FILE)
    return bundle


def load_anomaly_model():
    if MODEL_FILE.exists() and MODEL_FILE.stat().st_size > 0:
        return joblib.load(MODEL_FILE)
    return None


def apply_ml(df, bundle=None):
    """Score with a saved model. Without one, fit on all data (the original batch behaviour)."""
    if bundle is None:
        model = IsolationForest(n_estimators=200, contamination=0.01, random_state=42)
        df["ml_flag"] = model.fit_predict(ml_matrix(df)) == -1
        df["model_version"] = "iforest-batch"
    else:
        df["ml_flag"] = bundle["model"].score_samples(ml_matrix(df)) < bundle["threshold"]
        df["model_version"] = bundle["version"]
    df["reasons"] = [r + ["ML_ANOMALY"] if m else r for r, m in zip(df["reasons"], df["ml_flag"])]
    return df


def finalize(df):
    if "model_flag" not in df:
        df["model_flag"] = False
    df["flagged"] = df["rule_flag"] | df["ml_flag"] | df["model_flag"]
    parts = pd.DataFrame({"rules": df["rule_flag"], "anomaly": df["ml_flag"], "model": df["model_flag"]})
    df["source"] = parts.apply(lambda r: "+".join(k for k, v in r.items() if v), axis=1)
    df["risk_score"] = (3 * df["n_strong"] + df["n_weak"] + 2 * df["ml_flag"].astype(int)
                        + 3 * df["model_flag"].astype(int))
    df["reasons_text"] = df["reasons"].apply("; ".join)
    return df


def apply_classifier(df, classifier):
    """Supervised model from the MLflow registry: (model, threshold) or None."""
    if classifier is None:
        df["model_flag"] = False
        return df
    from finllm.detection.supervised import features
    model, threshold, label = classifier
    _, X = features(df[[c for c in RAW_COLS if c in df]].copy())
    df["model_prob"] = model.predict_proba(X)[:, 1]
    df["model_flag"] = df["model_prob"] >= threshold
    df["reasons"] = [r + ["MODEL_HIGH_RISK"] if m else r for r, m in zip(df["reasons"], df["model_flag"])]
    df["model_version"] = df["model_version"] + " + " + label
    return df


def score(df, bundle, classifier=None):
    """Rules always; the anomaly model when a trained one exists; the supervised model when registered."""
    df = apply_rules(add_features(df))
    if bundle is None:
        df["ml_flag"] = False
        df["model_version"] = "rules-only"
    else:
        df = apply_ml(df, bundle)
    df = apply_classifier(df, classifier)
    return finalize(df)


def _flag_rows(df):
    flags = df[df["flagged"]].sort_values("risk_score", ascending=False)
    return flags[FLAG_COLS].assign(timestamp=flags["timestamp"].dt.strftime("%Y-%m-%d %H:%M:%S"))


def write_flags_for_days(df, days):
    """Replace the flags of the given days (idempotent re-runs)."""
    day_rows = df[df["timestamp"].dt.strftime("%Y-%m-%d").isin(days)]
    rows = _flag_rows(day_rows)
    con = db.connect()
    try:
        con.executemany("DELETE FROM flags WHERE substr(timestamp, 1, 10) = ?", [(d,) for d in days])
        db.insert_df(con, "flags", rows)
        con.commit()
    except Exception:
        con.rollback()
        raise
    finally:
        con.close()
    return rows


def write_scores_for_days(df, days):
    """Save the supervised probability for every transaction of the given days (not only flagged ones)."""
    if "model_prob" not in df:
        return 0
    part = df[df["timestamp"].dt.strftime("%Y-%m-%d").isin(days)]
    rows = pd.DataFrame({"txn_id": part["txn_id"], "timestamp": part["timestamp"].dt.strftime("%Y-%m-%d %H:%M:%S"),
                         "customer_id": part["customer_id"], "model_prob": part["model_prob"].round(6),
                         "model_version": part["model_version"].str.split(" + ").str[-1]})
    con = db.connect()
    try:
        con.executemany("DELETE FROM transaction_scores WHERE substr(timestamp, 1, 10) = ?", [(d,) for d in days])
        db.insert_df(con, "transaction_scores", rows)
        con.commit()
    except Exception:
        con.rollback()
        raise
    finally:
        con.close()
    return len(rows)


def scored_history():
    """Every loaded transaction with its features, plus the stored flags (what the pipeline decided)."""
    df = add_features(load())
    flags = db.load_table("flags")
    stored = flags.set_index("txn_id") if flags is not None else pd.DataFrame(
        columns=["risk_score", "reasons_text", "source"])
    df["flagged"] = df["txn_id"].isin(stored.index)
    df["risk_score"] = df["txn_id"].map(stored["risk_score"]).fillna(0).astype(int)
    df["source"] = df["txn_id"].map(stored["source"]).fillna("")
    df["reasons"] = df["txn_id"].map(stored["reasons_text"]).fillna("").apply(
        lambda t: [r for r in t.split("; ") if r])
    return df


def main():
    """Batch mode: train on the first 30 days, score everything with that model."""
    raw = load()
    bundle = train_anomaly_model(add_features(raw.copy()))
    from finllm.detection.supervised import load_champion
    df = score(raw, bundle, load_champion())
    days = sorted(df["timestamp"].dt.strftime("%Y-%m-%d").unique())
    flags = write_flags_for_days(df, days)
    write_scores_for_days(df, days)
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    flags.drop(columns=["model_version"]).to_csv(DATA_DIR / "flags.csv", index=False)

    print(f"Anomaly model {bundle['version']}: trained on {bundle['rows']} transactions "
          f"({bundle['trained_from']} to {bundle['trained_to']}), applied to all later days")
    print(f"Transactions analysed: {len(df)}")
    print(f"Flagged:               {len(flags)}  by layer: "
          + ", ".join(f"{k} {v}" for k, v in flags.source.value_counts().items()))
    print(f"Saved to {DATA_DIR / 'flags.csv'} and the flags table in {db.DB_PATH.name}\n")
    print("Top 10 by risk score:")
    print(flags[["txn_id", "customer_id", "type", "amount", "country",
                 "risk_score", "reasons_text"]].head(10).to_string(index=False))


if __name__ == "__main__":
    main()
