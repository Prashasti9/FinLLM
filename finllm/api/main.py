"""FinLLM web API.

    finllm api                      start on http://127.0.0.1:8000 (interactive docs at /docs)
    FINLLM_API_KEY=secret finllm api   require the header X-API-Key: secret on every request

Every fact still comes from the database and the models; the API only exposes them. Decisions made
here go into the audit log and become training labels, exactly like the dashboard.
"""
import os
import threading
import uuid

import pandas as pd
from fastapi import Depends, FastAPI, Header, HTTPException

from finllm import config
from finllm.api import schemas as S
from finllm.storage import db

app = FastAPI(title="FinLLM API", version="0.2.0",
              description="Local AML alert review: cases, decisions, transaction scoring, AI investigation "
                          "and regulation Q&A. Runs entirely on this machine.")
JOBS: dict[str, dict] = {}
_jobs_lock = threading.Lock()


def require_key(x_api_key: str | None = Header(default=None)):
    expected = os.environ.get("FINLLM_API_KEY")
    if expected and x_api_key != expected:
        raise HTTPException(401, "missing or wrong X-API-Key header")


def _rows(query, params=()):
    con = db.connect()
    rows = [dict(r) for r in con.execute(query, params)]
    con.close()
    return rows


def _case_or_404(case_id):
    rows = _rows("SELECT * FROM review_cases WHERE case_id = ?", (case_id,))
    if not rows:
        raise HTTPException(404, f"no case {case_id}")
    return rows[0]


@app.get("/health", response_model=S.Health)
def health():
    try:
        tx = _rows("SELECT COUNT(*) AS n FROM transactions")[0]["n"]
        open_cases = _rows("SELECT COUNT(*) AS n FROM review_cases WHERE status IN ('open', 'needs_info')")[0]["n"]
        database = True
    except Exception:
        tx, open_cases, database = 0, 0, False
    try:
        import ollama
        ollama.list()
        ollama_ok = True
    except Exception:
        ollama_ok = False
    from finllm.detection import detect
    from finllm.detection.supervised import load_champion
    try:
        champion = load_champion()
    except Exception:
        champion = None
    bundle = detect.load_anomaly_model()
    return S.Health(status="ok" if database and ollama_ok else "degraded", database=database,
                    transactions_loaded=tx, open_cases=open_cases, ollama=ollama_ok,
                    champion_model=champion[2] if champion else None,
                    anomaly_model=bundle["version"] if bundle else None)


@app.get("/cases", response_model=list[S.CaseSummary], dependencies=[Depends(require_key)])
def list_cases(status: str | None = None, limit: int = 100):
    query = "SELECT * FROM review_cases"
    params = []
    if status:
        query += " WHERE status = ?"
        params.append(status)
    query += " ORDER BY risk_score DESC LIMIT ?"
    params.append(max(1, min(limit, 500)))
    return _rows(query, params)


@app.get("/cases/{case_id}", response_model=S.CaseDetail, dependencies=[Depends(require_key)])
def get_case(case_id: str):
    case = _case_or_404(case_id)
    txns = _rows("""SELECT c.txn_id, c.timestamp, c.type, c.amount, c.recipient_id, c.country, c.reasons,
                           s.model_prob AS model_score
                    FROM case_transactions c LEFT JOIN transaction_scores s USING (txn_id)
                    WHERE c.case_id = ? ORDER BY c.timestamp""", (case_id,))
    evidence = _rows("SELECT topic, source, page, excerpt FROM case_policy_evidence WHERE case_id = ?", (case_id,))
    report = _rows("SELECT narrative, checks FROM case_reports WHERE case_id = ? ORDER BY created_at DESC LIMIT 1",
                   (case_id,))
    agent = _rows("SELECT memo, suggestion FROM agent_runs WHERE case_id = ? ORDER BY started_at DESC LIMIT 1",
                  (case_id,))
    audit = _rows("SELECT action, actor, detail, timestamp FROM case_audit_log WHERE case_id = ? ORDER BY rowid",
                  (case_id,))
    return {**case, "transactions": txns, "regulation": evidence,
            "narrative": report[0]["narrative"] if report else None,
            "narrative_checks": report[0]["checks"] if report else None,
            "agent_memo": agent[0]["memo"] if agent else None,
            "agent_suggestion": agent[0]["suggestion"] if agent else None,
            "audit_trail": audit}


