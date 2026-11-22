"""FinLLM alert review: a Streamlit screen over data/finllm.db.

Run:  finllm dashboard
"""
import json
import time

import pandas as pd
import plotly.graph_objects as go
import streamlit as st

from finllm import config
from finllm.storage import db

st.set_page_config(page_title="FinLLM alert review", layout="wide")

# ---------- Look and feel: ledger paper, slate ink, colours that carry meaning ----------
INK, MUTED, PAPER, RULE = "#1F2A36", "#6B7785", "#F3F5F2", "#D3DAD3"
STATUS_COLOR = {"open": "#1F2A36", "escalated": "#9B2C2C", "needs_info": "#B7791F", "closed": "#2E6B57"}
STATUS_LABEL = {"open": "Open", "escalated": "Escalated", "needs_info": "Needs info", "closed": "Closed"}

st.markdown("""
<link href="https://fonts.googleapis.com/css2?family=Public+Sans:wght@400;600;700&family=Source+Serif+4:ital,wght@0,400;1,400&display=swap" rel="stylesheet">
<style>
html, body, [class*="css"], .stMarkdown, .stText, button, input, textarea { font-family: 'Public Sans', sans-serif; }
h1 { font-weight: 700; letter-spacing: -0.02em; font-size: 2.1rem !important; margin-bottom: 0 !important; }
h2, h3 { font-weight: 600; letter-spacing: -0.01em; }
.lede { color: #6B7785; font-size: 1.02rem; margin-top: .2rem; max-width: 70ch; }
.pill { display: inline-block; padding: .12rem .6rem; border-radius: 999px; color: white; font-size: .85rem; font-weight: 600; }
.reg { font-family: 'Source Serif 4', Georgia, serif; font-size: 1.02rem; line-height: 1.6; color: #1F2A36;
       border-left: 3px solid #2E6B57; padding: .2rem 0 .2rem 1rem; margin: .3rem 0 .2rem 0; max-width: 78ch; }
.cite { color: #6B7785; font-size: .85rem; margin-bottom: 1rem; }
.why li { margin-bottom: .25rem; }
.audit { color: #1F2A36; font-size: .92rem; border-bottom: 1px solid #D3DAD3; padding: .35rem 0; }
.audit b { font-weight: 600; }
</style>""", unsafe_allow_html=True)


def pill(status):
    return f'<span class="pill" style="background:{STATUS_COLOR[status]}">{STATUS_LABEL[status]}</span>'


def style(fig, height=380):
    fig.update_layout(template="simple_white", height=height, margin=dict(l=10, r=10, t=50, b=10),
                      paper_bgcolor="rgba(0,0,0,0)", plot_bgcolor="rgba(0,0,0,0)",
                      font=dict(family="Public Sans, sans-serif", color=INK, size=13),
                      legend=dict(orientation="h", y=1.02, yanchor="bottom", x=0))
    fig.update_xaxes(showgrid=False, linecolor=RULE)
    fig.update_yaxes(gridcolor=RULE, linecolor=RULE)
    return fig


def money_axis(fig, title="Amount (USD, log scale)"):
    ticks = [10, 100, 1000, 10000, 100000]
    fig.update_yaxes(type="log", title=title, tickvals=ticks, ticktext=["$10", "$100", "$1k", "$10k", "$100k"])
    return fig


def memo_markdown(memo):
    """Section headings on their own lines, bullets as a list, the suggestion in bold."""
    out = []
    for line in memo.splitlines():
        text = line.strip()
        if not text:
            continue
        head = text.rstrip(":").upper()
        if text.endswith(":") and head in {"FINDINGS", "REGULATION", "OPEN QUESTIONS", "OPEN QUESTIONS FOR THE ANALYST"}:
            out.append(f"\n**{head.capitalize()}**\n")
        elif text.upper().startswith("SUGGESTED NEXT STEP"):
            out.append(f"\n**Suggested next step:** {text.split(':', 1)[-1].strip()}")
        else:
            out.append(text if text.startswith("-") else f"- {text}")
    return "\n".join(out)


