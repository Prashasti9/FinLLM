import re
import sys
import time
from collections import Counter

from finllm import config
from finllm.storage import db
from finllm.llm import ask_llm
from finllm.detection.detect import scored_history
from finllm.cases.why import why_bullets

DATA_DIR = config.BASE_DIR / "data" / "transactions"

REASON_TEXT = {
    "REPEATED_NEAR_CTR_THRESHOLD": "cash deposit between $9,000 and $9,999, with 2 or more such deposits within 7 days",
    "NEAR_CTR_THRESHOLD": "cash deposit between $9,000 and $9,999",
    "LARGE_VS_HISTORY": "amount is at least 10x this customer's usual transaction",
    "NEW_RECIPIENT_LARGE": "first transfer to this recipient, at least 5x the usual amount",
    "NEW_RECIPIENT": "first transfer to this recipient",
    "HIGH_VELOCITY": "5 or more transactions within one hour",
    "DORMANT_REACTIVATION": "first activity after 30 or more days without transactions",
    "FOREIGN_DESTINATION": "sent outside the US",
    "NIGHT_ACTIVITY": "made between midnight and 6am",
    "ML_ANOMALY": "the anomaly model rated this transaction statistically unusual",
    "MODEL_HIGH_RISK": "the supervised model, trained on labeled past cases, scored this as high risk",
}

# The flagged-transaction list is printed by Python, so the LLM writes only these sections
REQUIRED = ["SUMMARY:", "OPEN QUESTIONS", "Decision:"]

SYSTEM_PROMPT = """You are FinLLM, assisting a bank AML analyst. Write an alert narrative using ONLY the facts provided.
Rules:
1. Refer to transactions by ID (e.g. T04800). Do not copy or list the transaction details; they are shown to the analyst separately.
2. Use amounts, dates and counts exactly as written in the facts. Do not round, count, add up or calculate anything yourself.
3. The WHY IT IS UNUSUAL bullets were computed by the system and are correct. Base your summary on them and do not add other reasons.
4. Do NOT say the customer committed fraud, money laundering or any crime, and do not guess motives.
5. If a transaction's only reason is ML_ANOMALY, say the model found it statistically unusual and name the metrics that stand out.
Format exactly:
SUMMARY: one or two sentences.
OPEN QUESTIONS FOR THE ANALYST:
- two or three bullets
Decision: requires analyst review."""

JUDGMENTAL = ["money laundering", "laundering", "fraud", "criminal", "illegal", "guilty"]


def money(x):
    return f"${x:,.2f}"


def run_detection():
    """Loaded transactions with features and the flags the detector stored (finllm detect or the pipeline)."""
    return scored_history()


def customer_facts(df, cid):
    """Fact sheet for the LLM. Every number, count and range is computed here in Python."""
    hist = df[df.customer_id == cid]
    flagged = hist[hist.flagged]
    baseline = hist[~hist.flagged] if (~hist.flagged).any() else hist
    usual = baseline.amount.median()
    reason_counts = Counter(r for reasons in flagged.reasons for r in reasons)

    lines = [
        f"CUSTOMER: {cid}",
        f"History: {len(hist)} transactions from {hist.timestamp.min():%Y-%m-%d} to {hist.timestamp.max():%Y-%m-%d}",
        f"Usual (median) amount across all non-flagged transactions: {money(usual)}",
        f"Non-flagged transactions made before 6am: {int((baseline.hour < 6).sum())} of {len(baseline)}",
        f"Countries used: {', '.join(sorted(hist.country.unique()))}",
        f"Flagged transactions: {len(flagged)}, total flagged amount {money(flagged.amount.sum())}",
        f"Flagged amount range: {money(flagged.amount.min())} to {money(flagged.amount.max())}",
        f"Flagged period: {flagged.timestamp.min():%Y-%m-%d %H:%M} to {flagged.timestamp.max():%Y-%m-%d %H:%M}",
        "Reason counts across flagged transactions: "
        + ", ".join(f"{r}: {n}" for r, n in reason_counts.most_common()),
        "",
        "FLAGGED TRANSACTIONS:",
    ]
    for _, t in flagged.iterrows():
        lines.append(
            f"- {t.txn_id} | {t.timestamp:%Y-%m-%d %H:%M} | {t.type} | {money(t.amount)} | to {t.recipient_id} | "
            f"{t.country} | {t.amount_ratio:.1f}x usual | {int(t.tx_last_hour)} txns in last hour | "
            f"{t.days_since_last:.0f} days since previous txn | {int(t.big_out_7d)} large outgoing in last 7 days")
        lines.append("  Reasons: " + "; ".join(f"{r} ({REASON_TEXT.get(r, r)})" for r in t.reasons))

    allowed_ids = set(flagged.txn_id)
    allowed_amounts = {round(a, 2) for a in flagged.amount}
    allowed_amounts |= {round(flagged.amount.sum(), 2), round(usual, 2), 9000.0, 9999.0, 10000.0}
    return "\n".join(lines), flagged, allowed_ids, allowed_amounts


def flagged_table(flagged):
    """The exact transaction list, printed by Python rather than written by the LLM."""
    rows = []
    for _, t in flagged.iterrows():
        rows.append(f"- {t.txn_id} | {t.timestamp:%Y-%m-%d %H:%M} | {t.type} | {money(t.amount)} | "
                    f"to {t.recipient_id} | {t.country} | {'; '.join(t.reasons)}")
    return "\n".join(rows)


def missing_sections(answer):
    return [s for s in REQUIRED if s.lower() not in answer.lower()]


