"""Live mode: deliver one exported day into the landing folder every few seconds.

With Dagster running and the landing_file_sensor on, each delivery starts a pipeline run.
With --process, this script runs the pipeline for each day itself (no Dagster needed).
"""
import argparse
import time

from finllm.ingestion.landing import deliver
from finllm.pipeline import steps


def main():
    ap = argparse.ArgumentParser(description="Deliver landing files one day at a time")
    ap.add_argument("--every", type=float, default=20, help="seconds between days (default 20)")
    ap.add_argument("--days", type=int, default=None, help="stop after this many days")
    ap.add_argument("--process", action="store_true", help="run the pipeline here instead of via Dagster")
    ap.add_argument("--no-ai", action="store_true", help="with --process: skip Ollama steps")
    args = ap.parse_args()

    sent = 0
    while args.days is None or sent < args.days:
        day = deliver(1)
        if not day:
            print("No more exported days to deliver.")
            break
        sent += 1
        print(f"Delivered {day[0]}", flush=True)
        if args.process:
            steps.run_pipeline(day, use_ai=not args.no_ai)
        time.sleep(args.every)


if __name__ == "__main__":
    main()
