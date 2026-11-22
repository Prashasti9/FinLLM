"""The daily pipeline as plain functions. Dagster (definitions.py) and the simple runner both call these.

For one day D:
    ingest   validate the landing file, quarantine bad rows, reject a broken file, load the rest
    score    features from history up to D, rules, anomaly model trained on the first 30 days
    cases    open or refresh a case for each customer flagged on D, link the regulation pages
    reports  AI-drafted narrative for those cases, checked for invented IDs and amounts
    metrics  data quality, flags, precision/recall so far, and drift of the last 7 days against the training window
"""
import os

import numpy as np
import pandas as pd

from finllm.detection import detect
from finllm.ingestion.landing import available_days
from finllm.ingestion.load import BatchRejected, ingest_day
from finllm.storage import db

USE_AI = os.environ.get("FINLLM_USE_AI", "1") != "0"   # 0 = skip Ollama steps (tests, CI)


def ingest(day):
    return ingest_day(day)


def loaded_days():
    tx = db.load_table("transactions")
    return [] if tx is None else sorted(tx["timestamp"].str[:10].unique())


def score(day, train_days=detect.TRAIN_DAYS):
    """Score one day. Trains the anomaly model once enough history has loaded, then re-scores the warm-up days."""
    days = loaded_days()
    if day not in days:
        return {"day": day, "flagged": 0, "customers": [], "model_version": "none", "trained_now": False}
    raw = detect.load()
    bundle = detect.load_anomaly_model()
    trained_now = False
    if bundle is None and len(days) >= train_days:
        bundle = detect.train_anomaly_model(detect.add_features(raw.copy()), train_days)
        trained_now = True
    from finllm.detection.supervised import load_champion
    df = detect.score(raw, bundle, load_champion())
    write_days = [d for d in days if d <= day] if trained_now else [day]
    rows = detect.write_flags_for_days(df, write_days)
    detect.write_scores_for_days(df, write_days)
    on_day = rows[rows["timestamp"].str[:10] == day]
    return {"day": day, "flagged": len(on_day), "customers": sorted(rows["customer_id"].unique()),
            "model_version": bundle["version"] if bundle else "rules-only", "trained_now": trained_now,
            "rescored_days": len(write_days)}


def stale_case_customers():
    """Customers whose flags differ from their case (new customer, new flags, or re-scored days)."""
    flags = db.load_table("flags")
    if flags is None or flags.empty:
        return []
    counts = flags.groupby("customer_id").size()
    con = db.connect()
    cases_now = dict(con.execute("SELECT customer_id, n_flagged FROM review_cases").fetchall())
    con.close()
    return sorted(c for c, n in counts.items() if cases_now.get(c) != n)


def customers_needing_report():
    """Cases with no narrative yet, or updated since their last narrative."""
    con = db.connect()
    rows = con.execute("""SELECT c.customer_id FROM review_cases c
                          LEFT JOIN (SELECT case_id, MAX(created_at) AS last FROM case_reports GROUP BY case_id) r
                          ON r.case_id = c.case_id
                          WHERE r.last IS NULL OR r.last < c.updated_at""").fetchall()
    con.close()
    return sorted(r[0] for r in rows)


def cases(customers, use_ai=USE_AI):
    if not customers:
        return {"cases": [], "new": 0, "policy_links": "skipped"}
    from finllm.cases.build import build_cases
    touched, new, checks = build_cases(
        customers, df=detect.scored_history(), link_policy=use_ai)
    ok = sum(v[0] for v in checks.values())
    total = sum(v[1] for v in checks.values())
    return {"cases": touched, "new": new, "policy_links": f"{ok}/{total}" if use_ai else "skipped"}


def reports(case_customers, use_ai=USE_AI):
    if not use_ai or not case_customers:
        return {"written": 0, "passed": 0, "skipped": not use_ai}
    from finllm.cases.explain import explain_customers
    scores, _ = explain_customers(case_customers, verbose=False)
    return {"written": len(scores), "passed": sum(s["warnings"] == 0 for s in scores),
            "seconds": round(sum(s["seconds"] for s in scores), 1), "skipped": False}


def psi(expected, actual, bins=10):
    """Population stability index of log amounts. Under 0.1 stable, 0.1-0.25 moderate, over 0.25 large shift."""
    expected, actual = np.log1p(expected), np.log1p(actual)
    edges = np.unique(np.quantile(expected, np.linspace(0, 1, bins + 1)))
    edges[0], edges[-1] = -np.inf, np.inf
    e = np.histogram(expected, edges)[0] / len(expected)
    a = np.histogram(actual, edges)[0] / max(len(actual), 1)
    e, a = np.clip(e, 1e-4, None), np.clip(a, 1e-4, None)
    return float(np.sum((a - e) * np.log(a / e)))


