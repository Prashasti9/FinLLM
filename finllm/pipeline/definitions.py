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


@dg.asset(group_name="detection",
          description="XGBoost trained on labeled history, logged to MLflow; champion promoted if PR-AUC improves.")
def transaction_classifier() -> dg.MaterializeResult:
    from finllm.detection import supervised
    m, b, combined = supervised.train()
    supervised._champion.clear()
    return dg.MaterializeResult(metadata={
        "test_pr_auc": dg.MetadataValue.float(m["pr_auc"]),
        "test_precision": dg.MetadataValue.float(m["precision"]),
        "test_recall": dg.MetadataValue.float(m["recall"]),
        "baseline_recall": dg.MetadataValue.float(b["recall"])})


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
    "daily_pipeline", partitions_def=days,
    executor_def=dg.in_process_executor,   # light, ordered steps: one process per run, not one per step
    selection=dg.AssetSelection.assets(daily_transactions, scored_transactions, review_cases,
                                       case_reports, quality_metrics))


@dg.sensor(job=daily_pipeline, minimum_interval_seconds=15, default_status=dg.DefaultSensorStatus.STOPPED)
def landing_file_sensor(context: dg.SensorEvaluationContext):
    """Start one run per new landing file. run_key stops the same day being processed twice."""
    for day in available_days():
        yield dg.RunRequest(run_key=day, partition_key=day)


defs = dg.Definitions(
    assets=[daily_transactions, anomaly_model, transaction_classifier, scored_transactions, review_cases,
            case_reports, quality_metrics],
    jobs=[daily_pipeline],
    sensors=[landing_file_sensor],
)
