"""Model monitoring: does recent data still look like the data the model was trained on?

For each model feature, the last 7 days of this bank are compared with a sample of the training
data using the population stability index (PSI):
    under 0.10  stable
    0.10-0.25   moderate shift, watch it
    over 0.25   large shift, consider retraining
Binary features are compared on their share of 1s; numeric ones on quantile bins of the training data.
"""
import numpy as np
import pandas as pd

from finllm.storage import db

LARGE_SHIFT = 0.25
WINDOW_DAYS = 7
WARMUP_DAYS = 14      # history features (7-day counts, days since last) are not meaningful in the first two weeks


def psi(expected, actual, bins=10):
    expected, actual = np.asarray(expected, float), np.asarray(actual, float)
    if len(actual) == 0 or len(expected) == 0:
        return float("nan")
    if set(np.unique(expected)) <= {0.0, 1.0} and set(np.unique(actual)) <= {0.0, 1.0}:
        e = np.array([1 - expected.mean(), expected.mean()])
        a = np.array([1 - actual.mean(), actual.mean()])
    else:
        edges = np.unique(np.quantile(expected, np.linspace(0, 1, bins + 1)))
        if len(edges) < 3:
            edges = np.unique(np.r_[edges, edges[-1] + 1])
        edges[0], edges[-1] = -np.inf, np.inf
        e = np.histogram(expected, edges)[0] / len(expected)
        a = np.histogram(actual, edges)[0] / len(actual)
    e, a = np.clip(e, 1e-4, None), np.clip(a, 1e-4, None)
    return float(np.sum((a - e) * np.log(a / e)))


def feature_drift(day, reference, window=WINDOW_DAYS):
    """PSI per model feature for the window ending on day. Saves rows to model_monitoring."""
    from finllm.detection import detect
    from finllm.detection.supervised import FEATURES, features
    tx = detect.load()
    if tx.empty or (pd.Timestamp(day) - tx["timestamp"].min().normalize()).days < WARMUP_DAYS:
        return {}
    start = pd.Timestamp(day) - pd.Timedelta(days=window - 1)
    df, X = features(tx)
    recent = X[(df["timestamp"] >= start) & (df["timestamp"] < pd.Timestamp(day) + pd.Timedelta(days=1))]
    if recent.empty or reference is None:
        return {}
    result = {f: round(psi(reference[f], recent[f]), 4) for f in FEATURES}
    result = {f: v for f, v in result.items() if not np.isnan(v)}
    con = db.connect()
    try:
        con.execute("DELETE FROM model_monitoring WHERE day = ?", (day,))
        db.insert_df(con, "model_monitoring",
                     pd.DataFrame({"day": day, "feature": list(result), "psi": list(result.values())}))
        con.commit()
    finally:
        con.close()
    return result


def drifted_days(threshold=LARGE_SHIFT):
    """Days whose largest feature drift is above the threshold, newest first."""
    con = db.connect()
    rows = con.execute("SELECT day, max_feature_psi, drift_feature FROM daily_metrics "
                       "WHERE max_feature_psi > ? ORDER BY day DESC", (threshold,)).fetchall()
    con.close()
    return [(r[0], r[1], r[2]) for r in rows]
