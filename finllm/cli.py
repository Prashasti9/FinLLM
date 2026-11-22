"""One entry point for FinLLM.

    finllm check                    verify Ollama, models, libraries and data
    finllm ingest                   index the regulation PDFs
    finllm ask                      interactive regulation Q&A
    finllm eval-rag [--quick]       regulation Q&A evaluation
    finllm simulate [seed]          generate synthetic transactions
    finllm detect                   rules + anomaly model -> flags
    finllm eval-detect              grade flags against the answer key
    finllm robustness               detector on 5 unseen datasets
    finllm build-cases              cases + policy links
    finllm explain [ID|--all]       AI-drafted case narratives
    finllm review [...]             analyst review from the terminal
    finllm export [--hold]          split the simulation into daily bank files (--hold: do not deliver yet)
    finllm ingest-days              validate and load every delivered day (data quality gate only)
    finllm pipeline [--no-ai]       run the full daily pipeline over every delivered day
    finllm stream [--every S]       live mode: deliver one day every S seconds (add --process without Dagster)
    finllm dagster                  open the Dagster UI for the pipeline
    finllm train [--unseen]         train the supervised model, log to MLflow, promote if better
    finllm mlflow                   open the MLflow UI (experiments and model registry)
    finllm api                      start the web API on http://127.0.0.1:8000 (docs at /docs)
    finllm simulate-reviews         a simulated analyst decides open cases (5% errors), labels rebuilt
    finllm retrain                  retrain with analyst labels; promote only if better on the holdout
    finllm investigate CASE-ID      AI agent investigates a case with read-only tools and writes a memo
    finllm eval-agent [--quick]     evaluate the agent: faithfulness, tool use, agreement, LLM judge
    finllm run-all                  simulate, detect, build cases, explain every case (batch, no pipeline)
    finllm dashboard                open the Streamlit dashboard
"""
import os
import runpy
import subprocess
import sys

from finllm import config

COMMANDS = {
    "check": "finllm.check_setup",
    "ingest": "finllm.rag.ingest",
    "ask": "finllm.rag.qa",
    "eval-rag": "finllm.evals.rag_eval",
    "simulate": "finllm.detection.simulate",
    "detect": "finllm.detection.detect",
    "eval-detect": "finllm.detection.evaluate",
    "robustness": "finllm.detection.robustness",
    "build-cases": "finllm.cases.build",
    "explain": "finllm.cases.explain",
    "review": "finllm.cases.review",
    "export": "finllm.ingestion.landing",
    "train": "finllm.detection.supervised",
    "simulate-reviews": "finllm.feedback.labels",
    "investigate": "finllm.agent.investigate",
    "eval-agent": "finllm.evals.agent_eval",
    "ingest-days": "finllm.ingestion.load",
    "pipeline": "finllm.pipeline.steps",
    "stream": "finllm.pipeline.stream",
}


def run_module(module, args):
    """Run a module exactly as if it were called with `python -m module args`."""
    sys.argv = [module] + list(args)
    runpy.run_module(module, run_name="__main__")


def main(argv=None):
    try:
        _main(argv)
    except KeyboardInterrupt:          # Ctrl+C on dashboard, dagster or mlflow: exit quietly
        print("\nStopped.")
        sys.exit(130)


def _main(argv=None):
    argv = sys.argv[1:] if argv is None else argv
    if not argv or argv[0] in {"-h", "--help", "help"}:
        print(__doc__)
        return
    command, args = argv[0], argv[1:]
    if command in COMMANDS:
        run_module(COMMANDS[command], args)
    elif command == "run-all":
        for module, extra in [("finllm.detection.simulate", []), ("finllm.detection.detect", []),
                              ("finllm.cases.build", []), ("finllm.cases.explain", ["--all"])]:
            print(f"\n=== {module} ===")
            run_module(module, extra)
    elif command == "dagster":
        home = config.BASE_DIR / ".dagster"          # keeps run history between sessions
        home.mkdir(exist_ok=True)
        # one run at a time: each day's features depend on the days before it being loaded
        (home / "dagster.yaml").write_text("concurrency:\n  runs:\n    max_concurrent_runs: 1\n"
                                           "telemetry:\n  enabled: false\n")
        env = {**os.environ, "DAGSTER_HOME": str(home)}
        subprocess.run([sys.executable, "-m", "dagster", "dev", "-m", "finllm.pipeline.definitions"] + list(args),
                       cwd=config.BASE_DIR, env=env)
    elif command == "retrain":
        run_module("finllm.detection.supervised", ["--retrain"] + list(args))
    elif command == "api":
        host = os.environ.get("FINLLM_API_HOST", "127.0.0.1")     # Docker sets 0.0.0.0 inside the container
        subprocess.run([sys.executable, "-m", "uvicorn", "finllm.api.main:app", "--host", host, "--port", "8000"]
                       + list(args), cwd=config.BASE_DIR)
    elif command == "mlflow":
        from finllm.detection.supervised import MLFLOW_URI
        subprocess.run([sys.executable, "-m", "mlflow", "ui", "--backend-store-uri", MLFLOW_URI, "--port", "5000"]
                       + list(args), cwd=config.BASE_DIR)
    elif command == "dashboard":
        subprocess.run([sys.executable, "-m", "streamlit", "run", str(config.BASE_DIR / "app" / "dashboard.py")],
                       cwd=config.BASE_DIR)
    else:
        print(f"Unknown command: {command}\n{__doc__}")
        sys.exit(2)


if __name__ == "__main__":
    main()
