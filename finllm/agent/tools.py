"""Tools the investigation agent can call. Every tool only reads data, and every fact it returns is
computed here in Python, so the model chooses what to look at but cannot change what is true.

The answer key (simulator truth) is never visible to any tool, including run_sql.
"""
import json
import re
import sqlite3

import numpy as np
import pandas as pd

from finllm.detection.detect import STRONG
from finllm.storage import db

SQL_TABLES = {"transactions", "flags", "review_cases", "case_transactions", "case_policy_evidence",
              "transaction_scores", "daily_metrics"}
SQL_MAX_ROWS = 50


def _money(x):
    return round(float(x), 2)


def get_case(case_id):
    con = db.connect()
    case = con.execute("SELECT * FROM review_cases WHERE case_id = ?", (case_id,)).fetchone()
    if not case:
        con.close()
        return {"error": f"no case {case_id}"}
    txns = [dict(r) for r in con.execute(
        "SELECT txn_id, timestamp, type, amount, recipient_id, country, reasons FROM case_transactions "
        "WHERE case_id = ? ORDER BY timestamp", (case_id,))]
    con.close()
    # Summary facts computed here so the model never has to count, add or work out time spans itself
    times = pd.to_datetime([t["timestamp"] for t in txns])
    by_type = {}
    for t in txns:
        k = by_type.setdefault(t["type"], {"count": 0, "total_amount": 0.0})
        k["count"] += 1
        k["total_amount"] = _money(k["total_amount"] + t["amount"])
    codes = sorted({c.strip() for t in txns for c in (t["reasons"] or "").split(";") if c.strip()})
    hours = (times.max() - times.min()).total_seconds() / 3600 if len(txns) else 0
    # the case's decision is deliberately not returned: the agent must investigate, not copy it
    return {"case_id": case_id, "customer_id": case["customer_id"], "risk_score": case["risk_score"],
            "flagged_count": len(txns), "total_flagged_amount": _money(sum(t["amount"] for t in txns)),
            "first_flagged": f"{times.min():%Y-%m-%d %H:%M}" if len(txns) else None,
            "last_flagged": f"{times.max():%Y-%m-%d %H:%M}" if len(txns) else None,
            "time_span": f"{hours:.1f} hours" if hours < 48 else f"{hours / 24:.1f} days",
            "flagged_by_type": by_type,
            "strong_reasons": [c for c in codes if c in STRONG],
            "other_reasons": [c for c in codes if c not in STRONG],
            "flagged_transactions": txns}


def customer_history(customer_id, days=90):
    con = db.connect()
    tx = pd.read_sql("SELECT * FROM transactions WHERE customer_id = ? ORDER BY timestamp", con, params=(customer_id,))
    flagged = {r[0] for r in con.execute("SELECT txn_id FROM flags WHERE customer_id = ?", (customer_id,))}
    con.close()
    if tx.empty:
        return {"error": f"no transactions for {customer_id}"}
    tx["timestamp"] = pd.to_datetime(tx["timestamp"])
    tx = tx[tx["timestamp"] >= tx["timestamp"].max() - pd.Timedelta(days=int(days))]
    normal = tx[~tx["txn_id"].isin(flagged)]
    base = normal if len(normal) else tx
    return {"customer_id": customer_id, "period": f"{tx.timestamp.min():%Y-%m-%d} to {tx.timestamp.max():%Y-%m-%d}",
            "transactions": len(tx), "flagged": int(tx["txn_id"].isin(flagged).sum()),
            "usual_amount_median": _money(base["amount"].median()),
            "usual_amount_95th_percentile": _money(base["amount"].quantile(0.95)),
            "largest_amount": _money(tx["amount"].max()),
            "by_type": tx["type"].value_counts().to_dict(),
            "countries": sorted(tx["country"].unique().tolist()),
            "distinct_recipients": int(tx["recipient_id"].nunique()),
            "night_transactions_before_6am": int((tx["timestamp"].dt.hour < 6).sum())}


def compare_to_peers(customer_id):
    con = db.connect()
    tx = pd.read_sql("SELECT customer_id, amount, type, country FROM transactions", con)
    con.close()
    per = tx.groupby("customer_id").agg(count=("amount", "size"), median=("amount", "median"),
                                        largest=("amount", "max"),
                                        foreign=("country", lambda c: int((c != "US").sum())))
    if customer_id not in per.index:
        return {"error": f"no transactions for {customer_id}"}
    me = per.loc[customer_id]
    share_below = lambda col: f"higher than {(per[col] < me[col]).mean():.0%} of customers"
    return {"customer_id": customer_id, "customers_compared": len(per),
            "number_of_transactions": {"this_customer": int(me["count"]), "rank": share_below("count")},
            "median_transaction_amount": {"this_customer": _money(me["median"]), "rank": share_below("median")},
            "largest_single_transaction": {"this_customer": _money(me["largest"]), "rank": share_below("largest")},
            "foreign_transactions": {"this_customer": int(me["foreign"]),
                                     "customers_with_any": int((per["foreign"] > 0).sum())}}


def search_regulation(query, k=3):
    try:
        import chromadb
        from finllm import config
        from finllm.cases.build import best_excerpt
        from finllm.rag.qa import keyword_search, search
        collection = chromadb.PersistentClient(path=str(config.CHROMA_DIR)).get_collection(config.COLLECTION_NAME)
        hits = search(collection, query, k) + keyword_search(collection, query, k)
    except Exception as err:
        return {"error": f"regulation search unavailable: {type(err).__name__}"}
    seen, out = set(), []
    for chunk_id, text, meta, _ in hits:
        if chunk_id in seen:
            continue
        seen.add(chunk_id)
        excerpt, _ = best_excerpt(text, query, 360)
        out.append({"source": meta["source"], "page": int(meta["page"]), "excerpt": excerpt})
    return {"query": query, "passages": out[:k]}


