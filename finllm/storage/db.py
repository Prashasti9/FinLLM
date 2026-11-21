"""SQLite store: transactions, detector flags, review cases, evidence, reports, decisions and an audit log."""
import sqlite3
from datetime import datetime

from finllm import config

DB_PATH = config.BASE_DIR / "data" / "finllm.db"

SCHEMA = """
CREATE TABLE IF NOT EXISTS review_cases (
    case_id      TEXT PRIMARY KEY,          -- e.g. CASE-C015, one per flagged customer
    customer_id  TEXT NOT NULL,
    risk_score   INTEGER NOT NULL,
    n_flagged    INTEGER NOT NULL,
    flagged_from TEXT,
    flagged_to   TEXT,
    status       TEXT NOT NULL DEFAULT 'open',   -- open, escalated, closed, needs_info
    created_at   TEXT NOT NULL,
    updated_at   TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS case_transactions (
    case_id   TEXT NOT NULL,
    txn_id    TEXT NOT NULL,
    timestamp TEXT, type TEXT, amount REAL, recipient_id TEXT, country TEXT,
    reasons   TEXT,
    PRIMARY KEY (case_id, txn_id)
);
CREATE TABLE IF NOT EXISTS case_policy_evidence (
    case_id  TEXT NOT NULL,
    topic    TEXT NOT NULL,      -- why this passage was pulled, e.g. SAR filing threshold
    source   TEXT NOT NULL,
    page     INTEGER NOT NULL,
    excerpt  TEXT NOT NULL,
    method   TEXT NOT NULL       -- dense or keyword
);
CREATE TABLE IF NOT EXISTS case_reports (
    case_id     TEXT NOT NULL,
    why_text    TEXT NOT NULL,   -- computed in Python
    narrative   TEXT NOT NULL,   -- AI-drafted
    checks      TEXT NOT NULL,   -- 'passed' or the warnings
    model       TEXT NOT NULL,
    created_at  TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS case_audit_log (
    case_id   TEXT NOT NULL,
    action    TEXT NOT NULL,     -- case_created, evidence_linked, report_generated, decision
    actor     TEXT NOT NULL,     -- system or the analyst's name
    detail    TEXT,
    timestamp TEXT NOT NULL
);
"""


def now():
    return datetime.now().isoformat(timespec="milliseconds")   # fine enough to order a report after its case update


def connect():
    DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(DB_PATH)
    con.row_factory = sqlite3.Row
    con.executescript(SCHEMA)
    return con


def log(con, case_id, action, actor="system", detail=""):
    con.execute("INSERT INTO case_audit_log VALUES (?, ?, ?, ?, ?)",
                (case_id, action, actor, detail, now()))


def upsert_case(con, case_id, customer_id, risk_score, n_flagged, flagged_from, flagged_to):
    """Create the case if new; if it exists, refresh the numbers but keep its status and history."""
    exists = con.execute("SELECT 1 FROM review_cases WHERE case_id = ?", (case_id,)).fetchone()
    if exists:
        con.execute("""UPDATE review_cases SET risk_score=?, n_flagged=?, flagged_from=?, flagged_to=?,
                       updated_at=? WHERE case_id=?""",
                    (risk_score, n_flagged, flagged_from, flagged_to, now(), case_id))
        return False
    con.execute("INSERT INTO review_cases VALUES (?, ?, ?, ?, ?, ?, 'open', ?, ?)",
                (case_id, customer_id, risk_score, n_flagged, flagged_from, flagged_to, now(), now()))
    log(con, case_id, "case_created", detail=f"risk score {risk_score}, {n_flagged} flagged transactions")
    return True


def replace_rows(con, table, case_id, rows):
    """Swap a case's transactions or evidence for the latest detection run."""
    con.execute(f"DELETE FROM {table} WHERE case_id = ?", (case_id,))
    if rows:
        marks = ", ".join("?" * len(rows[0]))
        con.executemany(f"INSERT INTO {table} VALUES ({marks})", rows)


def save_report(con, case_id, why_text, narrative, checks, model):
    con.execute("INSERT INTO case_reports VALUES (?, ?, ?, ?, ?, ?)",
                (case_id, why_text, narrative, checks, model, now()))
    log(con, case_id, "report_generated", detail=f"checks: {checks}")


DECISIONS = {"escalate": "escalated", "close": "closed", "needs_info": "needs_info"}


def decide(con, case_id, decision, analyst, note):
    """Record a human decision. Requires a note so every decision is explained."""
    if decision not in DECISIONS:
        raise ValueError(f"decision must be one of {list(DECISIONS)}")
    if not note.strip():
        raise ValueError("a note explaining the decision is required")
    con.execute("UPDATE review_cases SET status=?, updated_at=? WHERE case_id=?",
                (DECISIONS[decision], now(), case_id))
    log(con, case_id, "decision", actor=analyst, detail=f"{decision}: {note}")


def save_table(df, table):
    """Replace a whole table with a pandas DataFrame (used for transactions, answer key and flags)."""
    con = connect()
    df.to_sql(table, con, if_exists="replace", index=False)
    con.commit()
    con.close()


def load_table(table, parse_dates=None):
    """Read a whole table into pandas, or None if it does not exist yet."""
    import pandas as pd
    con = connect()
    exists = con.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)).fetchone()
    df = pd.read_sql(f"SELECT * FROM {table}", con, parse_dates=parse_dates) if exists else None
    con.close()
    return df
