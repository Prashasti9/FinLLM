"""The investigation agent, tested with a scripted fake LLM (no Ollama needed)."""
import json

import pandas as pd
import pytest

from finllm import llm
from finllm.agent import investigate as agent
from finllm.agent import tools, tracing


@pytest.fixture
def bank(tmp_db, monkeypatch):
    monkeypatch.setattr(tracing, "ENABLED", True)
    monkeypatch.setattr(tracing, "_mlflow_ready", {"mod": None})       # spans go to SQLite only
    con = tmp_db.connect()
    tx = pd.DataFrame({"txn_id": ["T00001", "T00002", "T00003", "T00004"],
                       "timestamp": ["2026-06-01 10:00:00", "2026-06-02 10:00:00", "2026-06-03 10:00:00",
                                     "2026-06-04 10:00:00"],
                       "customer_id": ["C015", "C015", "C015", "C002"], "type": ["payment", "deposit", "deposit", "payment"],
                       "amount": [120.0, 9500.0, 9400.0, 80.0], "recipient_id": ["M1", "SELF", "SELF", "M2"],
                       "channel": ["card", "branch", "branch", "card"], "country": ["US"] * 4})
    tmp_db.insert_df(con, "transactions", tx)
    tmp_db.insert_df(con, "answer_key", pd.DataFrame({"txn_id": tx.txn_id, "pattern": ["normal", "structuring",
                                                                                         "structuring", "normal"]}))
    tmp_db.insert_df(con, "flags", pd.DataFrame({
        "txn_id": ["T00002", "T00003"], "timestamp": ["2026-06-02 10:00:00", "2026-06-03 10:00:00"],
        "customer_id": ["C015", "C015"], "risk_score": [3, 3], "source": ["rules", "rules"],
        "reasons_text": ["REPEATED_NEAR_CTR_THRESHOLD"] * 2}))
    tmp_db.upsert_case(con, "CASE-C015", "C015", 9, 2, "2026-06-02", "2026-06-03")
    tmp_db.replace_rows(con, "case_transactions", "CASE-C015", [
        ("CASE-C015", "T00002", "2026-06-02 10:00", "deposit", 9500.0, "SELF", "US", "REPEATED_NEAR_CTR_THRESHOLD"),
        ("CASE-C015", "T00003", "2026-06-03 10:00", "deposit", 9400.0, "SELF", "US", "REPEATED_NEAR_CTR_THRESHOLD")])
    con.commit()
    return tmp_db


def scripted(*replies):
    """A fake chat_tools that returns the given (content, tool_calls) replies in order."""
    queue = list(replies)

    def fake(messages, tools_, model=None, num_predict=900):
        return queue.pop(0)
    return fake


GOOD_MEMO = """FINDINGS:
- Two cash deposits of $9,500.00 and $9,400.00 (T00002, T00003) [T1]
- The customer's usual amount is $120.00 [T2]
REGULATION:
- Structuring guidance was searched [T3]
OPEN QUESTIONS:
- What is the source of the cash?
SUGGESTED NEXT STEP: escalate, repeated deposits just under the reporting threshold."""


def test_agent_calls_tools_then_writes_a_grounded_memo(bank, monkeypatch):
    monkeypatch.setattr(llm, "chat_tools", scripted(
        ("", [{"name": "customer_history", "arguments": {"customer_id": "C015"}},
              {"name": "search_regulation", "arguments": {"query": "structuring"}}]),
        (GOOD_MEMO, [])))
    r = agent.investigate("CASE-C015")
    assert [c["tool"] for c in json.loads(r["tools_used"])] == ["get_case", "customer_history", "search_regulation"]
    assert r["warnings"] == [] and r["suggestion"] == "escalate"
    con = bank.connect()
    assert con.execute("SELECT checks FROM agent_runs").fetchone()[0] == "passed"
    kinds = [k for (k,) in con.execute("SELECT kind FROM llm_traces WHERE trace_id = ?", (r["trace_id"],))]
    assert kinds.count("TOOL") == 3 and kinds.count("AGENT") == 1      # every step traced under one trace


def test_invented_facts_are_caught_and_retried(bank, monkeypatch):
    bad = GOOD_MEMO.replace("$120.00", "$777.00").replace("(T00002, T00003)", "(T00002, T09999)")
    monkeypatch.setattr(llm, "chat_tools", scripted(
        ("", [{"name": "customer_history", "arguments": {"customer_id": "C015"}}]),
        (bad, []), (bad, [])))                                          # the retry is just as bad
    r = agent.investigate("CASE-C015")
    joined = " ".join(r["warnings"])
    assert "T09999" in joined and "$777.00" in joined and "[T3]" in joined
    assert r["attempts"] == 2