def similar_past_cases(case_id):
    """Other cases sharing a STRONG reason code with this one, and how they were decided.

    Weak or model-only codes (NEW_RECIPIENT, MODEL_HIGH_RISK, ...) are shared by most cases, so
    matching on them made innocent cases look like genuine ones."""
    con = db.connect()
    rows = pd.read_sql("SELECT case_id, reasons FROM case_transactions", con)
    status = dict(con.execute("SELECT case_id, status FROM review_cases").fetchall())
    con.close()
    codes = lambda s: {c.strip() for c in (s or "").split(";") if c.strip()}
    by_case = rows.groupby("case_id")["reasons"].apply(lambda r: set().union(*map(codes, r)))
    if case_id not in by_case:
        return {"error": f"no case {case_id}"}
    mine = by_case[case_id] & STRONG
    if not mine:
        return {"case_id": case_id, "strong_reasons": [], "similar_cases": 0,
                "note": "this case has no strong reason code, so no case is comparable on strong evidence"}
    similar = [{"case_id": c, "shared_strong_reasons": sorted(mine & r), "status": status.get(c, "unknown")}
               for c, r in by_case.items() if c != case_id and mine & r]
    decided = [s for s in similar if s["status"] in ("escalated", "closed")]
    return {"case_id": case_id, "strong_reasons": sorted(mine), "similar_cases": len(similar),
            "decided": {k: sum(s["status"] == k for s in decided) for k in ("escalated", "closed")},
            "examples": sorted(similar, key=lambda s: -len(s["shared_strong_reasons"]))[:6]}


def _authorizer(action, arg1, arg2, dbname, source):
    """Allow only reading from the permitted tables; deny everything else (writes, PRAGMA, attach)."""
    if action == sqlite3.SQLITE_SELECT:
        return sqlite3.SQLITE_OK
    if action == sqlite3.SQLITE_READ:
        if arg1 == "review_cases" and arg2 == "status":       # same reason as in get_case
            return sqlite3.SQLITE_DENY
        return sqlite3.SQLITE_OK if arg1 in SQL_TABLES or arg1 is None else sqlite3.SQLITE_DENY
    if action == sqlite3.SQLITE_FUNCTION:
        return sqlite3.SQLITE_OK
    return sqlite3.SQLITE_DENY


def run_sql(query):
    q = query.strip().rstrip(";")
    if ";" in q or not re.match(r"(?is)^\s*(select|with)\b", q):
        return {"error": "only a single SELECT statement is allowed"}
    try:
        con = sqlite3.connect(f"file:{db.DB_PATH}?mode=ro", uri=True)
        con.set_authorizer(_authorizer)
        cur = con.execute(q)
        cols = [c[0] for c in cur.description]
        rows = cur.fetchmany(SQL_MAX_ROWS + 1)
        con.close()
    except sqlite3.Error as err:
        return {"error": f"query refused or failed: {err}. Allowed tables: {sorted(SQL_TABLES)}"}
    return {"columns": cols, "rows": [list(r) for r in rows[:SQL_MAX_ROWS]],
            "truncated": len(rows) > SQL_MAX_ROWS}


TOOLS = {"get_case": get_case, "customer_history": customer_history, "compare_to_peers": compare_to_peers,
         "search_regulation": search_regulation, "similar_past_cases": similar_past_cases, "run_sql": run_sql}


def _schema(name, description, properties, required):
    return {"type": "function", "function": {"name": name, "description": description, "parameters": {
        "type": "object", "properties": properties, "required": required}}}


SCHEMAS = [
    _schema("get_case", "The case: customer, status, risk score and every flagged transaction with its reasons.",
            {"case_id": {"type": "string", "description": "e.g. CASE-C015"}}, ["case_id"]),
    _schema("customer_history", "The customer's normal behaviour: usual amounts, types, countries, recipients.",
            {"customer_id": {"type": "string"}, "days": {"type": "integer", "description": "look-back, default 90"}},
            ["customer_id"]),
    _schema("compare_to_peers", "How this customer compares with all other customers (percentiles).",
            {"customer_id": {"type": "string"}}, ["customer_id"]),
    _schema("search_regulation", "Search the FFIEC Suspicious Activity Reporting manual. Returns pages and excerpts.",
            {"query": {"type": "string", "description": "what to look for, e.g. 'structuring cash deposits'"}},
            ["query"]),
    _schema("similar_past_cases", "Other cases with the same reason codes and how analysts decided them.",
            {"case_id": {"type": "string"}}, ["case_id"]),
    _schema("run_sql", "Read-only SQL (SQLite, one SELECT) on tables: " + ", ".join(sorted(SQL_TABLES)) +
            f". At most {SQL_MAX_ROWS} rows. Use only if the other tools cannot answer.",
            {"query": {"type": "string"}}, ["query"]),
]


def call(name, arguments):
    """Run a tool by name with the model's arguments; unknown tools or bad arguments return an error
    the model can read, instead of crashing the investigation."""
    if name not in TOOLS:
        return {"error": f"unknown tool {name}; available: {sorted(TOOLS)}"}
    try:
        return TOOLS[name](**(arguments or {}))
    except TypeError as err:
        return {"error": f"bad arguments for {name}: {err}"}


def as_text(result):
    return json.dumps(result, default=lambda o: o.item() if isinstance(o, np.generic) else str(o))
