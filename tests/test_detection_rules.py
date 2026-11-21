from finllm.detection.detect import add_features, apply_rules
from tests.conftest import make_tx


def normal_history(cid="C1", days=20):
    return [(cid, f"2026-06-{d:02d} 12:00", "payment", 100.0 + d, f"M{d % 3}", "US") for d in range(1, days + 1)]


def reasons_of(df, txn_id):
    return df.set_index("txn_id").loc[txn_id, "reasons"]


def test_normal_customer_is_not_flagged():
    df = apply_rules(add_features(make_tx(normal_history())))
    assert not df["rule_flag"].any()


def test_repeated_deposits_just_under_ctr_threshold():
    rows = normal_history() + [("C1", "2026-06-21 10:00", "deposit", 9500.0, "SELF", "US"),
                               ("C1", "2026-06-22 10:00", "deposit", 9400.0, "SELF", "US")]
    df = apply_rules(add_features(make_tx(rows)))
    last = df.iloc[-1]
    assert "REPEATED_NEAR_CTR_THRESHOLD" in last["reasons"]
    assert last["rule_flag"]


def test_velocity_burst_of_five_in_an_hour():
    rows = normal_history() + [("C1", f"2026-06-25 02:{m:02d}", "transfer", 120.0, f"N{m}", "US") for m in range(0, 50, 10)]
    df = apply_rules(add_features(make_tx(rows)))
    assert "HIGH_VELOCITY" in df.iloc[-1]["reasons"]
    assert "NIGHT_ACTIVITY" in df.iloc[-1]["reasons"]


def test_large_foreign_transfer_to_new_recipient():
    rows = normal_history() + [("C1", "2026-06-23 15:00", "transfer", 9000.0, "X1", "KY")]
    df = apply_rules(add_features(make_tx(rows)))
    r = df.iloc[-1]["reasons"]
    assert {"LARGE_VS_HISTORY", "NEW_RECIPIENT_LARGE", "FOREIGN_DESTINATION"} <= set(r)


def test_dormant_account_reactivation():
    rows = normal_history(days=5) + [("C1", "2026-08-20 11:00", "deposit", 50000.0, "SELF", "US")]
    df = apply_rules(add_features(make_tx(rows)))
    assert "DORMANT_REACTIVATION" in df.iloc[-1]["reasons"]


def test_features_use_only_past_history():
    """The first transaction has no history, so its ratio must be neutral (no look-ahead)."""
    df = add_features(make_tx(normal_history()))
    assert df.iloc[0]["amount_ratio"] == 1.0
