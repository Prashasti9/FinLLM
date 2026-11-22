"""Analyst review of cases stored in SQLite.

  finllm review                                      list all cases
  finllm review    CASE-C015                         show one case in full
  finllm review    CASE-C015 escalate "note"         record a decision (escalate, close, needs_info)
  finllm review    --log                             full audit log
"""
import argparse
import textwrap

from finllm.storage import db


def list_cases(con):
    rows = con.execute("""
        SELECT c.case_id, c.status, c.risk_score, c.n_flagged, c.flagged_from,
               (SELECT COUNT(*) FROM case_reports r WHERE r.case_id = c.case_id) AS reports
        FROM review_cases c ORDER BY c.risk_score DESC""").fetchall()
    if not rows:
        print("No cases yet. Run: finllm build-cases")
        return
    print(f"{'CASE':<11}{'STATUS':<12}{'RISK':>5}{'FLAGS':>7}  {'FIRST FLAG':<17}REPORT")
    for r in rows:
        print(f"{r['case_id']:<11}{r['status']:<12}{r['risk_score']:>5}{r['n_flagged']:>7}  "
              f"{r['flagged_from']:<17}{'yes' if r['reports'] else 'no'}")
    counts = con.execute("SELECT status, COUNT(*) n FROM review_cases GROUP BY status").fetchall()
    print("\n" + ", ".join(f"{c['status']}: {c['n']}" for c in counts))


def show_case(con, case_id):
    c = con.execute("SELECT * FROM review_cases WHERE case_id = ?", (case_id,)).fetchone()
    if not c:
        print(f"{case_id} not found. Run: finllm review   to list cases")
        return
    print(f"{c['case_id']}  customer {c['customer_id']}  status {c['status'].upper()}  risk score {c['risk_score']}")
    print(f"Flagged between {c['flagged_from']} and {c['flagged_to']}\n")

    print("FLAGGED TRANSACTIONS (system data)")
    for t in con.execute("SELECT * FROM case_transactions WHERE case_id = ? ORDER BY timestamp", (case_id,)):
        print(f"- {t['txn_id']} | {t['timestamp']} | {t['type']} | ${t['amount']:,.2f} | "
              f"to {t['recipient_id']} | {t['country']} | {t['reasons']}")

    rep = con.execute("SELECT * FROM case_reports WHERE case_id = ? ORDER BY created_at DESC LIMIT 1",
                      (case_id,)).fetchone()
    if rep:
        print(f"\nWHY IT IS UNUSUAL (computed by the system)\n{rep['why_text']}")
        print(f"\nANALYST NARRATIVE (AI-drafted by {rep['model']}, verify before use)\n{rep['narrative']}")
        print(f"Checks: {rep['checks']}")
    else:
        print(f"\nNo report yet. Run: finllm explain {c['customer_id']}")

    print("\nPOLICY EVIDENCE (system data)")
    for e in con.execute("SELECT * FROM case_policy_evidence WHERE case_id = ? ORDER BY topic", (case_id,)):
        excerpt = textwrap.fill(e["excerpt"], 100, initial_indent="    ", subsequent_indent="    ")
        print(f"- {e['topic']} [{e['source']}, page {e['page']}, {e['method']}]\n{excerpt}")

    print("\nAUDIT LOG")
    for a in con.execute("SELECT * FROM case_audit_log WHERE case_id = ? ORDER BY timestamp", (case_id,)):
        print(f"- {a['timestamp']}  {a['actor']:<10} {a['action']:<17} {a['detail']}")


def main():
    p = argparse.ArgumentParser()
    p.add_argument("case_id", nargs="?")
    p.add_argument("decision", nargs="?", choices=list(db.DECISIONS))
    p.add_argument("note", nargs="?", default="")
    p.add_argument("--analyst", default="analyst")
    p.add_argument("--log", action="store_true")
    a = p.parse_args()

    con = db.connect()
    if a.log:
        for r in con.execute("SELECT * FROM case_audit_log ORDER BY timestamp"):
            print(f"{r['timestamp']}  {r['case_id']:<11} {r['actor']:<10} {r['action']:<17} {r['detail']}")
    elif not a.case_id:
        list_cases(con)
    elif not a.decision:
        show_case(con, a.case_id.upper())
    else:
        case_id = a.case_id.upper()
        if not con.execute("SELECT 1 FROM review_cases WHERE case_id = ?", (case_id,)).fetchone():
            print(f"{case_id} not found")
            return
        try:
            db.decide(con, case_id, a.decision, a.analyst, a.note)
        except ValueError as e:
            print(f"FAIL {e}")
            return
        con.commit()
        print(f"PASS {case_id} -> {db.DECISIONS[a.decision]} by {a.analyst}")


if __name__ == "__main__":
    main()
