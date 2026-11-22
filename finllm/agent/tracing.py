"""Tracing: every LLM call and tool call is recorded as a span of a trace.

Spans go to two places:
- the llm_traces table in SQLite (read by the dashboard and the evaluations);
- MLflow Tracing (experiment "finllm-traces"), shown as a tree in the MLflow UI under Traces.
Tracing never breaks the application: if recording fails, the work still runs.
Set FINLLM_TRACE=0 to switch it off (the tests do).
"""
import contextvars
import json
import os
import time
import uuid
from contextlib import contextmanager

from finllm.storage import db

ENABLED = os.environ.get("FINLLM_TRACE", "1") != "0"
EXPERIMENT = "finllm-traces"
MAX_TEXT = 4000
_current = contextvars.ContextVar("finllm_span", default=None)
_mlflow_ready = {}


def _short(value):
    text = value if isinstance(value, str) else json.dumps(value, default=str)
    return text if len(text) <= MAX_TEXT else text[:MAX_TEXT] + f"... [{len(text) - MAX_TEXT} more characters]"


def _mlflow():
    if "mod" not in _mlflow_ready:
        try:
            import mlflow
            from finllm.detection.supervised import MLFLOW_URI, ARTIFACTS
            mlflow.set_tracking_uri(MLFLOW_URI)
            if mlflow.get_experiment_by_name(EXPERIMENT) is None:
                mlflow.create_experiment(EXPERIMENT, artifact_location=ARTIFACTS)
            mlflow.set_experiment(EXPERIMENT)
            _mlflow_ready["mod"] = mlflow
        except Exception:
            _mlflow_ready["mod"] = None
    return _mlflow_ready["mod"]


class Span:
    def __init__(self, name, kind, inputs, model, parent):
        self.span_id = uuid.uuid4().hex[:16]
        self.trace_id = parent.trace_id if parent else uuid.uuid4().hex[:16]
        self.parent_id = parent.span_id if parent else None
        self.name, self.kind, self.model = name, kind, model
        self.inputs, self.outputs = inputs, None
        self.status = "ok"
        self.prompt_tokens = self.output_tokens = None
        self.mlflow_trace_id = parent.mlflow_trace_id if parent else None

    def set_outputs(self, outputs):
        self.outputs = outputs

    def set_tokens(self, prompt, output):
        self.prompt_tokens, self.output_tokens = prompt, output


@contextmanager
def span(name, kind="CHAIN", inputs=None, model=None):
    """with span("customer_history", "TOOL", {"customer_id": "C015"}) as s: ... s.set_outputs(result)"""
    parent = _current.get()
    s = Span(name, kind, inputs, model, parent)
    token = _current.set(s)
    started, t0 = db.now(), time.time()
    ml = _mlflow() if ENABLED else None
    ml_span_ctx = None
    if ml is not None:
        try:
            from mlflow.entities import SpanType
            ml_span_ctx = ml.start_span(name=name, span_type=getattr(SpanType, kind, SpanType.UNKNOWN))
            ml_span = ml_span_ctx.__enter__()
            ml_span.set_inputs(inputs or {})
            if model:
                ml_span.set_attribute("model", model)
            if parent is None:
                s.mlflow_trace_id = ml_span.trace_id
        except Exception:
            ml_span_ctx = None
    try:
        yield s
    except Exception as err:
        s.status = "error"
        s.outputs = {"error": f"{type(err).__name__}: {err}"}
        raise
    finally:
        _current.reset(token)
        ms = round((time.time() - t0) * 1000, 1)
        if ml_span_ctx is not None:
            try:
                ml_span.set_outputs(s.outputs)
                if s.prompt_tokens is not None:      # MLflow's own keys, so the Tokens column fills in
                    ml_span.set_attribute("mlflow.chat.tokenUsage", {
                        "input_tokens": s.prompt_tokens or 0, "output_tokens": s.output_tokens or 0,
                        "total_tokens": (s.prompt_tokens or 0) + (s.output_tokens or 0)})
                if model:
                    ml_span.set_attribute("mlflow.llm.model", model)
                ml_span_ctx.__exit__(None, None, None)
            except Exception:
                pass
        if ENABLED:
            try:
                con = db.connect()
                con.execute("INSERT INTO llm_traces VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
                            (s.span_id, s.trace_id, s.parent_id, name, kind, model, _short(inputs or {}),
                             _short(s.outputs if s.outputs is not None else ""), s.status, started, ms,
                             s.prompt_tokens, s.output_tokens))
                con.commit()
                con.close()
            except Exception:
                pass


def current_trace_id():
    s = _current.get()
    return s.trace_id if s else None
