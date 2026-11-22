"""Human in the loop: analyst decisions on cases become training labels.

Labels come from the most specific evidence available for each case (latest decision wins):
1. Transaction verdicts (transaction_reviews): the analyst marked which transactions support the
   report (1) and which are normal (0). Used as they are.
2. Otherwise the case decision: closed labels every transaction 0; escalated labels 1 only the
   transactions with a strong reason code. Transactions with only weak reasons stay unlabeled,
   because an escalated case often contains innocent activity too.

Why rule 2 is strict: labeling every transaction of an escalated case 1 taught the model that small
transfers to new recipients are suspicious, and a retrained model added 4 false alarms earlier in history.

Known limit, stated in the README:
- Only flagged transactions can be labeled. The model never learns about suspicious activity
  that no layer flagged (selection bias, common to fraud and AML systems).

simulate_reviews() stands in for an analyst when none is available. It decides from the answer key
with a configurable error rate and is recorded as actor "sim-analyst", so it is never confused with
a human decision.
"""
import argparse

import numpy as np
import pandas as pd

from finllm.detection.detect import STRONG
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


def has_strong_reason(reasons):
    return any(r.strip() in STRONG for r in (reasons or "").split(";"))


def label_transactions(case_txns, decision, verdicts):
    """Labels for one decided case. case_txns: rows with txn_id and reasons; verdicts: {txn_id: 0/1}."""
    out = {}
    for t in case_txns.itertuples():
        if t.txn_id in verdicts:
            out[t.txn_id] = verdicts[t.txn_id]
        elif decision == "close":
            out[t.txn_id] = 0
        elif decision == "escalate" and has_strong_reason(t.reasons):
            out[t.txn_id] = 1
    return out


def build_labels():
    """Rebuild analyst_labels from decisions and transaction verdicts. Returns counts."""
    con = db.connect()
    decisions = latest_decisions(con)
    decisions = decisions[decisions["decision"].isin(LABEL_OF)]
    txns = pd.read_sql("SELECT case_id, txn_id, timestamp, reasons FROM case_transactions", con)
    reviews = pd.read_sql("SELECT txn_id, case_id, verdict FROM transaction_reviews", con)
    records = []
    for d in decisions.itertuples():
        case_txns = txns[txns["case_id"] == d.case_id]
        verdicts = dict(reviews.loc[reviews["case_id"] == d.case_id, ["txn_id", "verdict"]].values.tolist())
        for txn_id, label in label_transactions(case_txns, d.decision, verdicts).items():
            ts = case_txns.loc[case_txns["txn_id"] == txn_id, "timestamp"].iloc[0]
            records.append({"txn_id": txn_id, "label": int(label), "case_id": d.case_id,
                            "decided_by": d.actor, "decided_at": d.decided_at, "txn_timestamp": ts})
    rows = pd.DataFrame(records, columns=["txn_id", "label", "case_id", "decided_by", "decided_at",
                                          "txn_timestamp"])
    unlabeled = int(txns["case_id"].isin(decisions["case_id"]).sum()) - len(rows)
    try:
        con.execute("DELETE FROM analyst_labels")
        db.insert_df(con, "analyst_labels", rows.drop_duplicates("txn_id", keep="last"))
        con.commit()
    finally:
        con.close()
    return {"labels": len(rows), "positive": int((rows["label"] == 1).sum()),
            "negative": int((rows["label"] == 0).sum()), "cases": int(decisions["case_id"].nunique()),
            "left_unlabeled": unlabeled}


def label_count():
    con = db.connect()
    n = con.execute("SELECT COUNT(*) FROM analyst_labels").fetchone()[0]
    con.close()
    return n


def simulate_reviews(error_rate=0.05, seed=7, before=None):
    """Review every open case from the answer key, like an analyst marking which transactions
    support a report. Each transaction verdict is wrong with probability error_rate; the case is
    escalated if any transaction is judged suspicious.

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
        verdicts, mistakes = {}, 0
        for t in txns:
            right = int(truth.get(t, "normal") != "normal")
            wrong = rng.random() < error_rate
            verdicts[t] = 1 - right if wrong else right
            mistakes += wrong
        con.execute("DELETE FROM transaction_reviews WHERE case_id = ?", (case["case_id"],))
        con.executemany("INSERT INTO transaction_reviews VALUES (?, ?, ?, ?, ?)",
                        [(t, case["case_id"], v, SIM_ACTOR, db.now()) for t, v in verdicts.items()])
        decision = "escalate" if any(verdicts.values()) else "close"
        note = (f"simulated review from the answer key: {sum(verdicts.values())} of {len(txns)} transactions "
                f"support a report; {mistakes} deliberate error(s) at rate {error_rate:.0%}")
        db.decide(con, case["case_id"], decision, SIM_ACTOR, note)
        done.append((case["case_id"], decision, mistakes))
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
    for case_id, decision, mistakes in done:
        print(f"  {case_id:<11} {decision:<9}{f'  ({mistakes} deliberate error)' if mistakes else ''}")
    counts = build_labels()
    print(f"Reviewed {len(done)} open cases as {SIM_ACTOR}. Labels now: {counts['labels']} transactions "
          f"from {counts['cases']} decided cases ({counts['positive']} suspicious, {counts['negative']} false alarm, "
          f"{counts['left_unlabeled']} left unlabeled)")


if __name__ == "__main__":
    main()
