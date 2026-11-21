"""Load one validated daily batch into the SQLite warehouse. Re-running a day replaces it (idempotent)."""
import pandas as pd

from finllm.ingestion.landing import available_days, day_file
from finllm.ingestion.validate import validate_batch
from finllm.storage import db


class BatchRejected(Exception):
    pass


def _ids_loaded_on_other_days(con, day):
    rows = con.execute("SELECT txn_id FROM transactions WHERE substr(timestamp, 1, 10) != ?", (day,)).fetchall()
    return frozenset(r[0] for r in rows)


def ingest_day(day):
    raw = pd.read_csv(day_file(day), dtype={"customer_id": str, "recipient_id": str, "txn_id": str})
    con = db.connect()
    good, quarantined, summary = validate_batch(raw, day, _ids_loaded_on_other_days(con, day))
    if not summary["passed"]:
        summary["loaded"] = 0                            # a rejected batch loads nothing

    try:                                                # one transaction: the day loads fully or not at all
        con.execute("DELETE FROM transactions WHERE substr(timestamp, 1, 10) = ?", (day,))   # idempotent re-runs
        con.execute("DELETE FROM quarantine WHERE batch_day = ?", (day,))
        db.insert_df(con, "quarantine", quarantined.astype(str), strict=False)
        if summary["passed"]:
            db.insert_df(con, "transactions", good.assign(timestamp=good["timestamp"].dt.strftime("%Y-%m-%d %H:%M:%S")))
        db.insert_df(con, "ingestion_log", pd.DataFrame([{**summary, "run_at": db.now()}]))
        con.commit()
    except Exception:
        con.rollback()
        raise
    finally:
        con.close()
    if not summary["passed"]:
        raise BatchRejected(f"{day}: {summary['quarantined']} of {summary['received']} rows failed checks "
                            f"({summary['bad_share']:.0%} > allowed); batch not loaded")
    return summary


def ingest_all():
    totals = {"days": 0, "loaded": 0, "quarantined": 0, "rejected": 0}
    for day in available_days():
        try:
            s = ingest_day(day)
            totals["loaded"] += s["loaded"]
            totals["quarantined"] += s["quarantined"]
            if s["quarantined"]:
                print(f"  {day}: loaded {s['loaded']}, quarantined {s['quarantined']}")
        except BatchRejected as err:
            totals["rejected"] += 1
            print(f"  REJECTED {err}")
        totals["days"] += 1
    print(f"Ingested {totals['days']} days: {totals['loaded']} rows loaded, "
          f"{totals['quarantined']} quarantined, {totals['rejected']} batches rejected")
    return totals


if __name__ == "__main__":
    ingest_all()