# ---------- Data ----------
@st.cache_data(ttl=5)
def load():
    con = db.connect()
    q = lambda sql, *a: pd.read_sql(sql, con, params=a)
    data = {
        "tx": db.load_table("transactions", parse_dates=["timestamp"]),
        "flags": db.load_table("flags", parse_dates=["timestamp"]),
        "truth": db.load_table("answer_key"),
        "cases": q("SELECT * FROM review_cases ORDER BY risk_score DESC"),
        "reports": q("""SELECT r.* FROM case_reports r JOIN (SELECT case_id, MAX(created_at) m FROM case_reports
                        GROUP BY case_id) x ON r.case_id = x.case_id AND r.created_at = x.m"""),
        "evidence": q("SELECT * FROM case_policy_evidence"),
        "audit": q("SELECT * FROM case_audit_log ORDER BY timestamp"),
        "metrics": db.load_table("daily_metrics"),
        "ingestion": db.load_table("ingestion_log"),
        "scores": db.load_table("transaction_scores"),
        "labels": db.load_table("analyst_labels"),
        "monitoring": db.load_table("model_monitoring"),
    }
    con.close()
    return data


d = load()
if d["tx"] is None or d["flags"] is None or d["cases"].empty:
    st.title("FinLLM alert review")
    st.warning("No data yet. Run: finllm run-all")
    st.stop()

cases = d["cases"]
counts = cases.status.value_counts()

st.title("FinLLM alert review")
st.markdown(f'<p class="lede">{len(d["tx"]):,} transactions screened, {len(d["flags"])} flagged, '
            f'{len(cases)} customers to review. {counts.get("open", 0)} cases are waiting for a decision. '
            f'Everything runs on this laptop.</p>', unsafe_allow_html=True)

queue_tab, case_tab, ask_tab, quality_tab = st.tabs(
    ["Alert queue", "Case file", "Ask the regulation", "How well it works"])


# ---------- Alert queue: the 90-day replay ----------
def replay_chart(tx, flags, cases):
    fl = flags.merge(cases[["customer_id", "case_id", "status"]], on="customer_id", how="left")
    fl["status"] = fl["status"].fillna("open")
    fl["hover"] = (fl.case_id + "<br>" + fl.txn_id + "  $" + fl.amount.map("{:,.2f}".format)
                   + "<br>" + fl.reasons_text.str.replace("; ", "<br>"))
    weeks = pd.date_range(tx.timestamp.min().normalize(), tx.timestamp.max().normalize() + pd.Timedelta(days=7),
                          freq="7D")

    def flagged_trace(upto):
        part = fl[fl.timestamp <= upto]
        return go.Scatter(x=part.timestamp, y=part.amount, mode="markers", name="Flagged",
                          marker=dict(size=11, color=part.status.map(STATUS_COLOR), line=dict(width=1.5, color="white")),
                          text=part.hover, hovertemplate="%{text}<extra></extra>", showlegend=False)

    fig = go.Figure()
    fig.add_trace(go.Scattergl(x=tx.timestamp, y=tx.amount, mode="markers", name="All transactions",
                               marker=dict(size=4, color="#C3CCC4"), hoverinfo="skip"))
    fig.add_trace(flagged_trace(weeks[-1]))
    for status, color in STATUS_COLOR.items():   # legend only
        fig.add_trace(go.Scatter(x=[None], y=[None], mode="markers", name=f"Flagged, {STATUS_LABEL[status].lower()}",
                                 marker=dict(size=11, color=color)))
    fig.frames = [go.Frame(data=[flagged_trace(w)], traces=[1], name=f"{w:%d %b}") for w in weeks]
    fig.update_layout(
        updatemenus=[dict(type="buttons", x=0, y=-0.2, xanchor="left", showactive=False,
                          buttons=[dict(label="Replay 90 days", method="animate",
                                        args=[None, dict(frame=dict(duration=450, redraw=True),
                                                         transition=dict(duration=250), fromcurrent=False)])])],
        sliders=[dict(x=0.17, y=-0.13, len=0.83, active=len(weeks) - 1, currentvalue=dict(prefix="Up to week of "),
                      steps=[dict(label=f"{w:%d %b}", method="animate",
                                  args=[[f"{w:%d %b}"], dict(mode="immediate", frame=dict(duration=0, redraw=True))])
                             for w in weeks])])
    return style(money_axis(fig), 520)


