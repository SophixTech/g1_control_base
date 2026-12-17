"""Offline regression tests for the G1 smooth_velocity hot path."""
import numpy as np
import pytest

from client.core.inter_chunk_fuser import InterChunkFuser
from conf.client_conf import get_client_config


@pytest.mark.parametrize("dtype", [np.float32, np.float64])
def test_smooth_precompiled_limits_and_step_channels(dtype):
    cfg = get_client_config().inter_chunk
    cfg.inter_chunk_mode = "smooth_velocity"
    cfg.smooth_velocity.max_vel = 1.0
    cfg.smooth_velocity.max_acc = 5.0
    fuser = InterChunkFuser(cfg)
    kernel = fuser._smooth_kernel
    assert kernel.targetoptions["nogil"]
    signatures = list(kernel.nopython_signatures)
    assert len(signatures) == 1
    t = np.arange(436) * .00375
    q = np.full((16, len(t)), 5., dtype=dtype)
    q[1] = -5
    z = np.zeros(16, dtype=dtype)
    out, _, _, start = fuser.process(
        q, np.zeros_like(q), np.zeros_like(q), t, 42, z, z, z,
        joint_indices=list(range(14)), step_indices=[14, 15])
    assert kernel.nopython_signatures == signatures
    assert start == 42
    np.testing.assert_array_equal(out[14:], q[14:])
    np.testing.assert_array_equal(out[:, :start], q[:, :start])
    v = np.minimum(np.arange(1, len(t)-start+1) * .00375 * 5, 1.)
    expected = np.cumsum(v) * .00375
    np.testing.assert_allclose(out[0, start:], expected, rtol=1e-6)
    np.testing.assert_allclose(out[1, start:], -expected, rtol=1e-6)
