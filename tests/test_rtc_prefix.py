import numpy as np
import pytest

from client.core.rtc_prefix import build_rtc_prefix
from server.models.lingbot_v2 import ModelVLA


def test_prefix_uses_submitted_history_then_current_plan():
    submitted = [(9.95, np.full(16, 1.0)), (10.02, np.full(16, 2.0))]
    fitted = np.tile(np.arange(100, dtype=np.float32), (16, 1))
    prefix = build_rtc_prefix(10.0, 10.06, 0.05, 0.02, 0.01,
                              submitted, fitted, 10, max_steps=12)
    assert prefix.shape == (6, 16)
    np.testing.assert_array_equal(prefix[:, 0], [1, 2, 2, 2, 12, 14])


def test_prefix_refuses_missing_or_stale_history():
    fitted = np.zeros((16, 50), dtype=np.float32)
    assert build_rtc_prefix(10.0, 10.02, .1, .02, .01, [], fitted, 0) is None
    assert build_rtc_prefix(10.0, 11.2, .1, .02, .01,
                            [(10.0, np.zeros(16))], fitted, 0) is None


def test_adapter_refuses_rtc_with_a_model_source_without_support():
    model = object.__new__(ModelVLA)
    model.policy = object()
    model.chunk_size = 50
    data = {'obs': {'state': np.zeros(20), 'language': ['task'],
                    'rtc_known_actions': np.zeros((2, 16))},
            'ref_timestamp': 0, 'loc_timestamp': 0}
    with pytest.raises(RuntimeError, match='requires'):
        model.infer([data])