with queue_tab:
    st.subheader("Ninety days of activity")
    st.caption("Grey dots are every transaction. Coloured dots are flagged ones, coloured by the analyst's "
               "decision on that customer. Press Replay to watch the alerts arrive week by week.")
    st.plotly_chart(replay_chart(d["tx"], d["flags"], cases), key="replay")

    st.subheader("Cases to review")
    queue = cases.merge(d["reports"][["case_id", "checks"]], on="case_id", how="left")
    queue["Status"] = queue.status.map(STATUS_LABEL)
    queue["AI draft checks"] = queue.checks.fillna("no report yet").map(
        lambda c: "passed" if c == "passed" else ("no report yet" if c == "no report yet" else "warning"))
    st.dataframe(
        queue[["case_id", "customer_id", "Status", "risk_score", "n_flagged", "flagged_from", "AI draft checks"]]
        .rename(columns={"case_id": "Case", "customer_id": "Customer", "risk_score": "Risk score",
                         "n_flagged": "Flagged", "flagged_from": "First flag"}),
        hide_index=True,
        column_config={"Risk score": st.column_config.ProgressColumn(
            "Risk score", min_value=0, max_value=int(cases.risk_score.max()), format="%d")})


# ---------- Case file ----------
def history_chart(tx, flagged_ids, flags):
    normal = tx[~tx.txn_id.isin(flagged_ids)]
    hit = tx[tx.txn_id.isin(flagged_ids)].merge(flags[["txn_id", "reasons_text"]], on="txn_id")
    fig = go.Figure()
    fig.add_trace(go.Scatter(x=normal.timestamp, y=normal.amount, mode="markers", name="Usual activity",
                             marker=dict(size=7, color="#AEB9B0"),
                             text=normal.type + "  $" + normal.amount.map("{:,.2f}".format),
                             hovertemplate="%{x|%d %b %H:%M}<br>%{text}<extra></extra>"))
    fig.add_trace(go.Scatter(x=hit.timestamp, y=hit.amount, mode="markers", name="Flagged",
                             marker=dict(size=13, color="#9B2C2C", symbol="diamond", line=dict(width=1.5, color="white")),
                             text=hit.txn_id + "  $" + hit.amount.map("{:,.2f}".format) + "<br>"
                             + hit.reasons_text.str.replace("; ", "<br>"),
                             hovertemplate="%{x|%d %b %H:%M}<br>%{text}<extra></extra>"))
    return style(money_axis(fig), 340)


