"""SQLite store: transactions, detector flags, review cases, evidence, reports, decisions and an audit log."""
import os
import sqlite3
from datetime import datetime

from finllm import config

DB_PATH = config.BASE_DIR / "data" / "finllm.db"

SCHEMA_VERSION = 3   # 1 = pandas tables (no keys); 2 = every table defined here; 3 = monitoring columns

DATA_SCHEMA = """
-- ---------- warehouse: raw data, quality and detection ----------
CREATE TABLE IF NOT EXISTS transactions (
    txn_id       TEXT PRIMARY KEY,              -- a transaction can be loaded only once
    timestamp    TEXT NOT NULL,                 -- ISO text 'YYYY-MM-DD HH:MM:SS' (SQLite has no date type)
    customer_id  TEXT NOT NULL,
    type         TEXT NOT NULL CHECK (type IN ('payment', 'transfer', 'deposit', 'withdrawal')),
    amount       REAL NOT NULL CHECK (amount > 0),
    recipient_id TEXT NOT NULL,
    channel      TEXT,
    country      TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_transactions_customer_time ON transactions (customer_id, timestamp);
CREATE INDEX IF NOT EXISTS idx_transactions_day ON transactions (substr(timestamp, 1, 10));

CREATE TABLE IF NOT EXISTS answer_key (       -- simulator truth, used only for evaluation
    txn_id  TEXT PRIMARY KEY,
    pattern TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS quarantine (       -- rows that failed the data contract, kept as received
    txn_id TEXT, timestamp TEXT, customer_id TEXT, type TEXT, amount TEXT,
    recipient_id TEXT, channel TEXT, country TEXT,
    batch_day TEXT NOT NULL,
    reason    TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_quarantine_day ON quarantine (batch_day);

CREATE TABLE IF NOT EXISTS ingestion_log (    -- one row per load attempt of a daily file
    day         TEXT NOT NULL,
    received    INTEGER NOT NULL,
    loaded      INTEGER NOT NULL,
    quarantined INTEGER NOT NULL,
    bad_share   REAL NOT NULL,
    passed      INTEGER NOT NULL,
    run_at      TEXT NOT NULL,
    PRIMARY KEY (day, run_at)
);

CREATE TABLE IF NOT EXISTS flags (            -- detector output, one row per flagged transaction
    txn_id        TEXT PRIMARY KEY,
    timestamp     TEXT NOT NULL,
    customer_id   TEXT NOT NULL,
    type          TEXT, amount REAL, recipient_id TEXT, country TEXT,
    risk_score    INTEGER NOT NULL,
    source        TEXT NOT NULL,                -- which layers flagged it, e.g. rules+model
    reasons_text  TEXT NOT NULL,
    model_version TEXT
);
CREATE INDEX IF NOT EXISTS idx_flags_customer ON flags (customer_id);
CREATE INDEX IF NOT EXISTS idx_flags_day ON flags (substr(timestamp, 1, 10));

CREATE TABLE IF NOT EXISTS daily_metrics (    -- one row per processed day
    day               TEXT PRIMARY KEY,
    received          INTEGER, loaded INTEGER, quarantined INTEGER, batch_passed INTEGER,
    flags_today       INTEGER, open_cases INTEGER,
    precision_to_date REAL, recall_to_date REAL,
    amount_psi        REAL,                     -- drift of the last 7 days vs the training window
    model_version     TEXT,
    alert_rate        REAL,                     -- flags / transactions loaded that day
    mean_model_prob   REAL,                     -- average supervised score that day
    max_feature_psi   REAL,                     -- largest drift across model features (last 7 days)
    drift_feature     TEXT                      -- which feature drifted most
);

CREATE TABLE IF NOT EXISTS transaction_scores (   -- supervised model probability for every transaction
    txn_id        TEXT PRIMARY KEY,
    timestamp     TEXT NOT NULL,
    customer_id   TEXT NOT NULL,
    model_prob    REAL NOT NULL CHECK (model_prob BETWEEN 0 AND 1),
    model_version TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_scores_day ON transaction_scores (substr(timestamp, 1, 10));

CREATE TABLE IF NOT EXISTS analyst_labels (   -- training labels from analyst decisions on cases
    txn_id        TEXT PRIMARY KEY,
    label         INTEGER NOT NULL CHECK (label IN (0, 1)),   -- 1 escalated, 0 closed as false alarm
    case_id       TEXT NOT NULL,
    decided_by    TEXT NOT NULL,
    decided_at    TEXT NOT NULL,
    txn_timestamp TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS transaction_reviews (  -- an analyst's verdict on single transactions in a case
    txn_id      TEXT PRIMARY KEY,
    case_id     TEXT NOT NULL,
    verdict     INTEGER NOT NULL CHECK (verdict IN (0, 1)),   -- 1 supports the report, 0 is normal activity
    reviewer    TEXT NOT NULL,
    reviewed_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS model_monitoring ( -- drift of each model feature, last 7 days vs training data
    day     TEXT NOT NULL,
    feature TEXT NOT NULL,
    psi     REAL NOT NULL,
    PRIMARY KEY (day, feature)
);
"""

