"""Investigation agent: the local LLM investigates one case by calling read-only tools, then writes a memo.

Loop: the case is looked up first (T1). The model then chooses tools, up to MAX_STEPS rounds; each tool
result gets an ID (T2, T3, ...) that the memo must cite. The memo is checked like the narratives:
every transaction ID and amount must appear in a tool result, cited IDs must exist, and the language
must stay neutral. One retry names the problems. The suggested next step is advice; a person decides.

    finllm investigate CASE-C015
"""
import json
import re
import sys
import time
import uuid

from finllm import config
from finllm.agent import tools
from finllm.agent.tracing import span
from finllm.storage import db

MAX_STEPS = 8
SUGGESTIONS = ("escalate", "close", "needs_info")
JUDGMENTAL = ["money laundering", "laundering", "fraud", "criminal", "illegal", "guilty"]

SYSTEM = """You are FinLLM, assisting a bank AML analyst by investigating one alert case.
You have tools that read the bank's data and the FFIEC Suspicious Activity Reporting manual.
How to work:
1. You already have the case (result T1). Decide which questions matter for THIS case and call only
   the tools that answer them. Strong reasons in T1 are rule hits; other reasons are weaker signals.
2. Every tool result has an ID like [T2]. Use only facts from tool results, and put the ID after each fact.
3. Do not calculate, count or estimate anything yourself, including time spans; copy numbers and
   phrases exactly as the tools return them, with the field they belong to.
4. Do not say the customer committed fraud, money laundering or any crime, and do not guess motives.
5. Choose the suggested next step with this rule:
   - escalate: at least one strong reason, and the customer's history shows the activity is unusual for them
   - close: no strong reason, and the flagged activity is in line with the customer's own history
   - needs_info: only if one specific fact you could not obtain would change the answer; name that fact
6. When you have enough evidence, stop calling tools and write the memo in exactly this format:
FINDINGS:
- fact [Tn]
REGULATION:
- what the manual says, with page [Tn]
OPEN QUESTIONS:
- question for the analyst
SUGGESTED NEXT STEP: escalate, close or needs_info, then one sentence why"""


def evidence_text(results):
    return "\n".join(tools.as_text(r) for r in results.values())


def check_memo(memo, results):
    """Warnings for anything in the memo that the tool results do not support."""
    warnings = []
    evidence = evidence_text(results)
    for txn in sorted(set(re.findall(r"T\d{5}", memo)) - set(re.findall(r"T\d{5}", evidence))):
        warnings.append(f"transaction ID {txn} not in any tool result")
    numbers = {round(float(x), 2) for x in re.findall(r"\d+(?:\.\d+)?", evidence.replace(",", ""))}
    for raw in re.findall(r"\$\d[\d,]*(?:\.\d+)?", memo):
        value = round(float(raw.rstrip(",.").replace("$", "").replace(",", "")), 2)
        if value not in numbers:
            warnings.append(f"amount {raw.rstrip(',.')} not in any tool result")
    for cited in sorted(set(re.findall(r"\[T(\d+)\]", memo)), key=int):
        if f"T{cited}" not in results:
            warnings.append(f"cites [T{cited}], which does not exist")
    for section in ("FINDINGS:", "REGULATION:", "OPEN QUESTIONS:", "SUGGESTED NEXT STEP:"):
        if section.lower() not in memo.lower():
            warnings.append(f"missing section {section}")
    findings = memo.lower().split("findings:", 1)[-1].split("regulation:", 1)[0]
    bullets = [b for b in findings.splitlines() if b.strip().startswith("-")]
    if bullets and not all(re.search(r"\[t\d+\]", b) for b in bullets):
        warnings.append("a finding has no tool citation")
    for word in JUDGMENTAL:
        if re.search(rf"\b{word}\b", memo.lower()):
            warnings.append(f"uses judgmental term '{word}'")
    return warnings


def parse_suggestion(memo):
    m = re.search(r"suggested next step:\s*\**\s*([a-z_ ]+)", memo.lower())
    if not m:
        return None
    word = m.group(1).strip().replace(" ", "_")
    return next((s for s in SUGGESTIONS if word.startswith(s) or word.startswith(s.replace("_", ""))), None)


