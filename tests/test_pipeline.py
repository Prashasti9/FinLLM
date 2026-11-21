"""End-to-end pipeline on a small simulated stream, without Ollama."""
import pandas as pd
import pytest

from finllm.detection import detect
from finllm.ingestion import landing, load
from finllm.pipeline import steps
from finllm.storage import db


@pytest.fixture
def small_stream(tmp_path, monkeypatch):
    """35 days, 3 customers, one structuring burst after the training window."""
    monkeypatch.setattr(db, "DB_PATH", tmp_path / "t.db")
    monkeypatch.setattr(landing, "LANDING_DIR", tmp_path / "landing")
    monkeypatch.setattr(landing, "EXPORT_DIR", tmp_path / "export")
    monkeypatch.setattr(detect, "MODEL_DIR", tmp_path / "models")
    monkeypatch.setattr(detect, "MODEL_FILE", tmp_path / "models" / "m.joblib")
    rows, n = [], 0
    for d in range(35):
        day = pd.Timestamp("2026-06-01") + pd.Timedelta(days=d)
        for c in ["C001", "C002", "C003"]:
            n += 1
            rows.append((f"T{n:05d}", day + pd.Timedelta(hours=12), c, "payment", 100.0 + d, f"M{d % 3}", "card", "US"))
    for k in range(3):    # structuring by C003 on days 32-34
        n += 1
        day = pd.Timestamp("2026-07-03") + pd.Timedelta(days=k)
        rows.append((f"T{n:05d}", day + pd.Timedelta(hours=10), "C003", "deposit", 9500.0, "SELF", "branch", "US"))
    df = pd.DataFrame(rows, columns=["txn_id", "timestamp", "customer_id", "type", "amount",
                                     "recipient_id", "channel", "country"])
    db.save_table(df[["txn_id"]].assign(pattern=["structuring" if a == 9500 else "normal" for a in df.amount]),
                  "answer_key")
    (tmp_path / "landing").mkdir()
    for day, batch in df.groupby(df.timestamp.dt.strftime("%Y-%m-%d")):
        batch.assign(timestamp=batch.timestamp.dt.strftime("%Y-%m-%d %H:%M:%S")).to_csv(
            landing.day_file(day), index=False)
    monkeypatch.setattr(load, "available_days", landing.available_days)
    return df


def test_pipeline_end_to_end(small_stream):
    results = steps.run_pipeline(use_ai=False)
    assert len(results) == 35 and not any("rejected" in r for r in results)
    trained = [r for r in results if r["score"]["trained_now"]]
    assert len(trained) == 1 and trained[0]["day"] == "2026-06-30"    # trained once, after 30 days
    flags = db.load_table("flags")
    assert {"T00106", "T00107"} <= set(flags.txn_id)                    # repeated near-CTR deposits caught
    con = db.connect()
    assert con.execute("SELECT status FROM review_cases WHERE case_id='CASE-C003'").fetchone()[0] == "open"
    assert con.execute("SELECT COUNT(*) FROM daily_metrics").fetchone()[0] == 35
    con.close()


def test_rerunning_a_day_changes_nothing(small_stream):
    steps.run_pipeline(use_ai=False)
    before = db.load_table("flags").sort_values("txn_id").reset_index(drop=True)
    steps.run_day("2026-07-04", use_ai=False)
    after = db.load_table("flags").sort_values("txn_id").reset_index(drop=True)
    pd.testing.assert_frame_equal(before, after)
    assert len(db.load_table("transactions")) == len(small_stream)


def test_stable_amounts_have_low_drift():
    import numpy as np
    rng = np.random.default_rng(0)
    base = rng.lognormal(5, 1, 2000)
    assert steps.psi(base, rng.lognormal(5, 1, 500)) < 0.1
    assert steps.psi(base, rng.lognormal(7, 1, 500)) > 0.25


def test_dagster_definitions_load():
    from finllm.pipeline.definitions import defs, days
    assert defs.resolve_job_def("daily_pipeline").name == "daily_pipeline"
    assert days.get_partition_keys()[0] == "2026-06-01" and len(days.get_partition_keys()) == 90