with case_tab:
    labels = {r.case_id: f"{r.case_id}   risk {r.risk_score}   {STATUS_LABEL[r.status]}" for r in cases.itertuples()}
    case_id = st.selectbox("Case", list(labels), format_func=labels.get)
    c = cases.set_index("case_id").loc[case_id]
    rows = d["flags"][d["flags"].customer_id == c.customer_id].sort_values("timestamp")
    report = d["reports"][d["reports"].case_id == case_id]

    st.markdown(f"### Customer {c.customer_id} &nbsp; {pill(c.status)}", unsafe_allow_html=True)
    st.caption(f"Risk score {c.risk_score}. {c.n_flagged} flagged transactions between "
               f"{c.flagged_from} and {c.flagged_to}.")

    st.plotly_chart(history_chart(d["tx"][d["tx"].customer_id == c.customer_id], set(rows.txn_id), d["flags"]),
                    key=f"hist_{case_id}")

    left, right = st.columns([3, 2], gap="large")
    with left:
        st.markdown("#### Why this customer was flagged")
        if not report.empty:
            st.markdown('<ul class="why">' + "".join(f"<li>{line[2:]}</li>"
                        for line in report.iloc[0].why_text.splitlines()) + "</ul>", unsafe_allow_html=True)
            st.caption("Computed from the transactions by the system, not written by the AI.")
            st.markdown("#### Draft summary")
            with st.container(border=True):
                st.markdown(report.iloc[0].narrative.replace("Decision: requires analyst review.", "").strip())
            ok = report.iloc[0].checks == "passed"
            st.caption(f"Drafted by {report.iloc[0].model} on this laptop. Automatic checks: "
                       f"{'passed' if ok else report.iloc[0].checks}. Verify against the transactions before relying on it.")
        else:
            st.info(f"No draft yet. Run: finllm explain {c.customer_id}")

        st.markdown("#### Flagged transactions")
        shown = rows
        if d["scores"] is not None:
            shown = rows.merge(d["scores"][["txn_id", "model_prob"]], on="txn_id", how="left")
        cols = ["txn_id", "timestamp", "type", "amount", "recipient_id", "country"] + \
               (["model_prob"] if "model_prob" in shown else []) + ["reasons_text"]
        st.dataframe(shown[cols]
                     .rename(columns={"txn_id": "Transaction", "timestamp": "Time", "type": "Type", "amount": "Amount",
                                      "recipient_id": "Recipient", "country": "Country", "model_prob": "Model score",
                                      "reasons_text": "Reasons"}),
                     hide_index=True, column_config={
                         "Amount": st.column_config.NumberColumn(format="$%.2f"),
                         "Model score": st.column_config.ProgressColumn(
                             min_value=0, max_value=1, format="%.2f",
                             help="Supervised model's probability that the transaction is suspicious")})

        st.markdown("#### AI investigation")
        st.caption("The local model investigates with read-only tools (history, peers, regulation, past cases) "
                   "and writes a memo. Every fact must come from a tool result; the suggestion is advice only.")
        if st.button("Investigate this case", key=f"inv_{case_id}"):
            from finllm.agent.investigate import investigate
            with st.status("Investigating... about a minute on a laptop", expanded=True) as status:
                try:
                    r = investigate(case_id)
                    status.update(label=f"Done: {r['n_steps']} tool calls in {r['seconds']}s", state="complete")
                except Exception as err:
                    status.update(label=f"Investigation failed: {type(err).__name__}: {err}", state="error")
            st.cache_data.clear()
        con_inv = db.connect()
        runs = pd.read_sql("SELECT * FROM agent_runs WHERE case_id = ? ORDER BY started_at DESC LIMIT 1",
                           con_inv, params=(case_id,))
        con_inv.close()
        if len(runs):
            run = runs.iloc[0]
            steps = json.loads(run.tools_used)
            st.markdown(f"**Steps taken** ({len(steps)} tool calls, {run.seconds:.0f}s, {run.model})")
            st.markdown("".join(f'<div class="audit"><b>{s["id"]}</b> &nbsp; {s["tool"]} &nbsp; '
                                f'<span style="color:#5A6B62">{", ".join(f"{k}={v}" for k, v in s["arguments"].items())}'
                                f'</span></div>' for s in steps), unsafe_allow_html=True)
            with st.container(border=True):
                st.markdown(memo_markdown(run.memo))
            ok = run.checks == "passed"
            st.caption(f"Suggestion: {run.suggestion or 'none given'} (advice, not a decision). Checks: "
                       f"{'passed' if ok else run.checks}. Trace {run.trace_id}: see MLflow, GenAI mode, Traces.")

    with right:
        st.markdown("#### What the regulation says")
        ev = d["evidence"][d["evidence"].case_id == case_id]
        for topic, group in ev.groupby("topic", sort=False):
            best = group.iloc[0]
            with st.expander(topic, expanded=topic.startswith("SAR filing")):
                for e in group.itertuples():
                    st.markdown(f'<div class="reg">{e.excerpt}</div><div class="cite">{e.source}, page {e.page}</div>',
                                unsafe_allow_html=True)

        st.markdown("#### Decision")
        form_n = st.session_state.get("form_n", 0)   # a fresh form after each saved decision
        with st.form(f"decide_{case_id}_{form_n}"):
            choice = st.radio("Outcome", ["escalate", "needs_info", "close"], horizontal=True,
                              format_func={"escalate": "Escalate", "needs_info": "Ask for more information",
                                           "close": "Close"}.get)
            note = st.text_area("Reason", placeholder="What in the evidence supports this decision?")
            analyst = st.text_input("Your name", value="Prashasti")
            if st.form_submit_button("Record decision", type="primary"):
                con = db.connect()
                try:
                    db.decide(con, case_id, choice, analyst.strip() or "analyst", note)
                    con.commit()
                    st.cache_data.clear()
                    st.session_state["form_n"] = form_n + 1
                    st.toast(f"Decision recorded: {case_id} {db.DECISIONS[choice].replace('_', ' ')}")
                    time.sleep(0.6)
                    st.rerun()
                except ValueError as err:
                    st.error(f"Not recorded: {err}.")
                finally:
                    con.close()

        st.markdown("#### Audit trail")
        for a in d["audit"][d["audit"].case_id == case_id].itertuples():
            st.markdown(f'<div class="audit"><b>{a.timestamp[5:16].replace("T", " ")}</b> &nbsp; {a.actor} &nbsp; '
                        f'{a.action.replace("_", " ")}<br><span style="color:{MUTED}">{a.detail}</span></div>',
                        unsafe_allow_html=True)