SCHEMA = DATA_SCHEMA + """
-- ---------- case workflow ----------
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
CREATE TABLE IF NOT EXISTS agent_runs (       -- one row per AI investigation of a case
    run_id     TEXT PRIMARY KEY,
    case_id    TEXT NOT NULL,
    started_at TEXT NOT NULL,
    model      TEXT NOT NULL,
    n_steps    INTEGER NOT NULL,
    tools_used TEXT NOT NULL,                  -- JSON list of tool calls in order
    memo       TEXT NOT NULL,
    suggestion TEXT,                           -- escalate, close or needs_info (a suggestion, not a decision)
    checks     TEXT NOT NULL,                  -- 'passed' or the warnings
    seconds    REAL NOT NULL,
    trace_id   TEXT                            -- links to llm_traces and the MLflow trace
);
CREATE INDEX IF NOT EXISTS idx_agent_runs_case ON agent_runs (case_id, started_at);

CREATE TABLE IF NOT EXISTS llm_traces (       -- every LLM call and tool call, as spans of a trace
    span_id       TEXT PRIMARY KEY,
    trace_id      TEXT NOT NULL,
    parent_id     TEXT,
    name          TEXT NOT NULL,
    kind          TEXT NOT NULL,               -- AGENT, LLM, TOOL, RETRIEVER, CHAIN
    model         TEXT,
    inputs        TEXT,                        -- JSON, long text truncated
    outputs       TEXT,
    status        TEXT NOT NULL,               -- ok or error
    started_at    TEXT NOT NULL,
    ms            REAL NOT NULL,
    prompt_tokens INTEGER,
    output_tokens INTEGER
);
CREATE INDEX IF NOT EXISTS idx_llm_traces_trace ON llm_traces (trace_id);

CREATE INDEX IF NOT EXISTS idx_evidence_case ON case_policy_evidence (case_id);
CREATE INDEX IF NOT EXISTS idx_reports_case ON case_reports (case_id, created_at);
CREATE INDEX IF NOT EXISTS idx_audit_case ON case_audit_log (case_id, timestamp);
"""
DATA_TABLES = ["transactions", "answer_key", "quarantine", "ingestion_log", "flags", "daily_metrics"]
V3_COLUMNS = {"daily_metrics": [("alert_rate", "REAL"), ("mean_model_prob", "REAL"),
                                ("max_feature_psi", "REAL"), ("drift_feature", "TEXT")]}


def now():
    return datetime.now().isoformat(timespec="milliseconds")   # fine enough to order a report after its case update


def _migrate_v3(con):
    """Version 2 to 3: add the monitoring columns to daily_metrics (new tables are created by SCHEMA)."""
    added = []
    for table, columns in V3_COLUMNS.items():
        if not con.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)).fetchone():
            continue
        have = {r[1] for r in con.execute(f"PRAGMA table_info({table})")}
        for name, kind in columns:
            if name not in have:
                con.execute(f"ALTER TABLE {table} ADD COLUMN {name} {kind}")
                added.append(f"{table}.{name}")
    con.execute("PRAGMA user_version = 3")
    return added


