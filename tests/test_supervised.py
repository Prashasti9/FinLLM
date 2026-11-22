import numpy as np
import pandas as pd

from finllm.detection.simulate import generate
from finllm.detection.supervised import FEATURES, features, pick_threshold


def test_simulated_banks_differ_and_are_reproducible():
    a, _ = generate(1)
    b, _ = generate(1)
    c, _ = generate(2)
    pd.testing.assert_frame_equal(a, b)
    assert len(a) != len(c) or not a["amount"].equals(c["amount"])


def test_features_use_only_the_past():
    df, _ = generate(3)
    cut = df["timestamp"].min() + pd.Timedelta(days=40)
    _, full = features(df)
    _, early = features(df[df["timestamp"] < cut])
    n = len(early)
    pd.testing.assert_frame_equal(full.iloc[:n].reset_index(drop=True), early.reset_index(drop=True),
                                  check_dtype=False)
    assert list(full.columns) == FEATURES


def test_threshold_keeps_precision_target():
    y = np.array([0] * 90 + [1] * 10)
    prob = np.r_[np.linspace(0, 0.5, 90), np.linspace(0.4, 1, 10)]
    t = pick_threshold(y, prob, min_precision=0.9)
    flagged = prob >= t
    assert (y[flagged] == 1).mean() >= 0.9
