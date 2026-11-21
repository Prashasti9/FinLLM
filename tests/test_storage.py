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


def _tx(txn_id, day="2026-06-01"):
    import pandas as pd
    return pd.DataFrame([{"txn_id": txn_id, "timestamp": f"{day} 10:00:00", "customer_id": "C001",
                          "type": "payment", "amount": 10.0, "recipient_id": "M1", "channel": "card",
                          "country": "US"}])


def test_database_rejects_a_duplicate_transaction(tmp_db):
    import sqlite3
    con = tmp_db.connect()
    tmp_db.insert_df(con, "transactions", _tx("T00001"))
    with pytest.raises(sqlite3.IntegrityError):
        tmp_db.insert_df(con, "transactions", _tx("T00001"))


def test_database_rejects_invalid_values(tmp_db):
    import sqlite3
    con = tmp_db.connect()
    bad = _tx("T00002").assign(amount=-5.0)
    with pytest.raises(sqlite3.IntegrityError):
        tmp_db.insert_df(con, "transactions", bad)
    with pytest.raises(sqlite3.IntegrityError):
        tmp_db.insert_df(con, "transactions", _tx("T00003").assign(customer_id=None))


def test_unknown_column_is_schema_drift(tmp_db):
    con = tmp_db.connect()
    with pytest.raises(ValueError):
        tmp_db.insert_df(con, "transactions", _tx("T00004").assign(surprise=1))


def test_old_pandas_tables_are_upgraded_with_rows_kept(tmp_db):
    import sqlite3
    old = sqlite3.connect(tmp_db.DB_PATH)                       # a version 1 database: no keys, duplicates
    rows = _tx("T00001")
    import pandas as pd
    pd.concat([rows, rows, _tx("T00002")]).to_sql("transactions", old, index=False)
    old.commit()
    old.close()
    con = tmp_db.connect()
    assert con.execute("PRAGMA user_version").fetchone()[0] == tmp_db.SCHEMA_VERSION
    assert con.execute("SELECT COUNT(*) FROM transactions").fetchone()[0] == 2   # duplicate dropped
    pk = [r[1] for r in con.execute("PRAGMA table_info(transactions)") if r[5]]
    assert pk == ["txn_id"]
    indexes = {r[1] for r in con.execute("PRAGMA index_list(transactions)")}
    assert "idx_transactions_customer_time" in indexes