# ---------- Ask the regulation ----------
@st.cache_resource
def qa_tools():
    import chromadb
    from finllm.rag import qa as ask
    collection = chromadb.PersistentClient(path=str(config.CHROMA_DIR)).get_collection(config.COLLECTION_NAME)
    return ask, collection


with ask_tab:
    st.subheader("Ask the FFIEC Suspicious Activity Reporting guidance")
    st.caption("Answers come only from the manual, with page numbers. If the manual does not cover it, "
               "FinLLM says so instead of guessing.")
    question = st.text_input("Question", placeholder="How long must SAR supporting documentation be retained?")
    mode = st.radio("Model", ["careful", "fast"], horizontal=True,
                    format_func={"careful": f"Careful ({config.QA_MODEL}, thinks first, about a minute)",
                                 "fast": f"Fast ({config.LLM_MODEL}, a few seconds, less reliable)"}.get)
    if st.button("Ask", type="primary") and question.strip():
        from finllm.llm import ask_llm
        ask, collection = qa_tools()
        start = time.time()
        with st.status("Searching the manual...", expanded=False) as status:
            hits = ask.retrieve(collection, question)
            status.update(label=f"Found {len(hits)} passages. Writing the answer...")
            answer = ask_llm(ask.build_prompt(question, hits), system=ask.SYSTEM_PROMPT, thinking=(mode == "careful"))
            ask.log(question, hits, answer)
            status.update(label=f"Answered in {time.time() - start:.0f} seconds", state="complete")
        refused = ask.REFUSAL.lower() in answer.lower()
        with st.container(border=True):
            st.markdown(answer)
        if refused:
            st.caption("The manual does not answer this question, so FinLLM did not guess.")
        st.markdown("#### Sources")
        for n, (_, text, meta, _) in enumerate(hits, start=1):
            if f"[{n}]" in answer:
                st.markdown(f'<div class="reg">{text[:500]}...</div><div class="cite">[{n}] {meta["source"]}, '
                            f'page {meta["page"]}</div>', unsafe_allow_html=True)


