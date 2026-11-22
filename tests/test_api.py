"""The web API, tested against a small throwaway database (no Ollama, no MLflow)."""
import pandas as pd
import pytest
from fastapi.testclient import TestClient

from finllm.agent import tracing
from finllm.api import main as api
from finllm.detection import detect, supervised


@pytest.fixture
def client(tmp_db, monkeypatch):
    monkeypatch.setattr(tracing, "ENABLED", False)
    monkeypatch.setattr(supervised, "load_champion", lambda: None)
    monkeypatch.setattr(detect, "load_anomaly_model", lambda: None)
    monkeypatch.delenv("FINLLM_API_KEY", raising=False)
    con = tmp_db.connect()
    days = pd.date_range("2026-06-01 12:00", periods=40, freq="D")
    tx = pd.DataFrame({"txn_id": [f"T{i:05d}" for i in range(1, 41)],
                       "timestamp": days.strftime("%Y-%m-%d %H:%M:%S"), "customer_id": "C015",
                       "type": "payment", "amount": 100.0, "recipient_id": "M1", "channel": "card", "country": "US"})
    tmp_db.insert_df(con, "transactions", tx)
    tmp_db.upsert_case(con, "CASE-C015", "C015", 9, 1, "2026-07-01 10:00", "2026-07-01 10:00")
    tmp_db.replace_rows(con, "case_transactions", "CASE-C015", [
        ("CASE-C015", "T00031", "2026-07-01 12:00", "payment", 100.0, "M1", "US", "REPEATED_NEAR_CTR_THRESHOLD")])
    con.commit()
    return TestClient(api.app)


def test_health_reports_each_part(client):
    h = client.get("/health").json()
    assert h["database"] is True and h["transactions_loaded"] == 40 and h["open_cases"] == 1
    assert h["status"] in ("ok", "degraded")


def test_case_list_and_detail(client):
    assert [c["case_id"] for c in client.get("/cases").json()] == ["CASE-C015"]
    detail = client.get("/cases/CASE-C015").json()
    assert detail["transactions"][0]["txn_id"] == "T00031" and detail["audit_trail"][0]["action"] == "case_created"
    assert client.get("/cases/CASE-C999").status_code == 404


def test_decision_is_validated_logged_and_becomes_a_label(client):
    bad = client.post("/cases/CASE-C015/decision", json={"decision": "approve", "analyst": "P", "note": "fine"})
    assert bad.status_code == 422                                   # not one of the three decisions
    assert client.post("/cases/CASE-C015/decision",
                       json={"decision": "escalate", "analyst": "P", "note": ""}).status_code == 422
    ok = client.post("/cases/CASE-C015/decision",
                     json={"decision": "escalate", "analyst": "Prashasti", "note": "deposits under the CTR limit"})
    assert ok.json() == {"case_id": "CASE-C015", "status": "escalated", "training_labels": 1}
    trail = client.get("/cases/CASE-C015").json()["audit_trail"]
    assert trail[-1]["actor"] == "Prashasti" and trail[-1]["action"] == "decision"


def test_score_new_transactions_without_saving_them(client, tmp_db):
    body = {"transactions": [
        {"txn_id": "N1", "timestamp": "2026-07-11T10:00:00", "customer_id": "C015", "type": "deposit",
         "amount": 9500, "recipient_id": "SELF", "country": "US"},
        {"txn_id": "N2", "timestamp": "2026-07-11T11:00:00", "customer_id": "C015", "type": "deposit",
         "amount": 9600, "recipient_id": "SELF", "country": "US"},
        {"txn_id": "N3", "timestamp": "2026-07-11T12:00:00", "customer_id": "C015", "type": "payment",
         "amount": 95, "recipient_id": "M1", "country": "US"}]}
    out = {r["txn_id"]: r for r in client.post("/score", json=body).json()}
    assert out["N2"]["flagged"] and "REPEATED_NEAR_CTR_THRESHOLD" in out["N2"]["reasons"]
    assert not out["N3"]["flagged"]
    con = tmp_db.connect()
    assert con.execute("SELECT COUNT(*) FROM transactions").fetchone()[0] == 40     # nothing saved
    assert client.post("/score", json={"transactions": [{**body["transactions"][0], "txn_id": "T00001"}]}
                       ).status_code == 409                                         # already loaded
    assert client.post("/score", json={"transactions": [{**body["transactions"][0], "amount": -5}]}
                       ).status_code == 422


def test_investigation_runs_as_a_background_job(client, monkeypatch):
    from finllm.agent import investigate as agent
    monkeypatch.setattr(agent, "investigate", lambda case_id: {"run_id": "r1", "suggestion": "escalate",
                                                               "checks": "passed", "memo": "FINDINGS: ..."})
    job = client.post("/cases/CASE-C015/investigate").json()
    assert job["status"] in ("queued", "running", "done")
    import time
    for _ in range(50):
        state = client.get(f"/jobs/{job['job_id']}").json()
        if state["status"] == "done":
            break
        time.sleep(0.05)
    assert state["suggestion"] == "escalate" and state["checks"] == "passed"
    assert client.get("/jobs/nope").status_code == 404


def test_api_key_is_enforced_when_set(client, monkeypatch):
    monkeypatch.setenv("FINLLM_API_KEY", "s3cret")
    assert client.get("/cases").status_code == 401
    assert client.get("/cases", headers={"X-API-Key": "s3cret"}).status_code == 200
    assert client.get("/health").status_code == 200                                 # health stays open
