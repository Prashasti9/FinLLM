"""Dagster version of the daily pipeline: one partition per landing day.

Start the UI with:   dagster dev -m finllm.pipeline.definitions
Then either backfill the days from the UI, or turn on the landing_file_sensor and run
`finllm stream` in another terminal to deliver one day at a time.
"""
import dagster as dg

from finllm.detection import detect
from finllm.ingestion.landing import available_days
from finllm.ingestion.load import BatchRejected
from finllm.pipeline import steps

days = dg.DailyPartitionsDefinition(start_date="2026-06-01", end_date="2026-08-30")


class AIConfig(dg.Config):
    use_ai: bool = steps.USE_AI     # False skips Ollama (policy linking and narratives)


@dg.asset(partitions_def=days, group_name="ingestion",
          description="Validate the day's landing file, quarantine bad rows, load the rest into SQLite.")
def daily_transactions(context: dg.AssetExecutionContext) -> dg.MaterializeResult:
    day = context.partition_key
    try:
        s = steps.ingest(day)
    except BatchRejected as err:
        steps.metrics(day)
        raise dg.Failure(description=str(err), metadata={"day": day})
    return dg.MaterializeResult(metadata={
        "received": s["received"], "loaded": s["loaded"], "quarantined": s["quarantined"],
        "bad_share": dg.MetadataValue.float(float(s["bad_share"]))})


@dg.asset(deps=[daily_transactions], group_name="detection",
          description="Isolation Forest trained on the first 30 days. Materialize to retrain.")
def anomaly_model() -> dg.MaterializeResult:
    bundle = detect.train_anomaly_model(detect.add_features(detect.load()))
    return dg.MaterializeResult(metadata={
        "version": bundle["version"], "trained_rows": bundle["rows"],
        "window": f"{bundle['trained_from']} to {bundle['trained_to']}",
        "alert_rate": dg.MetadataValue.float(bundle["alert_rate"])})


@dg.asset(group_name="feedback",
          description="Analyst decisions turned into training labels (escalated = 1, closed = 0).")
def analyst_labels() -> dg.MaterializeResult:
    from finllm.feedback.labels import build_labels
    c = build_labels()
    return dg.MaterializeResult(metadata={k: v for k, v in c.items()})


class TrainConfig(dg.Config):
    trigger: str = "manual"           # manual, labels or drift (set by the retrain sensor)


@dg.asset(group_name="detection", deps=[analyst_labels],
          description="XGBoost, logged to MLflow. With analyst labels it retrains and is promoted only if it "
                      "beats the champion on the holdout days.")
def transaction_classifier(config: TrainConfig) -> dg.MaterializeResult:
    from finllm.detection import supervised
    from finllm.feedback.labels import label_count
    if label_count() == 0:
        m, b, _ = supervised.train()
        supervised._champion.clear()
        return dg.MaterializeResult(metadata={"mode": "initial", "test_pr_auc": dg.MetadataValue.float(m["pr_auc"]),
                                              "test_recall": dg.MetadataValue.float(m["recall"])})
    r = supervised.retrain(trigger=config.trigger)
    meta = {"mode": "retrain", "trigger": config.trigger, "version": r["version"], "promoted": r["promoted"],
            "feedback_labels": r["feedback_labels"],
            "holdout_false_alarms": r["challenger"]["false_alarms"],
            "holdout_recall": dg.MetadataValue.float(r["challenger"]["recall"])}
    if r["champion"]:
        meta["champion_false_alarms"] = r["champion"]["false_alarms"]
    return dg.MaterializeResult(metadata=meta)


@dg.asset(partitions_def=days, deps=[daily_transactions, anomaly_model, transaction_classifier],
          group_name="detection",
          description="Rules and the anomaly model score the day; flags are written to SQLite.")
def scored_transactions(context: dg.AssetExecutionContext) -> dg.MaterializeResult:
    r = steps.score(context.partition_key)
    context.log.info(f"customers flagged: {r['customers']}")
    return dg.MaterializeResult(metadata={
        "flags": r["flagged"], "model_version": r["model_version"], "trained_now": r["trained_now"],
        "customers": dg.MetadataValue.text(", ".join(r["customers"]) or "none")})