def _migrate(con):
    """Version 1 to 2: rebuild tables that pandas created without keys, keeping their rows.

    Each old table is renamed, the new table is created, rows are copied (duplicates by key are
    dropped and counted), and the old table is removed, all in one transaction.
    """
    report = {}
    con.execute("BEGIN")
    try:
        for table in DATA_TABLES:
            if not con.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)).fetchone():
                continue
            con.execute(f"ALTER TABLE {table} RENAME TO {table}_v1")
        for statement in DATA_SCHEMA.split(";"):
            if statement.strip():
                con.execute(statement)
        for table in DATA_TABLES:
            if not con.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",
                               (f"{table}_v1",)).fetchone():
                continue
            new_cols = [r[1] for r in con.execute(f"PRAGMA table_info({table})")]
            old_cols = [r[1] for r in con.execute(f"PRAGMA table_info({table}_v1)")]
            cols = ", ".join(f'"{c}"' for c in new_cols if c in old_cols)
            before = con.execute(f"SELECT COUNT(*) FROM {table}_v1").fetchone()[0]
            con.execute(f"INSERT OR IGNORE INTO {table} ({cols}) SELECT {cols} FROM {table}_v1")
            after = con.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0]
            con.execute(f"DROP TABLE {table}_v1")
            report[table] = (before, after)
        con.execute("PRAGMA user_version = 2")
        con.execute("COMMIT")
    except Exception:
        con.execute("ROLLBACK")
        raise
    return report


def connect():
    DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(DB_PATH, timeout=10)
    con.row_factory = sqlite3.Row
    # WAL lets the API, dashboard and pipeline read while one of them writes ("database is locked" otherwise).
    # Docker Compose sets FINLLM_SQLITE_WAL=0: WAL needs shared memory, which a Mac folder shared into
    # containers does not reliably provide, so there the classic rollback journal plus a busy timeout is used.
    con.execute("PRAGMA journal_mode=" + ("WAL" if os.environ.get("FINLLM_SQLITE_WAL", "1") != "0" else "DELETE"))
    con.execute("PRAGMA busy_timeout=10000")
    version = con.execute("PRAGMA user_version").fetchone()[0]
    if version < 2:                                 # migrations run in order, each once
        con.isolation_level = None                  # manual transaction for the migration
        report = _migrate(con)
        con.isolation_level = ""
        for table, (before, after) in report.items():
            note = f", {before - after} duplicate rows dropped" if before != after else ""
            print(f"Schema upgrade: {table} rebuilt with its defined schema ({after} rows kept{note})")
    if version < 3:
        added = _migrate_v3(con)
        con.commit()
        if added:
            print(f"Schema upgrade to version 3: added {', '.join(added)}")
    con.executescript(SCHEMA)
    return con


def _value(v):
    """Plain Python values for sqlite3 (no numpy scalars, NaN becomes NULL)."""
    import pandas as pd
    if v is None or (not isinstance(v, (str, bytes)) and pd.isna(v)):
        return None
    return v.item() if hasattr(v, "item") else v


def insert_df(con, table, df, replace=False, strict=True):
    """Insert a DataFrame into a defined table. Keys and constraints are enforced by SQLite.

    strict: an unknown column is an error (catches schema drift); quarantine uses strict=False
    because it stores whatever the bank sent.
    """
    cols = [r[1] for r in con.execute(f"PRAGMA table_info({table})")]
    unknown = [c for c in df.columns if c not in cols]
    if unknown and strict:
        raise ValueError(f"{table} has no column(s) {unknown}")
    use = [c for c in df.columns if c in cols]
    if not use or df.empty:
        return 0
    verb = "INSERT OR REPLACE" if replace else "INSERT"
    sql = f"{verb} INTO {table} ({', '.join(use)}) VALUES ({', '.join('?' * len(use))})"
    con.executemany(sql, [tuple(_value(v) for v in row) for row in df[use].itertuples(index=False)])
    return len(df)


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
    """Replace all rows of a defined table (the table and its keys stay)."""
    con = connect()
    try:
        con.execute(f"DELETE FROM {table}")
        insert_df(con, table, df)
        con.commit()
    except Exception:
        con.rollback()
        raise
    finally:
        con.close()


def clear_tables(tables):
    con = connect()
    for table in tables:
        con.execute(f"DELETE FROM {table}")
    con.commit()
    con.close()


def load_table(table, parse_dates=None):
    """Read a whole table into pandas, or None if it has no rows yet."""
    import pandas as pd
    con = connect()
    df = pd.read_sql(f"SELECT * FROM {table}", con, parse_dates=parse_dates)
    con.close()
    return df if len(df) else None