@app.post("/cases/{case_id}/decision", response_model=S.DecisionOut, dependencies=[Depends(require_key)])
def decide(case_id: str, body: S.DecisionIn):
    _case_or_404(case_id)
    from finllm.feedback.labels import build_labels
    con = db.connect()
    db.decide(con, case_id, body.decision, body.analyst.strip(), body.note.strip())
    con.commit()
    con.close()
    labels = build_labels()
    return S.DecisionOut(case_id=case_id, status=db.DECISIONS[body.decision], training_labels=labels["labels"])


def _run_job(job_id, case_id):
    from finllm.agent.investigate import investigate
    with _jobs_lock:
        JOBS[job_id]["status"] = "running"
    try:
        r = investigate(case_id)
        update = {"status": "done", "run_id": r["run_id"], "suggestion": r["suggestion"],
                  "checks": r["checks"], "memo": r["memo"]}
    except Exception as err:
        update = {"status": "failed", "error": f"{type(err).__name__}: {err}"}
    with _jobs_lock:
        JOBS[job_id].update(update)


@app.post("/cases/{case_id}/investigate", response_model=S.JobOut, status_code=202,
          dependencies=[Depends(require_key)])
def start_investigation(case_id: str):
    """Start the AI investigation in the background (about 30 seconds); poll /jobs/{job_id}."""
    _case_or_404(case_id)
    job_id = uuid.uuid4().hex[:12]
    with _jobs_lock:
        JOBS[job_id] = {"job_id": job_id, "case_id": case_id, "status": "queued"}
    threading.Thread(target=_run_job, args=(job_id, case_id), daemon=True).start()
    return JOBS[job_id]


@app.get("/jobs/{job_id}", response_model=S.JobOut, dependencies=[Depends(require_key)])
def get_job(job_id: str):
    if job_id not in JOBS:
        raise HTTPException(404, f"no job {job_id}")
    return JOBS[job_id]


@app.post("/score", response_model=list[S.ScoreOut], dependencies=[Depends(require_key)])
def score(body: S.ScoreIn):
    """Score new transactions against each customer's loaded history. Nothing is saved."""
    from finllm.detection import detect
    from finllm.detection.supervised import load_champion
    new = pd.DataFrame([t.model_dump() for t in body.transactions])
    new["timestamp"] = pd.to_datetime(new["timestamp"]).dt.tz_localize(None)
    history = detect.load()
    clash = set(new["txn_id"]) & set(history["txn_id"])
    if clash:
        raise HTTPException(409, f"transaction IDs already loaded: {sorted(clash)[:5]}")
    combined = pd.concat([history, new[history.columns]], ignore_index=True)
    scored = detect.score(combined, detect.load_anomaly_model(), load_champion())
    out = scored[scored["txn_id"].isin(new["txn_id"])]
    return [S.ScoreOut(txn_id=r.txn_id, flagged=bool(r.flagged), risk_score=int(r.risk_score),
                       reasons=list(r.reasons), layers=r.source or "none",
                       model_score=round(float(r.model_prob), 4) if "model_prob" in out and pd.notna(r.model_prob) else None)
            for r in out.itertuples()]


@app.post("/ask", response_model=S.AskOut, dependencies=[Depends(require_key)])
def ask(body: S.AskIn):
    """Answer a question from the FFIEC manual only, with page citations, or refuse."""
    import chromadb
    from finllm.llm import ask_llm
    from finllm.rag.qa import SYSTEM_PROMPT, build_prompt, log, retrieve
    try:
        collection = chromadb.PersistentClient(path=str(config.CHROMA_DIR)).get_collection(config.COLLECTION_NAME)
        hits = retrieve(collection, body.question)
        answer = ask_llm(build_prompt(body.question, hits), system=SYSTEM_PROMPT, thinking=body.careful)
    except Exception as err:
        raise HTTPException(503, f"regulation Q&A unavailable ({type(err).__name__}); is Ollama running and "
                                 f"the index built (finllm ingest)?")
    log(body.question, hits, answer)
    pages = sorted({(m["source"], int(m["page"])) for _, _, m, _ in hits}, key=lambda x: x[1])
    return S.AskOut(answer=answer, sources=[S.Source(source=s, page=p) for s, p in pages],
                    model=config.QA_MODEL if body.careful else config.LLM_MODEL)


@app.get("/metrics", dependencies=[Depends(require_key)])
def metrics(days: int = 30):
    """Daily pipeline metrics (newest first) and the live model."""
    rows = _rows("SELECT * FROM daily_metrics ORDER BY day DESC LIMIT ?", (max(1, min(days, 365)),))
    from finllm.detection.supervised import load_champion
    try:
        champion = load_champion()
    except Exception:
        champion = None
    return {"champion_model": champion[2] if champion else None, "days": rows}
