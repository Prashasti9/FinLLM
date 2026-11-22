"""Human in the loop: analyst decisions on cases become training labels.

An escalated case labels its flagged transactions 1, a case closed as a false alarm labels them 0,
and "needs info" or open cases give no label. The latest decision on a case wins.

Known limits, stated in the README:
- Labels are case level, so one false-alarm transaction inside a genuine case is labeled 1.
- Only flagged transactions can be labeled. The model never learns about suspicious activity
  that no layer flagged (selection bias, common to fraud and AML systems).

simulate_reviews() stands in for an analyst when none is available. It decides from the answer key
with a configurable error rate and is recorded as actor "sim-analyst", so it is never confused with
a human decision.
"""
import argparse

import numpy as np
import pandas as pd

from finllm.storage import db

LABEL_OF = {"escalate": 1, "close": 0}
SIM_ACTOR = "sim-analyst"


def latest_decisions(con):
    """Latest decision per case from the audit log: case_id, decision, actor, timestamp."""
    # rowid is the insertion order, so it breaks ties between decisions made in the same millisecond
    rows = con.execute("""
        SELECT a.case_id, a.detail, a.actor, a.timestamp FROM case_audit_log a
        WHERE a.rowid IN (SELECT MAX(rowid) FROM case_audit_log WHERE action = 'decision' GROUP BY case_id)
        """).fetchall()
    return pd.DataFrame([{"case_id": r["case_id"], "decision": r["detail"].split(":", 1)[0].strip(),
                          "actor": r["actor"], "decided_at": r["timestamp"]} for r in rows],
                        columns=["case_id", "decision", "actor", "decided_at"])


def build_labels():
    """Rebuild analyst_labels from the decisions. Returns counts by label and actor."""
    con = db.connect()
    decisions = latest_decisions(con)
    decisions = decisions[decisions["decision"].isin(LABEL_OF)]
    txns = pd.read_sql("SELECT case_id, txn_id, timestamp FROM case_transactions", con)
    labels = txns.merge(decisions, on="case_id")
    rows = pd.DataFrame({"txn_id": labels["txn_id"], "label": labels["decision"].map(LABEL_OF),
                         "case_id": labels["case_id"], "decided_by": labels["actor"],
                         "decided_at": labels["decided_at"], "txn_timestamp": labels["timestamp"]})
    try:
        con.execute("DELETE FROM analyst_labels")
        db.insert_df(con, "analyst_labels", rows.drop_duplicates("txn_id", keep="last"))
        con.commit()
    finally:
        con.close()
    return {"labels": len(rows), "positive": int((rows["label"] == 1).sum()),
            "negative": int((rows["label"] == 0).sum()), "cases": int(decisions["case_id"].nunique())}


def label_count():
    con = db.connect()
    n = con.execute("SELECT COUNT(*) FROM analyst_labels").fetchone()[0]
    con.close()
    return n


def simulate_reviews(error_rate=0.05, seed=7, before=None):
    """Decide every open case from the answer key, wrong with probability error_rate.

    before: only cases whose last flag is before this date, as if reviews lag behind detection.
    """
    rng = np.random.default_rng(seed)
    con = db.connect()
    truth = dict(con.execute("SELECT txn_id, pattern FROM answer_key").fetchall())
    query = "SELECT case_id, flagged_to FROM review_cases WHERE status = 'open'"
    cases = con.execute(query).fetchall()
    done = []
    for case in cases:
        if before and case["flagged_to"][:10] >= before:
            continue
        txns = [r[0] for r in con.execute("SELECT txn_id FROM case_transactions WHERE case_id = ?", (case["case_id"],))]
        suspicious = any(truth.get(t, "normal") != "normal" for t in txns)
        mistake = rng.random() < error_rate
        decision = "escalate" if suspicious != mistake else "close"
        note = (f"simulated review from the answer key ({'deliberate error' if mistake else 'correct'}), "
                f"error rate {error_rate:.0%}")
        db.decide(con, case["case_id"], decision, SIM_ACTOR, note)
        done.append((case["case_id"], decision, mistake))
    con.commit()
    con.close()
    return done


def main():
    ap = argparse.ArgumentParser(description="Simulated analyst reviews, then rebuild the training labels")
    ap.add_argument("--error-rate", type=float, default=0.05)
    ap.add_argument("--before", help="only cases whose last flag is before this date (YYYY-MM-DD)")
    ap.add_argument("--seed", type=int, default=7)
    args = ap.parse_args()
    done = simulate_reviews(args.error_rate, args.seed, args.before)
    for case_id, decision, mistake in done:
        print(f"  {case_id:<11} {decision:<9}{'  (deliberate error)' if mistake else ''}")
    counts = build_labels()
    print(f"Reviewed {len(done)} open cases as {SIM_ACTOR}. Labels now: {counts['labels']} transactions "
          f"from {counts['cases']} decided cases ({counts['positive']} suspicious, {counts['negative']} false alarm)")


if __name__ == "__main__":
    main()