def investigate(case_id, model=None, max_steps=MAX_STEPS, save=True, verbose=False):
    model = model or config.LLM_MODEL
    from finllm import llm
    say = print if verbose else (lambda *a, **k: None)
    started, t0 = db.now(), time.time()
    with span(f"investigate {case_id}", "AGENT", {"case_id": case_id, "model": model}) as root:
        results, calls = {}, []

        def run_tool(name, args):
            with span(name, "TOOL", args) as s:
                result = tools.call(name, args)
                s.set_outputs(result)
            tid = f"T{len(results) + 1}"
            results[tid] = result
            calls.append({"id": tid, "tool": name, "arguments": args})
            say(f"  [{tid}] {name}({', '.join(f'{k}={v!r}' for k, v in args.items())})")
            return tid, result

        tid, case = run_tool("get_case", {"case_id": case_id})
        if "error" in case:
            raise ValueError(case["error"])
        messages = [{"role": "system", "content": SYSTEM},
                    {"role": "user", "content": f"Investigate {case_id}. Result [{tid}] get_case:\n{tools.as_text(case)}"}]
        memo = ""
        for step in range(max_steps):
            content, tool_calls = llm.chat_tools(messages, tools.SCHEMAS, model=model)
            if not tool_calls:
                memo = content
                break
            messages.append({"role": "assistant", "content": content,
                             "tool_calls": [{"function": {"name": c["name"], "arguments": c["arguments"]}}
                                            for c in tool_calls]})
            for c in tool_calls:
                tid, result = run_tool(c["name"], c["arguments"])
                messages.append({"role": "tool", "tool_name": c["name"],
                                 "content": f"Result [{tid}]:\n{tools.as_text(result)}"})
        if not memo:   # step limit reached: ask for the memo without tools
            messages.append({"role": "user", "content": "Stop calling tools. Write the memo now in the required format."})
            memo, _ = llm.chat_tools(messages, [], model=model)

        warnings = check_memo(memo, results)
        attempts = 1
        if warnings:   # one retry that names the problems
            messages += [{"role": "assistant", "content": memo},
                         {"role": "user", "content": "Fix these problems and rewrite the whole memo, using only facts "
                          "from the tool results with their [Tn] IDs:\n- " + "\n- ".join(warnings)}]
            retry, _ = llm.chat_tools(messages, [], model=model)
            retry_warnings = check_memo(retry, results)
            if len(retry_warnings) < len(warnings):
                memo, warnings = retry, retry_warnings
            attempts = 2
        suggestion = parse_suggestion(memo)
        root.set_outputs({"memo": memo, "suggestion": suggestion, "warnings": warnings, "tool_calls": calls})
        trace_id = root.trace_id

    run = {"run_id": uuid.uuid4().hex[:12], "case_id": case_id, "started_at": started, "model": model,
           "n_steps": len(calls), "tools_used": json.dumps(calls), "memo": memo, "suggestion": suggestion,
           "checks": "passed" if not warnings else "; ".join(warnings), "seconds": round(time.time() - t0, 1),
           "trace_id": trace_id}
    if save:
        con = db.connect()
        con.execute(f"INSERT INTO agent_runs VALUES ({','.join('?' * len(run))})", tuple(run.values()))
        db.log(con, case_id, "agent_investigation", detail=f"{len(calls)} tool calls, suggestion {suggestion}, "
                                                            f"checks {run['checks']}")
        con.commit()
        con.close()
    return {**run, "attempts": attempts, "warnings": warnings, "results": results}


def main():
    if len(sys.argv) < 2:
        print("Usage: finllm investigate CASE-C015")
        sys.exit(2)
    case_id = sys.argv[1] if sys.argv[1].startswith("CASE-") else f"CASE-{sys.argv[1]}"
    print(f"Investigating {case_id} with {config.LLM_MODEL} (tools are read-only)...")
    r = investigate(case_id, verbose=True)
    print(f"\n{r['memo']}\n")
    print(f"Tool calls: {r['n_steps']}   Time: {r['seconds']}s   Attempts: {r['attempts']}")
    print("CHECKS: passed" if not r["warnings"] else "CHECKS:\n" + "\n".join(f"  WARN {w}" for w in r["warnings"]))
    print(f"Trace: {r['trace_id']} (finllm mlflow, then GenAI mode, Traces)")


if __name__ == "__main__":
    main()
