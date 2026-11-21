import pytest


def test_case_keeps_status_and_history_on_refresh(tmp_db):
    con = tmp_db.connect()
    assert tmp_db.upsert_case(con, "CASE-C1", "C1", 10, 2, "a", "b") is True
    tmp_db.decide(con, "CASE-C1", "escalate", "analyst", "pattern below CTR threshold")
    assert tmp_db.upsert_case(con, "CASE-C1", "C1", 12, 3, "a", "b") is False
    row = con.execute("SELECT status, risk_score FROM review_cases").fetchone()
    assert (row["status"], row["risk_score"]) == ("escalated", 12)


def test_decision_requires_a_note_and_is_audited(tmp_db):
    con = tmp_db.connect()
    tmp_db.upsert_case(con, "CASE-C1", "C1", 10, 2, "a", "b")
    with pytest.raises(ValueError):
        tmp_db.decide(con, "CASE-C1", "close", "analyst", "   ")
    tmp_db.decide(con, "CASE-C1", "close", "Prashasti", "documented business reason")
    actions = [(r["action"], r["actor"]) for r in con.execute("SELECT * FROM case_audit_log")]
    assert actions == [("case_created", "system"), ("decision", "Prashasti")]


def test_unknown_decision_is_rejected(tmp_db):
    con = tmp_db.connect()
    with pytest.raises(ValueError):
        tmp_db.decide(con, "CASE-C1", "approve", "analyst", "note")
