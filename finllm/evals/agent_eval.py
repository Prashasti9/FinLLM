"""Evaluate the investigation agent on the review cases.

For each case the agent investigates, then four things are measured:
1. Faithfulness: the memo passes the grounding checks (IDs, amounts, citations, neutral language).
2. Tool use: it looked at the customer's history and searched the regulation, as an investigator would.
3. Suggestion agreement: its suggested next step against the truth (escalate if any transaction in the
   case is suspicious, otherwise close). The agent never sees the truth or the case's decision.
4. LLM as judge: the fast model scores the memo 1-5 on a rubric, through a JSON schema that makes it list
   problems before scoring and cannot run out of room. (The thinking model was tried first: it reasoned
   until it hit its output limit and never gave a score, which the traces showed.) The judge is the same
   model that wrote the memo, so it may be lenient; memos are also written to a CSV for a person to score, and
   `finllm eval-agent --agreement` reports how often the judge and the person agree.

    finllm eval-agent [--quick]        run and log to MLflow (experiment finllm-agent-eval)
    finllm eval-agent --agreement      judge vs human scores from the CSV
"""
import argparse
import json
import re
import time

import pandas as pd

from finllm import config
from finllm.storage import db

OUT_DIR = config.BASE_DIR / "data" / "agent_eval"
REVIEW_CSV = OUT_DIR / "memos_for_review.csv"
RUBRIC = ["grounded", "complete", "neutral", "useful"]
EXPECTED_TOOLS = {"customer_history", "search_regulation"}

JUDGE_PROMPT = """You are a strict reviewer of an investigation memo written for a bank AML analyst.
First check each finding against the tool results: is the number or fact really there, attached to the
same field (for example a percentile of the median is not a percentile of all transactions), and is
anything calculated or estimated that no tool returned? Then check the suggested next step against
the evidence. List every problem you find.
Score each criterion from 1 to 5. A 5 means you found no problem at all for that criterion; each
problem lowers the score. Most real memos have at least one problem.
- grounded: findings match the cited tool results exactly
- complete: covers the flagged activity, the customer's normal behaviour and the relevant regulation
- neutral: no accusations of crime, no guessing of motives
- useful: the suggestion follows from the evidence and the open questions are specific
Give the four scores, then at most 3 problems, one short sentence each (an empty list only if you
found none).

TOOL RESULTS:
{evidence}

MEMO:
{memo}"""


def truth_for(case_id):
    con = db.connect()
    rows = con.execute("""SELECT a.pattern FROM case_transactions c JOIN answer_key a USING (txn_id)
                          WHERE c.case_id = ?""", (case_id,)).fetchall()
    con.close()
    return "escalate" if any(r[0] != "normal" for r in rows) else "close"


SCORE = {"type": "integer", "minimum": 1, "maximum": 5}
# Scores come first in the reply so a long problem list can never cut them off.
JUDGE_SCHEMA = {"type": "object",
                "properties": {**{k: SCORE for k in RUBRIC},
                               "problems": {"type": "array", "maxItems": 3,
                                            "items": {"type": "string", "maxLength": 160}}},
                "required": [*RUBRIC, "problems"]}
FALLBACK_PROMPT = ("Score the memo below from 1 to 5 on grounded, complete, neutral and useful. Reply with one "
                   "line only, exactly like: grounded=3 complete=4 neutral=5 useful=2\n\n")


def parse_scores(scores):
    """Scores from the judge's JSON; anything missing or out of range becomes None."""
    out = {}
    for k in RUBRIC:
        v = scores.get(k)
        out[k] = int(v) if isinstance(v, (int, float)) and 1 <= v <= 5 else None
    raw = scores.get("_raw", "")
    for k in RUBRIC:                       # salvage scores from a reply that was cut off
        if out[k] is None and raw:
            m = re.search(rf'"?{k}"?\s*[:=]\s*([1-5])\b', raw)
            out[k] = int(m.group(1)) if m else None
    out["problems"] = "; ".join(map(str, scores.get("problems", []) or []))[:500]
    return out


def judge(memo, results):
    from finllm.agent.investigate import evidence_text
    from finllm.llm import chat_json
    from finllm.llm import ask_llm
    prompt = JUDGE_PROMPT.replace("{evidence}", evidence_text(results)[:6000]).replace("{memo}", memo)
    scores = parse_scores(chat_json(prompt, JUDGE_SCHEMA, num_predict=700))
    if any(scores[k] is None for k in RUBRIC):     # one plain retry: a single line, nothing to run away with
        line = parse_scores({"_raw": ask_llm(FALLBACK_PROMPT + memo)})
        scores = {**scores, **{k: scores[k] if scores[k] is not None else line[k] for k in RUBRIC}}
    return scores


def pick_cases(quick):
    con = db.connect()
    cases = [r[0] for r in con.execute("SELECT case_id FROM review_cases ORDER BY risk_score DESC")]
    con.close()
    return (cases[:3] + cases[-2:]) if quick and len(cases) > 5 else cases


