import pandas as pd

from finllm.ingestion.validate import validate_batch


def batch(n=40, day="2026-07-01"):
    return pd.DataFrame({
        "txn_id": [f"T{i:05d}" for i in range(1, n + 1)],
        "timestamp": [f"{day} 10:{i % 60:02d}:00" for i in range(n)],
        "customer_id": [f"C{(i % 50) + 1:03d}" for i in range(n)],
        "type": ["payment"] * n, "amount": [100.0 + i for i in range(n)],
        "recipient_id": ["M100"] * n, "channel": ["card"] * n, "country": ["US"] * n,
    })


def test_clean_batch_passes():
    good, bad, summary = validate_batch(batch(), "2026-07-01")
    assert summary["passed"] and len(good) == 40 and len(bad) == 0


def test_bad_rows_are_quarantined_with_reasons():
    df = batch()
    df.loc[0, "amount"] = -5.0
    df.loc[1, "timestamp"] = "2031-01-01 00:00:00"
    good, bad, summary = validate_batch(df, "2026-07-01")
    assert summary["quarantined"] == 2 and summary["loaded"] == 38 and summary["passed"]
    assert set(bad["reason"]) == {"amount: greater_than(0)", "timestamp outside the batch day"}


def test_duplicates_and_previously_loaded_ids_are_caught():
    df = pd.concat([batch(), batch().iloc[[0]]], ignore_index=True)
    good, bad, summary = validate_batch(df, "2026-07-01", already_loaded_ids=frozenset({"T00002"}))
    assert set(bad["reason"]) == {"duplicate transaction id in batch", "transaction id already loaded"}


def test_broken_export_is_rejected():
    df = batch()
    df.loc[:9, "customer_id"] = None
    _, _, summary = validate_batch(df, "2026-07-01")
    assert not summary["passed"]