@dg.asset(partitions_def=days, deps=[scored_transactions], group_name="cases",
          description="Open or refresh a case per customer flagged that day and link FFIEC pages.")
def review_cases(config: AIConfig) -> dg.MaterializeResult:
    r = steps.cases(steps.stale_case_customers(), config.use_ai)
    return dg.MaterializeResult(metadata={"cases": dg.MetadataValue.text(", ".join(r["cases"]) or "none"),
                                          "new_cases": r["new"], "policy_links": r["policy_links"]})


@dg.asset(partitions_def=days, deps=[review_cases], group_name="cases",
          description="AI-drafted narrative for each touched case, checked for invented IDs and amounts.")
def case_reports(config: AIConfig) -> dg.MaterializeResult:
    r = steps.reports(steps.customers_needing_report(), config.use_ai)
    return dg.MaterializeResult(metadata={k: v for k, v in r.items()})


@dg.asset(partitions_def=days, deps=[case_reports], group_name="monitoring",
          description="Data quality, flags, precision and recall so far, and amount drift vs the training window.")
def quality_metrics(context: dg.AssetExecutionContext) -> dg.MaterializeResult:
    row = steps.metrics(context.partition_key)
    meta = {k: v for k, v in row.items() if k != "day" and v is not None}
    if row.get("amount_psi", 0) > 0.25:
        context.log.warning(f"amount drift PSI {row['amount_psi']} is above 0.25")
    return dg.MaterializeResult(metadata=meta)


daily_pipeline = dg.define_asset_job(
    "daily_pipeline",
    executor_def=dg.in_process_executor,   # light, ordered steps: one process per run, not one per step
    selection=dg.AssetSelection.assets(daily_transactions, scored_transactions, review_cases,
                                       case_reports, quality_metrics))


retrain_job = dg.define_asset_job("retrain_model", selection=dg.AssetSelection.assets(analyst_labels,
                                                                                   transaction_classifier))
RETRAIN_EVERY_LABELS = 10     # retrain once this many new analyst labels have arrived
DRIFT_DAYS = 3                # or when features drifted strongly on this many recent days


@dg.sensor(job=retrain_job, minimum_interval_seconds=60, default_status=dg.DefaultSensorStatus.STOPPED)
def retrain_sensor(context: dg.SensorEvaluationContext):
    """Retrain when enough new labels exist, or when drift persists. The cursor remembers the label count
    and the drift day already acted on, so each condition triggers one run."""
    from finllm.feedback.labels import build_labels
    from finllm.monitoring.drift import drifted_days
    seen = dict(item.split("=") for item in (context.cursor or "labels=0,drift=").split(","))
    labels = build_labels()["labels"]
    if labels - int(seen["labels"]) >= RETRAIN_EVERY_LABELS:
        seen["labels"] = str(labels)
        context.update_cursor(",".join(f"{k}={v}" for k, v in seen.items()))
        yield dg.RunRequest(run_key=f"labels-{labels}", run_config={
            "ops": {"transaction_classifier": {"config": {"trigger": "labels"}}}})
        return
    drift = drifted_days()
    if len(drift) >= DRIFT_DAYS and drift[0][0] != seen["drift"]:
        seen["drift"] = drift[0][0]
        context.update_cursor(",".join(f"{k}={v}" for k, v in seen.items()))
        yield dg.RunRequest(run_key=f"drift-{drift[0][0]}", run_config={
            "ops": {"transaction_classifier": {"config": {"trigger": "drift"}}}})


@dg.sensor(job=daily_pipeline, minimum_interval_seconds=15, default_status=dg.DefaultSensorStatus.STOPPED)
def landing_file_sensor(context: dg.SensorEvaluationContext):
    """Start one run per new landing file. run_key stops the same day being processed twice."""
    for day in available_days():
        yield dg.RunRequest(run_key=day, partition_key=day)


defs = dg.Definitions(
    assets=[daily_transactions, anomaly_model, analyst_labels, transaction_classifier, scored_transactions,
            review_cases, case_reports, quality_metrics],
    jobs=[daily_pipeline, retrain_job],
    sensors=[landing_file_sensor, retrain_sensor],
)
