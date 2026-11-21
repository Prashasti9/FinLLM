import pandas as pd

from finllm.cases.build import best_excerpt
from finllm.cases.explain import grounding_check, missing_sections
from finllm.cases.why import why_bullets


def test_grounding_check_catches_invented_id_amount_and_accusation():
    text = "T99999 moved $1,234.00 and this looks like money laundering."
    warnings = grounding_check(text, allowed_ids={"T00001"}, allowed_amounts={500.0})
    joined = " ".join(warnings)
    assert "T99999" in joined and "$1,234.00" in joined and "laundering" in joined


def test_grounding_check_passes_clean_text():
    text = "SUMMARY: T00001 was a deposit of $500.00."
    assert grounding_check(text, allowed_ids={"T00001"}, allowed_amounts={500.0}) == []


def test_missing_sections():
    assert missing_sections("SUMMARY: x\nOPEN QUESTIONS FOR THE ANALYST:\n- y\nDecision: requires analyst review.") == []
    assert "Decision:" in missing_sections("SUMMARY: x")


def test_why_bullets_count_exactly():
    flagged = pd.DataFrame({
        "reasons": [["REPEATED_NEAR_CTR_THRESHOLD", "LARGE_VS_HISTORY"], ["NEAR_CTR_THRESHOLD", "LARGE_VS_HISTORY"]],
        "amount_ratio": [46.0, 47.1], "tx_last_hour": [1, 1], "days_since_last": [1, 1],
        "foreign": [False, False], "country": ["US", "US"], "big_out_7d": [0, 0],
    })
    baseline = pd.DataFrame({"hour": [10, 11, 12]})
    bullets = why_bullets(flagged, baseline, 205.24)
    assert bullets[0].startswith("2 of 2 flagged transactions were at least 10x")
    assert "47.1x" in bullets[0]
    assert "1 of these came with 2 or more such deposits" in bullets[1]


def test_best_excerpt_returns_the_matching_sentence():
    text = ("Banks file reports. Common cash structuring techniques often involve transactions slightly under the "
            "CTR threshold. Unrelated closing sentence about board notification. Another unrelated one.")
    excerpt, score = best_excerpt(text, "cash structuring transactions slightly under the CTR threshold")
    assert "slightly under the CTR threshold" in excerpt
    assert score >= 3
