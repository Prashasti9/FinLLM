"""Analyst decisions become labels; retraining cannot see the holdout; promotion needs a real win."""
import sqlite3

import numpy as np
import pandas as pd

from finllm.detection import supervised
from finllm.feedback.labels import build_labels


def _case(db, con, case_id, txns, reasons="REPEATED_NEAR_CTR_THRESHOLD"):
    """txns: (txn_id, day) or (txn_id, day, reasons)."""
    db.upsert_case(con, case_id, case_id[-4:], 5, len(txns), "a", "b")
    db.replace_rows(con, "case_transactions", case_id, [
        (case_id, t[0], f"2026-08-{t[1]:02d} 10:00", "deposit", 9500.0, "SELF", "US", t[2] if len(t) > 2 else reasons)
        for t in txns])


def test_decisions_become_labels_and_latest_decision_wins(tmp_db):
    con = tmp_db.connect()
    _case(tmp_db, con, "CASE-C001", [("T00001", 1), ("T00002", 2)])
    _case(tmp_db, con, "CASE-C002", [("T00003", 3)])
    _case(tmp_db, con, "CASE-C003", [("T00004", 4)])
    tmp_db.decide(con, "CASE-C001", "close", "Prashasti", "looked fine at first")
    tmp_db.decide(con, "CASE-C001", "escalate", "Prashasti", "second look: pattern is real")
    tmp_db.decide(con, "CASE-C002", "close", "Prashasti", "known payee")
    tmp_db.decide(con, "CASE-C003", "needs_info", "Prashasti", "waiting on KYC")
    con.commit()
    counts = build_labels()
    labels = dict(tmp_db.connect().execute("SELECT txn_id, label FROM analyst_labels").fetchall())
    assert labels == {"T00001": 1, "T00002": 1, "T00003": 0}        # needs_info gives no label
    assert counts["positive"] == 2 and counts["negative"] == 1


def test_retraining_only_uses_labels_before_the_holdout(tmp_db):
    con = tmp_db.connect()
    tmp_db.insert_df(con, "analyst_labels", pd.DataFrame({
        "txn_id": ["T1", "T2"], "label": [1, 0], "case_id": ["C", "C"], "decided_by": ["a", "a"],
        "decided_at": ["x", "x"], "txn_timestamp": ["2026-08-10 10:00", "2026-08-20 10:00"]}))
    con.commit()
    test_df = pd.DataFrame({"txn_id": ["T1", "T2", "T3"]})
    X = pd.DataFrame({"f": [1.0, 2.0, 3.0]})
    X_fb, y_fb, _ = supervised.feedback_rows(test_df, X, before="2026-08-15")
    assert list(X_fb["f"]) == [1.0] and list(y_fb) == [1]


def test_promotion_needs_a_real_improvement():
    base = {"pr_auc": 0.9, "false_alarms": 3, "recall": 0.9}
    assert supervised.is_better(base, None)
    assert not supervised.is_better(dict(base), base)                          # a tie is not a win
    assert supervised.is_better({**base, "false_alarms": 2}, base)             # same PR-AUC, fewer false alarms
    assert not supervised.is_better({**base, "pr_auc": 0.89, "false_alarms": 0}, base)


def test_version_2_database_gets_monitoring_columns(tmp_db):
    old = sqlite3.connect(tmp_db.DB_PATH)
    old.execute("CREATE TABLE daily_metrics (day TEXT PRIMARY KEY, loaded INTEGER)")
    old.execute("INSERT INTO daily_metrics VALUES ('2026-06-01', 57)")
    old.execute("PRAGMA user_version = 2")
    old.commit()
    old.close()
    con = tmp_db.connect()
    cols = {r[1] for r in con.execute("PRAGMA table_info(daily_metrics)")}
    assert {"alert_rate", "max_feature_psi", "drift_feature"} <= cols
    assert con.execute("SELECT loaded FROM daily_metrics").fetchone()[0] == 57


def test_drift_index_separates_stable_from_shifted_data():
    from finllm.monitoring.drift import psi
    rng = np.random.default_rng(0)
    ref = rng.lognormal(5, 1, 5000)
    assert psi(ref, rng.lognormal(5, 1, 400)) < 0.1
    assert psi(ref, rng.lognormal(5.8, 1, 400)) > 0.25
    assert psi(np.r_[np.zeros(90), np.ones(10)], np.r_[np.zeros(50), np.ones(50)]) > 0.25   # binary feature


def test_retrain_sensor_fires_after_ten_new_labels(tmp_db):
    import dagster as dg
    from finllm.pipeline.definitions import retrain_sensor
    con = tmp_db.connect()
    _case(tmp_db, con, "CASE-C001", [(f"T{i:05d}", 1) for i in range(1, 12)])
    tmp_db.decide(con, "CASE-C001", "escalate", "Prashasti", "structuring")
    con.commit()
    ctx = dg.build_sensor_context(cursor="labels=0,drift=")
    requests = list(retrain_sensor(ctx))
    assert len(requests) == 1 and requests[0].run_key == "labels-11"
    ctx2 = dg.build_sensor_context(cursor="labels=11,drift=")
    assert list(retrain_sensor(ctx2)) == []                                     # nothing new: no run


def test_escalated_case_does_not_label_weak_only_transactions(tmp_db):
    """The bug found on 2026-11-21: an innocent new-recipient transfer inside a genuine case was labeled
    suspicious and taught the model to flag similar transfers."""
    con = tmp_db.connect()
    _case(tmp_db, con, "CASE-C015", [("T00082", 2, "NEW_RECIPIENT; MODEL_HIGH_RISK"),
                                     ("T00100", 3, "REPEATED_NEAR_CTR_THRESHOLD; MODEL_HIGH_RISK")])
    tmp_db.decide(con, "CASE-C015", "escalate", "Prashasti", "structuring")
    con.commit()
    counts = build_labels()
    labels = dict(tmp_db.connect().execute("SELECT txn_id, label FROM analyst_labels").fetchall())
    assert labels == {"T00100": 1} and counts["left_unlabeled"] == 1


def test_transaction_verdicts_override_the_case_rule(tmp_db):
    con = tmp_db.connect()
    _case(tmp_db, con, "CASE-C015", [("T00082", 2, "NEW_RECIPIENT"), ("T00100", 3)])
    con.executemany("INSERT INTO transaction_reviews VALUES (?, ?, ?, ?, ?)",
                    [("T00082", "CASE-C015", 0, "Prashasti", "t"), ("T00100", "CASE-C015", 1, "Prashasti", "t")])
    tmp_db.decide(con, "CASE-C015", "escalate", "Prashasti", "structuring")
    con.commit()
    build_labels()
    labels = dict(tmp_db.connect().execute("SELECT txn_id, label FROM analyst_labels").fetchall())
    assert labels == {"T00082": 0, "T00100": 1}


def test_history_guard_rejects_extra_alerts_the_holdout_cannot_see():
    labels = np.array([1, 0, -1, -1, -1, -1])
    champion = np.array([True, True, False, False, False, False])
    noisy = np.array([True, True, True, True, False, False])       # two new alerts on unreviewed activity
    cleaner = np.array([True, False, False, False, False, False])  # drops the reviewed false alarm
    assert not supervised.history_guard(noisy, champion, labels)[0]
    assert supervised.history_guard(cleaner, champion, labels)[0]
