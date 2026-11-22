import pandas as pd
import pytest

from finllm.storage import db


@pytest.fixture
def tmp_db(tmp_path, monkeypatch):
    """Point the SQLite store at a throwaway file for each test."""
    monkeypatch.setattr(db, "DB_PATH", tmp_path / "test.db")
    return db


def make_tx(rows):
    """rows: (customer, 'YYYY-MM-DD HH:MM', type, amount, recipient, country)"""
    df = pd.DataFrame(rows, columns=["customer_id", "timestamp", "type", "amount", "recipient_id", "country"])
    df["timestamp"] = pd.to_datetime(df["timestamp"])
    df.insert(0, "txn_id", [f"T{i:05d}" for i in range(1, len(df) + 1)])
    return df.sort_values("timestamp").reset_index(drop=True)