def metrics(day):
    """One row per day in daily_metrics: what arrived, what was flagged, how good the flags are so far, drift."""
    con = db.connect()
    log = pd.read_sql("SELECT * FROM ingestion_log WHERE day = ? ORDER BY run_at DESC LIMIT 1", con, params=(day,))
    tx = db.load_table("transactions")
    flags = db.load_table("flags")
    truth = db.load_table("answer_key")
    row = {"day": day}
    if len(log):
        r = log.iloc[0]
        row.update(received=int(r.received), loaded=int(r.loaded), quarantined=int(r.quarantined),
                   batch_passed=bool(r.passed))
    if tx is not None:
        flags = flags if flags is not None else pd.DataFrame(columns=["txn_id", "timestamp"])
        row["flags_today"] = int((flags["timestamp"].str[:10] == day).sum())
        so_far = tx[tx["timestamp"].str[:10] <= day]
        if truth is not None:
            t = so_far.merge(truth, on="txn_id")
            t["flagged"] = t["txn_id"].isin(flags["txn_id"])
            t["suspicious"] = t["pattern"].ne("normal")
            tp = int((t.flagged & t.suspicious).sum())
            if t.flagged.any():
                row["precision_to_date"] = round(tp / int(t.flagged.sum()), 3)
            if t.suspicious.any():
                row["recall_to_date"] = round(tp / int(t.suspicious.sum()), 3)
        bundle = detect.load_anomaly_model()
        week_start = (pd.Timestamp(day) - pd.Timedelta(days=6)).strftime("%Y-%m-%d")
        recent = tx[(tx["timestamp"].str[:10] >= week_start) & (tx["timestamp"].str[:10] <= day)]
        if bundle is not None and len(recent):     # last 7 days vs the training window
            row["amount_psi"] = round(psi(bundle["train_amounts"], recent["amount"].to_numpy()), 3)
            row["model_version"] = bundle["version"]
    if tx is not None and row.get("loaded"):
        row["alert_rate"] = round(row.get("flags_today", 0) / row["loaded"], 4)
        mean_prob = con.execute("SELECT AVG(model_prob) FROM transaction_scores WHERE substr(timestamp, 1, 10) = ?",
                                (day,)).fetchone()[0]
        if mean_prob is not None:
            row["mean_model_prob"] = round(mean_prob, 4)
        from finllm.detection.supervised import load_reference
        from finllm.monitoring.drift import feature_drift
        drift = feature_drift(day, _reference(load_reference))
        if drift:
            top = max(drift, key=drift.get)
            row["max_feature_psi"], row["drift_feature"] = drift[top], top
    row["open_cases"] = con.execute(
        "SELECT COUNT(*) FROM review_cases WHERE status IN ('open', 'needs_info')").fetchone()[0]
    db.insert_df(con, "daily_metrics", pd.DataFrame([row]), replace=True)   # one row per day, re-runs replace it
    con.commit()
    con.close()
    return row


_ref = {}


def _reference(loader):
    if "value" not in _ref:
        _ref["value"] = loader()
    return _ref["value"]


def run_day(day, use_ai=USE_AI):
    """All five steps for one day. A rejected batch stops that day after recording its metrics."""
    try:
        ing = ingest(day)
    except BatchRejected as err:
        return {"day": day, "rejected": str(err), "metrics": metrics(day)}
    sc = score(day)
    cs = cases(stale_case_customers(), use_ai)
    rp = reports(customers_needing_report(), use_ai)
    return {"day": day, "ingest": ing, "score": sc, "cases": cs, "reports": rp, "metrics": metrics(day)}


def run_pipeline(days=None, use_ai=USE_AI):
    """Run every delivered day in order without Dagster (tests, CI, quick local runs)."""
    results = []
    for day in days or available_days():
        r = run_day(day, use_ai)
        results.append(r)
        if "rejected" in r:
            print(f"{day}  REJECTED  {r['rejected'].split(': ', 1)[1]}")
            continue
        sc, cs, rp = r["score"], r["cases"], r["reports"]
        note = f"  model {sc['model_version']} trained, {sc['rescored_days']} days re-scored" if sc["trained_now"] else ""
        print(f"{day}  loaded {r['ingest']['loaded']:>3}  quarantined {r['ingest']['quarantined']}  "
              f"flags {sc['flagged']:>2}  cases touched {len(cs['cases']):>2}  "
              f"reports {'skipped' if rp['skipped'] else rp['written']}{note}")
    m = results[-1]["metrics"] if results else {}
    print(f"\nDays processed: {len(results)}, rejected: {sum('rejected' in r for r in results)}")
    if "recall_to_date" in m:
        print(f"Precision so far: {m['precision_to_date']:.0%}   Recall so far: {m['recall_to_date']:.0%}")
    return results


if __name__ == "__main__":
    import argparse
    ap = argparse.ArgumentParser(description="Run the daily pipeline over every delivered landing file")
    ap.add_argument("--no-ai", action="store_true", help="skip policy linking and narratives (no Ollama needed)")
    run_pipeline(use_ai=not ap.parse_args().no_ai)
