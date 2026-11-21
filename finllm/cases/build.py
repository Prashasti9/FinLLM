"""Turn detector flags into review cases in SQLite, and link each case to the regulation it relates to.

Policy linking uses fixed search queries per topic (no LLM), so the same alert always cites the same pages.
"""
import re

import chromadb

from finllm import config
from finllm.storage import db
from finllm.rag.qa import search, keyword_search
from finllm.cases.explain import run_detection

# Every topic has a fixed search query and the pages where the FFIEC manual actually covers it,
# so the linking can be checked automatically. Pages were confirmed by searching the indexed text.
STANDARD_TOPICS = {   # linked for every case
    "SAR filing thresholds": (
        "criminal violations involving insider abuse in any amount, aggregating $5,000 or more when a "
        "suspect can be identified, $25,000 or more regardless of a potential suspect", {1}),
    "SAR filing deadline": (
        "SAR filed no later than 30 calendar days from the date of the initial detection of facts", {12}),
    "Legitimate reasons for unusual activity": (
        "legitimate transactions could raise a red flag inconsistent with normal account activity "
        "real estate investment inheritance gift", {12}),
}

REASON_TOPICS = {     # linked depending on why the customer was flagged
    "Cash structuring below the CTR threshold": (
        "cash structuring techniques often involve transactions slightly under the CTR threshold", {8}),
    "Activity inconsistent with expected activity": (
        "identified activity is consistent with the stated account purpose and expected activity "
        "deviations from expected activity", {7}),
    "Funds transfer monitoring": (
        "suspicious activity filter reports larger dollar funds transfer transactions", {7}),
    "Transfers involving foreign or higher-risk locations": (
        "transactions to or from foreign geographies higher-risk geographic locations", {6, 7}),
    "Automated identification of unusual activity": (
        "monitoring systems identify individual transactions patterns of unusual activity "
        "or deviations from expected activity", {7}),
}

REASON_TO_TOPIC = {
    "REPEATED_NEAR_CTR_THRESHOLD": "Cash structuring below the CTR threshold",
    "NEAR_CTR_THRESHOLD": "Cash structuring below the CTR threshold",
    "LARGE_VS_HISTORY": "Activity inconsistent with expected activity",
    "DORMANT_REACTIVATION": "Activity inconsistent with expected activity",
    "HIGH_VELOCITY": "Funds transfer monitoring",
    "NEW_RECIPIENT": "Funds transfer monitoring",
    "NEW_RECIPIENT_LARGE": "Funds transfer monitoring",
    "FOREIGN_DESTINATION": "Transfers involving foreign or higher-risk locations",
    "ML_ANOMALY": "Automated identification of unusual activity",
    "MODEL_HIGH_RISK": "Automated identification of unusual activity",
}

STOPWORDS = {"that", "with", "from", "this", "than", "have", "been", "were", "their", "which",
             "when", "more", "such", "into", "also", "only", "should", "could", "would", "often"}
_cache = {}


def words(text):
    return {w for w in re.findall(r"[a-z0-9$,]+", text.lower()) if len(w) > 3 and w not in STOPWORDS}


def best_excerpt(text, query, max_len=420):
    """The sentence that shares the most words with the query, with one sentence either side."""
    sentences = re.split(r"(?<=[.;])\s+", text)
    q = words(query)
    scores = [len(words(s) & q) for s in sentences]
    i = max(range(len(sentences)), key=lambda k: scores[k])
    excerpt = " ".join(sentences[max(i - 1, 0):i + 2]).strip()
    return (excerpt[:max_len] + "...") if len(excerpt) > max_len else excerpt, scores[i]


def find_passages(collection, query):
    """Best meaning-based and keyword match; keep only passages whose best sentence matches the query."""
    if query not in _cache:
        hits = [(h, "dense") for h in search(collection, query, 1)]
        hits += [(h, "keyword") for h in keyword_search(collection, query, 1)]
        seen, out = set(), []
        for (chunk_id, text, meta, _), method in hits:
            if chunk_id in seen:
                continue
            seen.add(chunk_id)
            excerpt, score = best_excerpt(text, query)
            out.append((meta["source"], meta["page"], excerpt, method, score))
        strong = [o for o in out if o[4] >= 3]
        _cache[query] = [o[:4] for o in (strong or out[:1])]   # always keep at least one passage
    return _cache[query]


