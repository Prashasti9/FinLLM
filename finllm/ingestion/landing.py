"""Landing zone: the simulated bank drops one transaction file per day, like a real daily export.

export() writes every day's file to data/bank_export (the bank's side). deliver() copies files into
data/landing, which is what the pipeline watches. Delivering all at once is a backfill; delivering one
at a time (finllm stream) is live mode.

The answer key (which transactions were planted as suspicious) goes to its own table and never
into the landing files, so nothing downstream can see it.
"""
import argparse

import numpy as np
import pandas as pd

from finllm import config
from finllm.storage import db

LANDING_DIR = config.BASE_DIR / "data" / "landing"
EXPORT_DIR = config.BASE_DIR / "data" / "bank_export"
SIM_FILE = config.BASE_DIR / "data" / "transactions" / "transactions.csv"


def day_file(day, folder=None):
    return (folder or LANDING_DIR) / f"transactions_{pd.Timestamp(day):%Y-%m-%d}.csv"


def _days_in(folder):
    return sorted(p.stem.replace("transactions_", "") for p in folder.glob("transactions_*.csv")
                  if p.stat().st_size > 0)


def corrupt(batch, rng, severe=False):
    """Inject realistic data problems into one day's file (to demonstrate the quality gate).

    Mild: two bad rows, which are quarantined while the rest of the day loads.
    Severe: a broken export with many bad rows, so the whole batch is rejected.
    """
    bad = batch.copy()
    n_bad = max(8, len(bad) // 5) if severe else 2
    idx = rng.choice(len(bad), size=min(n_bad, len(bad)), replace=False)
    problems = ["negative", "missing", "date", "duplicate"]
    dupes = []
    for k, i in enumerate(idx):
        row = bad.index[i]
        kind = problems[k % len(problems)]
        if kind == "negative":
            bad.loc[row, "amount"] = -abs(bad.loc[row, "amount"])
        elif kind == "missing":
            bad.loc[row, "customer_id"] = None
        elif kind == "date":
            bad.loc[row, "timestamp"] = "2031-01-01 00:00:00"
        else:
            dupes.append(row)
    return pd.concat([bad, bad.loc[dupes]])


def export(bad_days=0, seed=7, shift_from=None, shift=1.0):
    """Split the simulated history into daily landing files and reset the loaded data.

    shift_from, shift: multiply amounts from that date on (e.g. 2.0), to demonstrate drift monitoring.
    """
    sim = pd.read_csv(SIM_FILE)
    sim["day"] = pd.to_datetime(sim["timestamp"]).dt.strftime("%Y-%m-%d")
    if shift_from and shift != 1.0:
        later = sim["day"] >= shift_from
        sim.loc[later, "amount"] = (sim.loc[later, "amount"] * shift).round(2)
    db.save_table(sim[["txn_id", "pattern"]], "answer_key")

    for folder in (EXPORT_DIR, LANDING_DIR):
        folder.mkdir(parents=True, exist_ok=True)
        for old in folder.glob("transactions_*.csv"):
            old.write_text("")      # emptied (deleting is not allowed in some synced folders); skipped later
    rng = np.random.default_rng(seed)
    days = sorted(sim["day"].unique())
    corrupt_days = set(rng.choice(days[10:], size=bad_days, replace=False)) if bad_days else set()
    for day in days:
        batch = sim[sim["day"] == day].drop(columns=["pattern", "day"])
        if day in corrupt_days:
            batch = corrupt(batch, rng, severe=(day == min(corrupt_days)))
        batch.to_csv(day_file(day, EXPORT_DIR), index=False)

    db.clear_tables(["transactions", "flags", "ingestion_log", "quarantine", "daily_metrics",   # start empty;
                     "review_cases", "case_transactions", "case_policy_evidence", "case_reports",   # tables and
                     "case_audit_log", "transaction_scores", "transaction_reviews",               # keys stay
                     "analyst_labels", "model_monitoring"])
    model = config.BASE_DIR / "data" / "models" / "anomaly_model.joblib"
    if model.exists():
        model.write_bytes(b"")
    print(f"Wrote {len(days)} daily files to {EXPORT_DIR} ({len(corrupt_days)} with injected data problems: "
          f"{', '.join(sorted(corrupt_days)) or 'none'})")
    return days


def available_days():
    """Days delivered to the landing folder (what the pipeline can process)."""
    return _days_in(LANDING_DIR)


def deliver(n=None):
    """Copy the next n exported days into the landing folder (all remaining if n is None)."""
    LANDING_DIR.mkdir(parents=True, exist_ok=True)
    pending = [d for d in _days_in(EXPORT_DIR) if d not in set(available_days())]
    for day in pending[:n] if n is not None else pending:
        day_file(day).write_bytes(day_file(day, EXPORT_DIR).read_bytes())
    return pending[:n] if n is not None else pending


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description="Export simulated transactions as daily landing files")
    ap.add_argument("--bad-days", type=int, default=3, help="days that get injected data problems")
    ap.add_argument("--hold", action="store_true",
                    help="do not deliver to the landing folder yet (for finllm stream)")
    ap.add_argument("--shift-from", help="drift demo: date from which amounts are multiplied (YYYY-MM-DD)")
    ap.add_argument("--shift", type=float, default=1.0, help="drift demo: amount multiplier, e.g. 2.0")
    args = ap.parse_args()
    export(args.bad_days, shift_from=args.shift_from, shift=args.shift)
    if args.shift_from and args.shift != 1.0:
        print(f"Drift demo: amounts from {args.shift_from} multiplied by {args.shift}")
    if not args.hold:
        print(f"Delivered {len(deliver())} files to {LANDING_DIR}")
