"""Turn detector flags into review cases in SQLite, and link each case to the regulation it relates to.

Policy linking uses fixed search queries per topic (no LLM), so the same alert always cites the same pages.
"""
import chromadb

import config
import db
from ask import search, keyword_search
from explain import run_detection

# Every case gets these two topics. The expected page lets us check the linking automatically.
STANDARD_TOPICS = {
    "SAR filing thresholds": (
        "criminal violations involving insider abuse in any amount, aggregating $5,000 or more when a "
        "suspect can be identified, $25,000 or more regardless of a potential suspect", 1),
    "SAR filing deadline": (
        "SAR filed no later than 30 calendar days from the date of the initial detection of facts", 12),
}

# Extra topics depending on why the customer was flagged. No expected page: review these by eye.
REASON_TOPICS = {
    "REPEATED_NEAR_CTR_THRESHOLD": ("Currency transactions below the reporting threshold",
                                    "currency transactions below the $10,000 reporting threshold structuring"),
    "NEAR_CTR_THRESHOLD": ("Currency transactions below the reporting threshold",
                           "currency transactions below the $10,000 reporting threshold structuring"),
    "HIGH_VELOCITY": ("Monitoring of funds transfers",
                      "funds transfer records monitoring unusual activity frequent transfers"),
    "NEW_RECIPIENT": ("Monitoring of funds transfers",
                      "funds transfer records monitoring unusual activity frequent transfers"),
    "NEW_RECIPIENT_LARGE": ("Monitoring of funds transfers",
                            "funds transfer records monitoring unusual activity frequent transfers"),
    "FOREIGN_DESTINATION": ("Transfers to foreign jurisdictions",
                            "funds transfers to or from foreign countries higher-risk geographic locations"),
    "LARGE_VS_HISTORY": ("Activity inconsistent with expected customer activity",
                         "activity inconsistent with the customer's expected activity or account purpose"),
    "DORMANT_REACTIVATION": ("Activity inconsistent with expected customer activity",
                             "activity inconsistent with the customer's expected activity or account purpose"),
    "ML_ANOMALY": ("Identification of unusual activity",
                   "monitoring systems identification or alert of unusual activity"),
}

_cache = {}


def find_passages(collection, query):
    """Best meaning-based match plus best keyword match (deduplicated). Cached per query."""
    if query not in _cache:
        hits = [(h, "dense") for h in search(collection, query, 1)]
        hits += [(h, "keyword") for h in keyword_search(collection, query, 1)]
        seen, out = set(), []
        for (chunk_id, text, meta, _), method in hits:
            if chunk_id not in seen:
                seen.add(chunk_id)
                out.append((meta["source"], meta["page"], text[:600], method))
        _cache[query] = out
    return _cache[query]


def main():
    client = chromadb.PersistentClient(path=str(config.CHROMA_DIR))
    collection = client.get_collection(config.COLLECTION_NAME)

    df = run_detection()
    flagged = df[df.flagged]
    ranked = flagged.groupby("customer_id")["risk_score"].sum().sort_values(ascending=False)

    con = db.connect()
    new = 0
    check_pass = check_total = 0
    for cid, score in ranked.items():
        case_id = f"CASE-{cid}"
        rows = flagged[flagged.customer_id == cid]
        new += db.upsert_case(con, case_id, cid, int(score), len(rows),
                              f"{rows.timestamp.min():%Y-%m-%d %H:%M}", f"{rows.timestamp.max():%Y-%m-%d %H:%M}")

        db.replace_rows(con, "case_transactions", case_id, [
            (case_id, t.txn_id, f"{t.timestamp:%Y-%m-%d %H:%M}", t.type, float(t.amount),
             t.recipient_id, t.country, "; ".join(t.reasons))
            for t in rows.itertuples()])

        topics = {name: q for name, (q, _) in STANDARD_TOPICS.items()}
        for reason in sorted({r for reasons in rows.reasons for r in reasons}):
            if reason in REASON_TOPICS:
                name, q = REASON_TOPICS[reason]
                topics[name] = q

        evidence = []
        for name, query in topics.items():
            for source, page, excerpt, method in find_passages(collection, query):
                evidence.append((case_id, name, source, int(page), excerpt, method))
        db.replace_rows(con, "case_policy_evidence", case_id, evidence)
        db.log(con, case_id, "evidence_linked", detail=f"{len(evidence)} passages, topics: {', '.join(topics)}")

        for name, (_, expected_page) in STANDARD_TOPICS.items():
            pages = {e[3] for e in evidence if e[1] == name}
            check_total += 1
            check_pass += expected_page in pages

    con.commit()

    print(f"Cases in database: {con.execute('SELECT COUNT(*) FROM review_cases').fetchone()[0]} ({new} new)")
    print("\nPolicy pages linked per topic:")
    for row in con.execute("""SELECT topic, GROUP_CONCAT(DISTINCT page) AS pages, COUNT(DISTINCT case_id) AS cases
                              FROM case_policy_evidence GROUP BY topic ORDER BY cases DESC"""):
        print(f"  {row['topic']:<55} pages {row['pages']:<10} ({row['cases']} cases)")
    print(f"\nPOLICY LINK CHECK: expected page found {check_pass}/{check_total} "
          f"({'PASS' if check_pass == check_total else 'FAIL'})")
    print(f"Saved to {db.DB_PATH}")


if __name__ == "__main__":
    main()
