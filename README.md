# FinLLM

[![tests](https://github.com/Prashasti9/FinLLM/actions/workflows/ci.yml/badge.svg?branch=main)](https://github.com/Prashasti9/FinLLM/actions/workflows/ci.yml)

An AI assistant for bank compliance analysts who review suspicious-activity alerts. It loads a bank's daily transactions, flags unusual activity with rules and machine learning, opens a case for each flagged customer, investigates the case with a local LLM agent, cites the relevant pages of the FFIEC anti-money-laundering guidance, and leaves the decision to a person. Analyst decisions feed back into the model.

Everything runs on one laptop. No customer data is sent to an outside AI service.

**Design principle: rules and ML detect, the LLM explains, a human decides.**

## Why

AML analysts spend most of their time gathering evidence: what did the customer do, is it normal for them, what does the regulation say, how were similar cases decided. Then they write it up. This project asks how much of that evidence gathering can be automated while keeping every statement traceable to a transaction or a regulation page, and keeping the decision with a person.

## What it does

1. **Daily ingestion with a data contract.** Each day's transaction file is validated (types, IDs, amounts, dates, duplicates). Bad rows are quarantined with a reason; a file with more than 5% bad rows is rejected entirely. Loads are idempotent: re-running a day gives the same result.
2. **Detection in three layers.**
   - Rules with named reason codes (structuring near the $10,000 reporting threshold, velocity bursts, dormant accounts, large transfers abroad to new recipients).
   - An Isolation Forest anomaly model, trained only on the first 30 days, for patterns nobody wrote a rule for.
   - An XGBoost classifier trained on labeled cases, versioned in MLflow, with a champion that the pipeline loads.
3. **Cases.** One case per flagged customer, with its transactions and the FFIEC pages that apply, found by hybrid search with automatic page checks.
4. **AI narratives and an investigation agent.** A local Qwen3 model drafts a summary for each case. On demand, an agent investigates a case by calling read-only tools (customer history, peer comparison, regulation search, similar cases, read-only SQL) and writes a memo where every fact cites the tool result it came from. Code checks every memo for invented IDs and amounts.
5. **Human in the loop.** Analysts escalate, close or ask for more information in the dashboard or the API. Every decision needs a note and goes to an audit log. Decisions become training labels; a retrained model is promoted only if it beats the champion.
6. **Monitoring.** Precision and recall as days arrive, data quality per day, feature drift against the training data, and a trace of every LLM and tool call.

## Architecture

```mermaid
flowchart TB
    A[Daily bank file] --> B[Data contract: pandera]
    B -->|bad rows| Q[(Quarantine)]
    B --> T[(Transactions: SQLite)]
    T --> F[Features from each customer's history]
    F --> R[Rules] & I[Isolation Forest] & X[XGBoost champion]
    R & I & X --> FL[(Flags)]
    FL --> C[(Review cases)]
    P[FFIEC PDF] --> V[(ChromaDB + BM25)] --> C
    C --> N[Narrative: local LLM]
    C --> AG[Investigation agent: read-only tools]
    N & AG --> D[Dashboard and API]
    D --> DEC[Analyst decision]
    DEC --> L[(Training labels)]
    L --> RT[Retrain; promote only if better]
    RT -.->|new champion| X
```

**Orchestration.** Dagster runs the pipeline once per day of data (daily partitions). A sensor starts a run when a new file lands; a second sensor starts retraining when enough new analyst labels arrive or drift persists. **MLflow** tracks every training run, holds the model registry (the pipeline always loads the `@champion` version) and stores the traces of every agent investigation.

## Tech stack

| Layer | Tool | Why |
|---|---|---|
| Storage | SQLite, with primary keys, constraints, indexes and versioned migrations | one-file warehouse; the database enforces the rules, not only the code |
| Data quality | pandera | a data contract checked before anything is loaded |
| Orchestration | Dagster | daily partitions, lineage, sensors, run history |
| ML | scikit-learn (Isolation Forest), XGBoost | unsupervised for new patterns, supervised for known ones |
| Model management | MLflow | experiment tracking, model registry with a champion alias, LLM tracing |
| LLMs | Ollama with Qwen3 4B (thinking and instruct) and nomic-embed-text | runs locally; customer data never leaves the machine |
| Retrieval | ChromaDB, BM25, pypdf | hybrid search: meaning plus exact regulatory wording |
| API | FastAPI | cases, decisions, real-time scoring, investigations, regulation Q&A; docs at `/docs` |
| UI | Streamlit, Plotly | alert queue, case file, regulation Q&A, quality and drift |
| Packaging and CI | pyproject, pytest (54 tests), GitHub Actions, Docker Compose | one install command; tests run on every push |

## Results

All results come from one 17-page regulatory document and synthetic bank data: 50 customers over 90 days with five planted suspicious patterns and an answer key. They show the approach works on this setup, not how it would perform at a real bank.

**Data quality** (90 daily files, 3 with injected problems)

- 1 file rejected (11 of 57 rows bad, 19%); 4 bad rows quarantined from two otherwise good days; the other 5,284 rows loaded. Re-running any day changes nothing.

**Detection** (all 90 days, transaction level, graded against the answer key)

| Layers | Precision | Recall | Suspicious customers caught |
|---|---|---|---|
| Rules + anomaly model (trained on first 30 days only) | 92% | 75% | 11/12 |
| + XGBoost champion | 89% | 100% | 12/12 |
| + XGBoost retrained with analyst feedback | 91% | 100% | 12/12 |

- Ranked by risk score, the top 12 of 16 cases are exactly the 12 suspicious customers.
- **Honest caveat on the 100%.** XGBoost is trained on other banks from the same simulator, so it partly learns how the simulator plants patterns. A harder test leaves one pattern out of training: XGBoost then catches only 3/24 velocity-burst and 0/16 spending-spree transactions it was never shown, while the rules catch all 24 velocity bursts. That is why the three layers stay together.
- An earlier version fitted the anomaly model on all 90 days and reported 88% recall. Training it on the first 30 days only, as production would, gave the honest 75%.

**Human in the loop**

- First attempt: whole cases were labeled from the analyst's decision. One genuine case contained an innocent $310 transfer to a new recipient, which was labeled suspicious; the retrained model learned to flag small transfers to new recipients and precision dropped from 89% to 86%. The model was rolled back by moving the MLflow alias.
- Fix: per-transaction verdicts, and a promotion rule that also checks the reviewed history the holdout cannot see. With 3 deliberate reviewer mistakes in the labels, the retrained model raised precision from 89% to 91% and was promoted. The new rule would have rejected the first, harmful model.

**Drift** (population stability index of each model feature, last 7 days against training data)

- Normal data: the largest daily value was 0.19, below the 0.25 alarm level. With amounts doubled from one date, drift crossed 0.25 within 2 days.

**Regulation Q&A** (24 questions: 20 answerable, 4 out of scope; answers read by hand)

| Model | Correct answers | Confident wrong answers | Correct refusals |
|---|---|---|---|
| qwen3:4b (thinking) | 19/20 | 0 | 4/4 |
| qwen3:4b-instruct | 17/20 | 2 | 4/4 |

- The correct page was retrieved for 20/20 answerable questions. Regulation answers use the thinking model; narratives and the agent use the faster instruct model.
- Every case cites the FFIEC page where the manual covers its alert reason: 85/85 topic links point at the expected pages.

**Investigation agent** (5 cases: the 3 highest-risk and the 2 lowest-risk, about 30 seconds each)

| Measure | Result |
|---|---|
| Memos with no invented IDs or amounts | 5/5 |
| Suggestion on the 3 genuine cases | 3 escalate, all correct |
| Suggestion on the 2 innocent cases | 2 needs more information (none wrongly escalated) |
| LLM judge, grounded / complete / neutral / useful (1 to 5) | 2.6 / 2.6 / 4.8 / 3.0 |

- The judge's most common finding is real: the agent sometimes attaches a correct number to the wrong measure, which number-matching checks cannot catch.
- The judge is the same small model, and its notes include some wrong complaints, so its averages are only indicative. Human scoring against it (`finllm eval-agent --agreement`) is the next step.

## What I learned

*Draft: to be rewritten in my own words.*

- **Evaluations catch what spot checks miss.** Query rewriting looked like an improvement but lowered the retrieval score until new search methods were only allowed to add evidence, never replace it.
- **Honest splits change the story.** Fitting the anomaly model on all 90 days gave 88% recall; training on the first 30 days only gave 75%. The higher number had quietly used the future.
- **Human feedback is only as good as its labels.** Case-level labels made the model worse. Per-transaction labels and a promotion check on the history the holdout cannot see made it better.
- **Tracing finds silent failures.** The LLM judge returned no scores. The traces showed every call stopping at exactly 4,096 output tokens with empty content: the thinking model reasoned until it ran out of room.
- **Let code do what code is good at.** Python computes every fact; the LLM only writes. Giving the agent precomputed spans and totals stopped it from working out numbers on its own.
- **Check which model and settings you are actually running.** The default `qwen3:4b` tag was thinking-only, and Ollama's default 4,096-token context silently cut prompts. Both looked like prompt problems.
- **The database should enforce the rules too.** Tables created by pandas had no keys; the code prevented duplicates, but nothing else did.

## Quick start

Requirements: Python 3.11+, [Ollama](https://ollama.com), about 6 GB of disk, 8 GB+ RAM.

```
ollama pull qwen3:4b-instruct
ollama pull qwen3:4b
ollama pull nomic-embed-text

python -m venv .venv
source .venv/bin/activate
pip install -e ".[dev]"
finllm check

finllm ingest          # index the FFIEC PDF (once)
finllm simulate        # synthetic bank with an answer key
finllm export          # split into 90 daily files, 3 with data problems
finllm train           # XGBoost, logged and registered in MLflow
finllm pipeline        # process all 90 days
finllm dashboard       # http://localhost:8501
```

Or start the API, dashboard, Dagster and MLflow together with `docker compose up` (Ollama stays on the host). In Docker, MLflow is at http://localhost:5001, because macOS AirPlay Receiver already uses port 5000.

## Commands

| Command | What it does |
|---|---|
| `finllm pipeline [--no-ai]` | run every delivered day: ingest, score, cases, narratives, metrics |
| `finllm dagster` | Dagster UI with the daily pipeline, sensors and run history (http://localhost:3000) |
| `finllm export --hold` then `finllm stream --every 20` | live mode: one day arrives every 20 seconds and the sensor processes it |
| `finllm train [--unseen]` | train XGBoost; `--unseen` runs the leave-one-pattern-out test |
| `finllm simulate-reviews --before DATE` | a simulated analyst (5% deliberate errors) reviews earlier cases |
| `finllm retrain` | retrain with analyst labels; promote only if better |
| `finllm mlflow` | MLflow UI: runs, model registry, agent traces (http://localhost:5000) |
| `finllm investigate CASE-C015` | the agent investigates one case and writes a memo |
| `finllm eval-agent [--quick]` | evaluate the agent: faithfulness, suggestions, LLM judge |
| `finllm eval-rag [--quick]` | evaluate regulation Q&A |
| `finllm api` | the API with interactive docs at http://localhost:8000/docs |
| `finllm ask` | ask the regulation questions in the terminal |
| `pytest -q` | the 54 tests |

## Project structure

```
finllm/
  ingestion/    landing files, data contract, idempotent loads
  detection/    simulator, features and rules, Isolation Forest, XGBoost + MLflow
  cases/        case building with regulation links, narratives, terminal review
  agent/        read-only tools, investigation loop with memo checks, tracing
  feedback/     analyst decisions to training labels, simulated reviewer
  monitoring/   feature drift
  pipeline/     daily steps, Dagster assets and sensors, live stream
  rag/          PDF indexing and cited regulation Q&A
  evals/        regulation Q&A and agent evaluations
  api/          FastAPI service
  storage/      SQLite schema, constraints, migrations
app/dashboard.py   Streamlit dashboard
tests/             54 tests, run on every push by GitHub Actions
```

## Limitations

- One regulatory document and synthetic data only. The supervised results in particular are an upper bound.
- The agent is a 4-billion-parameter local model: it hedges on innocent cases and sometimes attaches numbers to the wrong measure. Its memos need human review, which is the point of the design.
- Labels exist only for flagged transactions, so the model never learns about suspicious activity no layer flagged.
- SQLite suits one machine; a shared deployment would move to Postgres.
- Local inference is slow: about 30 seconds per investigation and a minute per careful regulation answer.

## Next steps

- Evaluate on a public labeled dataset (PaySim or IBM AML) and add more regulatory documents.
- Score the agent's memos by hand to measure how far the LLM judge can be trusted.
- Add investigation memos to the dashboard queue and a demo video.

## Authors

- **Prashasti Srivastava**: data pipeline, detection models, case workflow, investigation agent, MLOps, API and dashboard.
- **Kartik Patel** ([kartikpate](https://github.com/kartikpate)): initial idea research and the first local RAG prototype (Ollama, Qwen3, ChromaDB) this project grew from.
