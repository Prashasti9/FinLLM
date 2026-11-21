"""Data quality gate for each daily batch: a pandera contract plus business rules.

Bad rows are quarantined with the reason; good rows continue. If too many rows fail,
the whole batch is stopped, because a broken export should not be scored at all.
"""
import pandas as pd
import pandera.pandas as pa

MAX_BAD_SHARE = 0.05          # stop the batch if more than 5% of rows fail
TYPES = ["payment", "transfer", "deposit", "withdrawal"]

CONTRACT = pa.DataFrameSchema(
    {
        "txn_id": pa.Column(str, pa.Check.str_matches(r"^T\d{5}$")),
        "timestamp": pa.Column("datetime64[ns]"),
        "customer_id": pa.Column(str, pa.Check.str_matches(r"^C\d{3}$")),
        "type": pa.Column(str, pa.Check.isin(TYPES)),
        "amount": pa.Column(float, [pa.Check.gt(0), pa.Check.lt(10_000_000)]),
        "recipient_id": pa.Column(str),
        "channel": pa.Column(str),
        "country": pa.Column(str, pa.Check.str_matches(r"^[A-Z]{2}$")),
    },
    strict=True, coerce=True,
)


def validate_batch(raw, day, already_loaded_ids=frozenset()):
    """Return (good_rows, quarantined_rows_with_reason, summary)."""
    df = raw.copy()
    df["timestamp"] = pd.to_datetime(df["timestamp"], errors="coerce")
    reasons = pd.Series("", index=df.index)

    def flag(mask, why):
        reasons.loc[mask & (reasons == "")] = why

    # 1. Contract: types, formats and allowed values (pandera collects every failing row)
    try:
        CONTRACT.validate(df, lazy=True)
    except pa.errors.SchemaErrors as err:
        for case in err.failure_cases.itertuples():
            if pd.notna(case.index):
                flag(df.index == case.index, f"{case.column}: {case.check}")
    flag(df.isna().any(axis=1), "missing value")

    # 2. Business rules the contract cannot express
    flag(df["timestamp"].dt.strftime("%Y-%m-%d") != day, "timestamp outside the batch day")
    flag(df.duplicated(subset="txn_id", keep="first"), "duplicate transaction id in batch")
    flag(df["txn_id"].isin(already_loaded_ids), "transaction id already loaded")

    bad = reasons != ""
    good = CONTRACT.validate(df[~bad]) if (~bad).any() else df[~bad]
    quarantined = raw[bad].assign(batch_day=day, reason=reasons[bad])
    share = bad.mean() if len(df) else 0.0
    summary = {"day": day, "received": len(df), "loaded": int((~bad).sum()), "quarantined": int(bad.sum()),
               "bad_share": round(float(share), 4), "passed": bool(share <= MAX_BAD_SHARE)}
    return good, quarantined, summary