def test_agent_stops_at_the_step_limit(bank, monkeypatch):
    loop = [("", [{"name": "compare_to_peers", "arguments": {"customer_id": "C015"}}])] * 3
    memo = GOOD_MEMO.replace("- The customer's usual amount is $120.00 [T2]\n", "").replace(" [T3]", " [T2]")
    monkeypatch.setattr(llm, "chat_tools", scripted(*loop, (memo, [])))
    r = agent.investigate("CASE-C015", max_steps=3)
    assert r["n_steps"] == 4 and r["warnings"] == []          # 1 case lookup + 3 rounds, then a forced memo


def test_sql_tool_is_read_only_and_cannot_see_the_answer_key(bank):
    assert "rows" in tools.run_sql("SELECT customer_id, COUNT(*) FROM transactions GROUP BY 1")
    for q in ["SELECT * FROM answer_key", "DELETE FROM flags", "SELECT 1; DROP TABLE flags",
              "SELECT status FROM review_cases", "UPDATE review_cases SET status = 'closed'"]:
        assert "error" in tools.run_sql(q), q


def test_case_tool_does_not_reveal_the_decision(bank):
    con = bank.connect()
    bank.decide(con, "CASE-C015", "escalate", "Prashasti", "structuring")
    con.commit()
    assert "escalat" not in tools.as_text(tools.get_case("CASE-C015"))


def test_unknown_tool_and_bad_arguments_do_not_crash(bank):
    assert "error" in tools.call("delete_everything", {})
    assert "error" in tools.call("customer_history", {"customer": "C015"})


def test_suggestion_parsing():
    assert agent.parse_suggestion("SUGGESTED NEXT STEP: needs info, waiting for KYC") == "needs_info"
    assert agent.parse_suggestion("Suggested next step: **Close** - known payee") == "close"
    assert agent.parse_suggestion("no suggestion here") is None


def test_case_tool_gives_time_span_and_totals(bank):
    c = tools.get_case("CASE-C015")
    assert c["flagged_count"] == 2 and c["time_span"] == "24.0 hours"
    assert c["flagged_by_type"]["deposit"] == {"count": 2, "total_amount": 18900.0}
    assert c["strong_reasons"] == ["REPEATED_NEAR_CTR_THRESHOLD"]


def test_similar_cases_ignore_weak_reasons(bank):
    con = bank.connect()
    for cid, reasons in [("CASE-C020", "NEW_RECIPIENT; MODEL_HIGH_RISK"), ("CASE-C021", "MODEL_HIGH_RISK")]:
        bank.upsert_case(con, cid, cid[-4:], 2, 1, "a", "b")
        bank.replace_rows(con, "case_transactions", cid, [(cid, f"T9{cid[-2:]}00", "2026-06-05 10:00",
                                                           "transfer", 300.0, "P1", "US", reasons)])
    con.commit()
    weak = tools.similar_past_cases("CASE-C020")
    assert weak["similar_cases"] == 0 and weak["strong_reasons"] == []     # not matched on MODEL_HIGH_RISK
    assert tools.similar_past_cases("CASE-C015")["similar_cases"] == 0


def test_judge_uses_a_schema_and_handles_bad_replies(monkeypatch):
    from finllm.evals import agent_eval
    seen = {}

    def fake_chat_json(prompt, schema, model=None, num_predict=800):
        seen["schema"] = schema
        return {"grounded": 3, "complete": 4, "neutral": 5, "useful": 9,
                "problems": ["percentile attached to the wrong field"]}
    monkeypatch.setattr(llm, "chat_json", fake_chat_json)
    monkeypatch.setattr(llm, "ask_llm", lambda prompt, **k: "grounded=1 complete=1 neutral=1 useful=4")
    s = agent_eval.judge(GOOD_MEMO, {"T1": {"x": 1}})
    assert seen["schema"]["required"][:4] == agent_eval.RUBRIC      # scores first: never cut off
    assert s["grounded"] == 3 and s["useful"] == 4                 # bad score rejected, filled by the retry
    assert "wrong field" in s["problems"]
    cut = agent_eval.parse_scores({"_raw": '{"grounded": 2, "complete": 3, "neutral": 5, "useful": 2, "problems": ["the me'})
    assert [cut[k] for k in agent_eval.RUBRIC] == [2, 3, 5, 2]       # salvaged from a reply that was cut off
    assert agent_eval.parse_scores({})["grounded"] is None          # empty reply: no crash, no fake score