def grounding_check(answer, allowed_ids, allowed_amounts):
    warnings = []
    bad_ids = sorted(set(re.findall(r"T\d{5}", answer)) - allowed_ids)
    if bad_ids:
        warnings.append(f"mentions transaction IDs not in the facts: {bad_ids}")
    for amt in re.findall(r"\$\d[\d,]*(?:\.\d+)?", answer):
        value = round(float(amt.rstrip(",.").replace("$", "").replace(",", "")), 2)
        if value not in allowed_amounts:
            warnings.append(f"amount {amt.rstrip(',.')} not found in the facts (invented or rounded)")
    for word in JUDGMENTAL:
        if word in answer.lower():
            warnings.append(f"uses judgmental term '{word}'")
    return warnings


def explain_customers(customers, df=None, verbose=True):
    """Draft, check and save a narrative for each customer. Returns one score dict per customer."""
    df = run_detection() if df is None else df
    ranked = df[df.flagged].groupby("customer_id")["risk_score"].sum().sort_values(ascending=False)
    say = print if verbose else (lambda *a, **k: None)
    report = []
    scores = []
    con = db.connect()
    for cid in customers:
        if cid not in ranked.index:
            say(f"{cid} has no flagged transactions.")
            continue
        facts, flagged, ids, amounts = customer_facts(df, cid)
        hist = df[df.customer_id == cid]
        baseline = hist[~hist.flagged] if (~hist.flagged).any() else hist
        why_text = "\n".join(f"- {b}" for b in why_bullets(flagged, baseline, baseline.amount.median()))
        facts += "\n\nWHY IT IS UNUSUAL (computed by the system):\n" + why_text
        say(f"\n{'=' * 70}\n{cid}  (total risk score {ranked[cid]}) - writing summary...\n")

        start = time.time()
        answer = ask_llm(facts, system=SYSTEM_PROMPT)
        attempts = 1
        if missing_sections(answer):
            answer = ask_llm(facts + "\n\nIMPORTANT: your answer MUST contain these headings exactly: "
                             + ", ".join(REQUIRED), system=SYSTEM_PROMPT)
            attempts = 2

        warnings = grounding_check(answer, ids, amounts)
        if warnings:   # one retry naming the only valid IDs and amounts
            retry = ask_llm(facts + "\n\nIMPORTANT: refer only to these transaction IDs: "
                            + ", ".join(sorted(ids)) + ". Copy amounts exactly as written in the facts.",
                            system=SYSTEM_PROMPT)
            retry_warnings = grounding_check(retry, ids, amounts)
            if len(retry_warnings) < len(warnings) and not missing_sections(retry):
                answer, warnings = retry, retry_warnings
            attempts += 1
        missing = missing_sections(answer)
        if missing:
            warnings.append(f"missing sections after {attempts} attempts: {missing}")

        scores.append({"customer_id": cid, "attempts": attempts, "warnings": len(warnings),
                       "complete": not missing, "seconds": time.time() - start})
        case_id = f"CASE-{cid}"
        policy = con.execute("""SELECT topic, source, GROUP_CONCAT(DISTINCT page) AS pages
                                FROM case_policy_evidence WHERE case_id = ? GROUP BY topic, source""",
                             (case_id,)).fetchall()
        policy_text = "\n".join(f"- {r['topic']}: {r['source']}, page {r['pages']}" for r in policy) \
            or "- none linked yet (run finllm build-cases first)"
        output = (f"FLAGGED TRANSACTIONS (system data)\n{flagged_table(flagged)}\n\n"
                  f"WHY IT IS UNUSUAL (computed by the system)\n{why_text}\n\n"
                  f"POLICY REFERENCES (system data)\n{policy_text}\n\n"
                  f"ANALYST NARRATIVE (AI-drafted, verify before use)\n{answer}")
        say(output)
        if con.execute("SELECT 1 FROM review_cases WHERE case_id = ?", (case_id,)).fetchone():
            db.save_report(con, case_id, why_text, answer,
                           "passed" if not warnings else "; ".join(warnings), config.LLM_MODEL)
            con.commit()
        else:
            say(f"  WARN {case_id} not in the database; run finllm build-cases first to save this report")
        say(f"\nCHECKS (attempts: {attempts}):", "passed" if not warnings else "")
        for w in warnings:
            say(f"  WARN {w}")
        report.append(f"## {cid} (risk score {ranked[cid]})\n\n{output}\n\n"
                      f"Checks: {'passed' if not warnings else '; '.join(warnings)}\n")
    con.close()
    return scores, report


def main():
    df = run_detection()
    ranked = df[df.flagged].groupby("customer_id")["risk_score"].sum().sort_values(ascending=False)
    arg = sys.argv[1] if len(sys.argv) > 1 else None
    if arg == "--all":
        customers = list(ranked.index)
    elif arg:
        customers = [arg]
    else:
        customers = list(ranked.index[:3])
    scores, report = explain_customers(customers, df)

    name = {"--all": "all", None: "top3"}.get(arg, arg)
    if len(scores) > 1:
        n = len(scores)
        print("\n=== NARRATIVE SCORECARD ===")
        print(f"Customers:                {n}")
        print(f"Complete (all sections):  {sum(x['complete'] for x in scores)}/{n}")
        print(f"Passed all checks:        {sum(x['warnings'] == 0 for x in scores)}/{n}")
        print(f"Needed a retry:           {sum(x['attempts'] >= 2 for x in scores)}/{n}")
        print(f"Average time:             {sum(x['seconds'] for x in scores) / n:.0f}s per customer")
    out_file = DATA_DIR / f"explanations_{name}.md"
    out_file.write_text("\n".join(report))
    print(f"\nSaved to {out_file}")


if __name__ == "__main__":
    main()
