from types import SimpleNamespace

import numpy as np
import pytest

from client.core.g1_limits import g1_model_state
from client.core.vla_client import VLAClient


@pytest.mark.parametrize("length", [16, 20])
def test_g1_request_converts_only_grippers_without_mutating_feedback(length):
    client = VLAClient.__new__(VLAClient)
    client.robot = SimpleNamespace(_robot_type="agibot_g1")
    client.task_language_manager = SimpleNamespace(get_current_language=lambda: "test")
    client._process_image = lambda frame: {}
    raw = np.arange(length, dtype=np.float32)
    raw[14:16] = [0.21733333, 120]
    original = raw.copy()
    frame = {"ref_timestamp": 1, "obs.state": raw}
    for _ in range(2):
        data, _ = client._process_data(frame)
        result = data["obs"]["state"]
        np.testing.assert_allclose(result[14:16], [0.21733333 / 120, 1])
        np.testing.assert_array_equal(result[:14], original[:14])
        np.testing.assert_array_equal(result[16:], original[16:])
        np.testing.assert_array_equal(raw, original)
    client.robot._robot_type = "mock"
    np.testing.assert_array_equal(client._process_data(frame)[0]["obs"]["state"], original)


def test_g1_feedback_bounds_and_invalid_input():
    np.testing.assert_array_equal(g1_model_state([0]*14 + [-1, 121])[14:], [0, 1])
    np.testing.assert_array_equal(g1_model_state([0]*14 + [0, 60])[14:], [0, .5])
    with pytest.raises(ValueError):
        g1_model_state([0]*14 + [np.nan, 1])
    with pytest.raises(ValueError):
        g1_model_state([0]*15)