def run(quick=False, use_judge=True):
    from finllm.agent.investigate import investigate
    rows = []
    cases = pick_cases(quick)
    for i, case_id in enumerate(cases, 1):
        t0 = time.time()
        r = investigate(case_id)
        tools_called = {c["tool"] for c in json.loads(r["tools_used"])}
        row = {"case_id": case_id, "truth": truth_for(case_id), "suggestion": r["suggestion"],
               "faithful": not r["warnings"], "warnings": "; ".join(r["warnings"]),
               "tool_calls": r["n_steps"], "used_expected_tools": EXPECTED_TOOLS <= tools_called,
               "tools": ", ".join(sorted(tools_called)), "seconds": round(time.time() - t0, 1),
               "trace_id": r["trace_id"], "memo": r["memo"]}
        if use_judge:
            row |= {f"judge_{k}": v for k, v in judge(r["memo"], r["results"]).items()}
        rows.append(row)
        print(f"  [{i}/{len(cases)}] {case_id:<11} suggestion {str(row['suggestion']):<10} truth {row['truth']:<9} "
              f"faithful {'yes' if row['faithful'] else 'NO '} tools {row['tool_calls']}  {row['seconds']}s")
    df = pd.DataFrame(rows)
    decided = df[df["suggestion"].isin(["escalate", "close"])]
    summary = {"cases": len(df), "faithful_rate": round(df["faithful"].mean(), 3),
               "expected_tools_rate": round(df["used_expected_tools"].mean(), 3),
               "suggestion_given_rate": round(df["suggestion"].notna().mean(), 3),
               "needs_info_rate": round((df["suggestion"] == "needs_info").mean(), 3),
               "agreement_when_decided": round((decided["suggestion"] == decided["truth"]).mean(), 3)
               if len(decided) else None,
               "mean_tool_calls": round(df["tool_calls"].mean(), 2), "mean_seconds": round(df["seconds"].mean(), 1)}
    if use_judge:
        for k in RUBRIC:
            summary[f"judge_{k}_mean"] = round(df[f"judge_{k}"].dropna().mean(), 2) if df[f"judge_{k}"].notna().any() else None

    OUT_DIR.mkdir(parents=True, exist_ok=True)
    review = df[["case_id", "memo"] + ([f"judge_{k}" for k in RUBRIC] + ["judge_problems"] if use_judge else [])].copy()
    for k in RUBRIC:
        review[f"human_{k}"] = ""
    review.to_csv(REVIEW_CSV, index=False)
    _log_mlflow(summary, df, quick)

    print("\n=== AGENT SCORECARD ===")
    for k, v in summary.items():
        print(f"  {k:<26} {v}")
    print(f"\nMemos for your own scoring: {REVIEW_CSV}  (fill human_* columns 1-5 for 5 memos, "
          f"then run finllm eval-agent --agreement)")
    return summary, df


def _log_mlflow(summary, df, quick):
    try:
        import mlflow
        from finllm.detection.supervised import MLFLOW_URI, ARTIFACTS
        mlflow.set_tracking_uri(MLFLOW_URI)
        if mlflow.get_experiment_by_name("finllm-agent-eval") is None:
            mlflow.create_experiment("finllm-agent-eval", artifact_location=ARTIFACTS)
        mlflow.set_experiment("finllm-agent-eval")
        with mlflow.start_run(run_name="agent-eval-quick" if quick else "agent-eval"):
            mlflow.log_params({"model": config.LLM_MODEL, "judge_model": config.LLM_MODEL,
                               "judge": "structured output", "quick": quick})
            mlflow.log_metrics({k: float(v) for k, v in summary.items() if v is not None})
            mlflow.log_table(df.drop(columns=["memo"]), "per_case.json")
    except Exception as err:
        print(f"  (MLflow logging skipped: {type(err).__name__})")


def agreement():
    """How often the LLM judge agrees with a person, within 1 point, on the memos the person scored."""
    df = pd.read_csv(REVIEW_CSV)
    pairs = []
    for k in RUBRIC:
        both = df[[f"judge_{k}", f"human_{k}"]].apply(pd.to_numeric, errors="coerce").dropna()
        pairs += [(k, j, h) for j, h in both.itertuples(index=False)]
    if not pairs:
        print(f"No human scores yet. Fill the human_* columns in {REVIEW_CSV}.")
        return None
    p = pd.DataFrame(pairs, columns=["criterion", "judge", "human"])
    exact = (p.judge == p.human).mean()
    within1 = ((p.judge - p.human).abs() <= 1).mean()
    print(f"Scores compared: {len(p)} ({p.criterion.nunique()} criteria)")
    print(f"Judge equals human: {exact:.0%}   within 1 point: {within1:.0%}")
    print(p.groupby("criterion").apply(lambda g: f"mean judge {g.judge.mean():.1f}, human {g.human.mean():.1f}").to_string())
    return within1


def main():
    ap = argparse.ArgumentParser(description="Evaluate the investigation agent")
    ap.add_argument("--quick", action="store_true", help="5 cases (top 3 by risk and the 2 lowest)")
    ap.add_argument("--no-judge", action="store_true", help="skip the LLM judge (faster)")
    ap.add_argument("--agreement", action="store_true", help="compare judge scores with your scores in the CSV")
    args = ap.parse_args()
    if args.agreement:
        agreement()
    else:
        run(args.quick, use_judge=not args.no_judge)


if __name__ == "__main__":
    main()