# ---------- How well it works ----------
@st.cache_resource
def expected_pages():
    from finllm.cases.build import STANDARD_TOPICS, REASON_TOPICS
    return {name: pages for name, (_, pages) in {**STANDARD_TOPICS, **REASON_TOPICS}.items()}


with quality_tab:
    st.subheader("Measured, not assumed")
    st.caption("The synthetic data has planted suspicious patterns, so the detector can be graded against an "
               "answer key it never sees. Results are on synthetic data and one regulatory document.")

    truth = d["truth"]
    if truth is not None:
        tx = d["tx"].merge(truth, on="txn_id").merge(d["flags"][["txn_id", "source"]], on="txn_id", how="left")
        susp, flagged = tx.pattern.ne("normal"), tx.source.notna()
        tp, fp, fn = (susp & flagged).sum(), (~susp & flagged).sum(), (susp & ~flagged).sum()
        caught = tx[susp & flagged].customer_id.nunique()
        a, b, c3, d4 = st.columns(4)
        a.metric("Precision", f"{tp / max(tp + fp, 1):.0%}", help="Of the transactions flagged, how many were truly suspicious")
        b.metric("Recall", f"{tp / max(tp + fn, 1):.0%}", help="Of the truly suspicious transactions, how many were flagged")
        c3.metric("Suspicious customers caught", f"{caught}/{tx[susp].customer_id.nunique()}")
        d4.metric("False alarms", int(fp))

        st.markdown("#### Which layer caught each pattern")
        names = {"rules": "Rules", "anomaly": "Anomaly", "ml": "Anomaly", "model": "Supervised"}
        label = lambda s: "Missed" if s == "missed" else " + ".join(names[p] for p in s.split("+"))
        by = (tx[susp].assign(caught_by=tx[susp].source.fillna("missed").map(label))
              .groupby(["pattern", "caught_by"]).size().reset_index(name="n"))
        palette = ["#2E6B57", "#7FA594", "#B7791F", "#5B7DB1", "#8A6FB0", "#C9A227", "#4F8A8B"]
        kinds = sorted(k for k in by.caught_by.unique() if k != "Missed")
        colors = {k: palette[i % len(palette)] for i, k in enumerate(kinds)} | {"Missed": "#9B2C2C"}
        fig = go.Figure([go.Bar(y=g.pattern.str.replace("_", " "), x=g.n, name=k, orientation="h",
                                marker_color=colors[k]) for k in colors for g in [by[by.caught_by == k]] if len(g)])
        fig.update_layout(barmode="stack", legend_traceorder="normal")
        fig.update_xaxes(title="Suspicious transactions")
        st.plotly_chart(style(fig, 300), key="layers")
        spree = tx[tx.pattern == "spending_spree"]
        if len(spree):
            st.caption(f"The spending spree pattern has no rule written for it, so only the models can catch it: "
                       f"{spree.source.notna().sum()} of {len(spree)} caught. The anomaly model learns from this "
                       f"bank's first 30 days; the supervised model learns from other banks' labeled cases.")

    st.markdown("#### Policy links and AI drafts")
    exp = expected_pages()
    ev = d["evidence"]
    links = ev.groupby(["case_id", "topic"]).page.apply(set).reset_index()
    links["ok"] = [bool(exp.get(t, set()) & pages) for t, pages in zip(links.topic, links.page)]
    reports = d["reports"]
    p1, p2, p3 = st.columns(3)
    p1.metric("Policy links on the expected page", f"{links.ok.sum()}/{len(links)}")
    p2.metric("AI drafts passing automatic checks", f"{(reports.checks == 'passed').sum()}/{len(reports)}")
    p3.metric("Human decisions recorded", int((d["audit"].action == "decision").sum()))
    st.caption("Regulation Q&A is evaluated separately with: finllm eval-rag (24 questions).")

    m = d["metrics"]
    if m is not None and len(m):
        st.markdown("#### Pipeline health")
        m = m.sort_values("day")
        log = d["ingestion"]
        latest = log.sort_values("run_at").groupby("day").tail(1) if log is not None else None
        h1, h2, h3 = st.columns(3)
        h1.metric("Days processed", len(m))
        if latest is not None:
            h2.metric("Batches rejected", int((latest.passed == 0).sum()),
                      help="A day is rejected when more than 5% of its rows fail the data contract")
            h3.metric("Rows quarantined", int(latest.quarantined.sum()))
        fig = go.Figure()
        for col, name, color in [("precision_to_date", "Precision so far", "#2E6B57"),
                                 ("recall_to_date", "Recall so far", "#B7791F")]:
            if col in m:
                fig.add_trace(go.Scatter(x=m.day, y=m[col], name=name, mode="lines", line=dict(color=color, width=2)))
        if "amount_psi" in m:
            fig.add_trace(go.Bar(x=m.day, y=m.amount_psi, name="Amount drift (PSI)", marker_color="#C9D3CC",
                                 yaxis="y2"))
        fig = style(fig, 320)
        fig.update_layout(yaxis=dict(title="Precision and recall", range=[0, 1.05], tickformat=".0%"),
                          yaxis2=dict(overlaying="y", side="right", title="Drift (PSI)", showgrid=False,
                                      range=[0, 1], tickvals=[0, 0.1, 0.25, 0.5, 1]))
        st.plotly_chart(fig, key="health")
        st.caption("Precision and recall are graded against the answer key as the days arrive. Drift compares the "
                   "last 7 days of amounts with the 30-day training window; above 0.25 is a large shift.")
        if latest is not None:
            bad = latest[(latest.quarantined > 0) | (latest.passed == 0)]
            if len(bad):
                st.dataframe(bad[["day", "received", "loaded", "quarantined"]]
                             .assign(outcome=bad.passed.map({1: "bad rows quarantined", 0: "whole batch rejected"})),
                             hide_index=True)

    st.markdown("#### The model and analyst feedback")
    champion = None
    try:
        from finllm.detection.supervised import load_champion
        champion = load_champion()
    except Exception:
        pass
    labels = d["labels"]
    f1, f2, f3 = st.columns(3)
    f1.metric("Live model", champion[2] if champion else "none registered",
              help="The version with the @champion alias in the MLflow registry")
    f2.metric("Analyst labels", 0 if labels is None else len(labels),
              help="Transactions labeled by decisions: escalated = suspicious, closed = false alarm")
    sim = 0 if labels is None else int((labels.decided_by == "sim-analyst").sum())
    f3.metric("of which simulated", sim, help="Decided by the simulated reviewer (finllm simulate-reviews)")

    mon = d["monitoring"]
    if mon is not None and len(mon):
        day = mon.day.max()
        latest_drift = mon[mon.day == day].sort_values("psi", ascending=False).head(8)
        fig = go.Figure(go.Bar(x=latest_drift.psi, y=latest_drift.feature, orientation="h",
                               marker_color=["#9B2C2C" if v > 0.25 else "#7FA594" for v in latest_drift.psi]))
        fig.add_vline(x=0.25, line_dash="dot", line_color="#9B2C2C",
                      annotation_text="large shift", annotation_position="top")
        fig.update_layout(yaxis=dict(autorange="reversed"))
        fig.update_xaxes(title=f"Drift (PSI), last 7 days to {day} vs training data")
        st.plotly_chart(style(fig, 300), key="drift")
        st.caption("Each bar compares one model feature in the last 7 days with the training data. Red bars "
                   "(above 0.25) mean the data has moved enough to consider retraining; the retrain sensor in "
                   "Dagster starts a run when this lasts 3 days or when 10 new analyst labels arrive.")