def open_collection():
    client = chromadb.PersistentClient(path=str(config.CHROMA_DIR))
    return client.get_collection(config.COLLECTION_NAME)


def build_cases(customer_ids=None, df=None, link_policy=True, collection=None):
    """Open or refresh a case per flagged customer and link the regulation pages.

    customer_ids: only these customers (the pipeline passes the ones flagged on the new day).
    Returns (cases touched, new cases, topic checks {topic: [expected page found, cases]}).
    """
    df = run_detection() if df is None else df
    flagged = df[df.flagged]
    ranked = flagged.groupby("customer_id")["risk_score"].sum().sort_values(ascending=False)
    if customer_ids is not None:
        ranked = ranked[ranked.index.isin(list(customer_ids))]
    if link_policy and collection is None:
        collection = open_collection()

    con = db.connect()
    new = 0
    topic_checks = {}
    for cid, score in ranked.items():
        case_id = f"CASE-{cid}"
        rows = flagged[flagged.customer_id == cid]
        new += db.upsert_case(con, case_id, cid, int(score), len(rows),
                              f"{rows.timestamp.min():%Y-%m-%d %H:%M}", f"{rows.timestamp.max():%Y-%m-%d %H:%M}")

        db.replace_rows(con, "case_transactions", case_id, [
            (case_id, t.txn_id, f"{t.timestamp:%Y-%m-%d %H:%M}", t.type, float(t.amount),
             t.recipient_id, t.country, "; ".join(t.reasons))
            for t in rows.itertuples()])
        if not link_policy:
            continue

        topics = dict(STANDARD_TOPICS)
        for reason in {r for reasons in rows.reasons for r in reasons}:
            if reason in REASON_TO_TOPIC:
                name = REASON_TO_TOPIC[reason]
                topics[name] = REASON_TOPICS[name]

        evidence = []
        for name, (query, expected) in topics.items():
            passages = find_passages(collection, query)
            for source, page, excerpt, method in passages:
                evidence.append((case_id, name, source, int(page), excerpt, method))
            hit = bool(expected & {int(p[1]) for p in passages})
            topic_checks.setdefault(name, [0, 0])
            topic_checks[name][0] += hit
            topic_checks[name][1] += 1
        db.replace_rows(con, "case_policy_evidence", case_id, evidence)
        db.log(con, case_id, "evidence_linked", detail=f"{len(evidence)} passages, topics: {', '.join(topics)}")

    con.commit()
    con.close()
    return list(ranked.index), new, topic_checks


def main():
    touched, new, topic_checks = build_cases()
    con = db.connect()
    print(f"Cases in database: {con.execute('SELECT COUNT(*) FROM review_cases').fetchone()[0]} ({new} new)")
    print("\nPOLICY LINK CHECK (expected page found / cases)")
    all_topics = {**STANDARD_TOPICS, **REASON_TOPICS}
    total_ok = total = 0
    for name, (ok, n) in sorted(topic_checks.items(), key=lambda kv: -kv[1][1]):
        pages = con.execute("SELECT GROUP_CONCAT(DISTINCT page) FROM case_policy_evidence WHERE topic = ?",
                            (name,)).fetchone()[0]
        expected = ",".join(str(p) for p in sorted(all_topics[name][1]))
        print(f"  {'PASS' if ok == n else 'FAIL'}  {name:<52} {ok}/{n}  pages {pages} (expected {expected})")
        total_ok += ok
        total += n
    print(f"\nOverall: {total_ok}/{total} ({'PASS' if total_ok == total else 'FAIL'})")
    print(f"Saved to {db.DB_PATH}")


if __name__ == "__main__":
    main()
