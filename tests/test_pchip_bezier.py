"""Offline regression tests for the optional G1 interpolation modes."""
import numpy as np
import pytest

from client.core.inter_chunk_fuser import InterChunkFuser
from client.core.intra_chunk_smoother import IntraChunkSmoother
from conf.client_conf import get_client_config


def test_new_modes_are_opt_in():
    cfg = get_client_config()
    assert cfg.intra_chunk.intra_chunk_mode == "fitting"
    assert cfg.inter_chunk.inter_chunk_mode == "min_jerk"
    assert cfg.inter_chunk.bezier.duration_ms == 200.0


@pytest.mark.parametrize("mode", ["interpolation", "pchip"])
def test_interpolation_knots_gripper_and_progress(mode):
    cfg = get_client_config().intra_chunk
    cfg.intra_chunk_mode = mode
    t = np.arange(5) / 8
    raw = np.array([[0, 1, 1, 0, -1], [0, 1, 0, 1, 1]], dtype=float)
    q, v, a, grid, progress = IntraChunkSmoother(cfg).process(
        t, raw, time_step=31.25, task_progress=2*t, step_indices=[1]
    )
    np.testing.assert_allclose(q[:, ::4], raw[:, :-1])
    np.testing.assert_array_equal(q[1], np.repeat(raw[1, :-1], 4))
    assert not v[1].any() and not a[1].any()
    np.testing.assert_allclose(progress, 2*grid)
    if mode == "pchip":
        np.testing.assert_allclose(q[0, 4:8], 1)


def bridge(ms, period, start=5, first=False, joints=None):
    cfg = get_client_config().inter_chunk
    cfg.inter_chunk_mode = "bezier"
    cfg.bezier.duration_ms = ms
    t = np.arange(100) * period / 1000
    q = np.stack((t, (t > 0.1).astype(float)))
    v = np.stack((np.ones_like(t), np.zeros_like(t)))
    state = (None, None) if first else (np.array([0.5, 0.5]), np.array([-1., 0.]))
    result = InterChunkFuser(cfg).process(
        q.copy(), v, np.zeros_like(q), t, start, *state, joint_indices=joints, step_indices=[1]
    )
    return q, result


@pytest.mark.parametrize("period,ms,n", [(3.75, 200., 53), (5., 100., 20)])
def test_bezier_locality_and_velocity(period, ms, n):
    raw, (q, v, _, start) = bridge(ms, period, joints=[0])
    assert start == 5
    np.testing.assert_array_equal(q[:, :start], raw[:, :start])
    np.testing.assert_allclose(q[:, start+n:], raw[:, start+n:])
    assert v[0, start] == -1
    u = np.arange(n+1) / n
    duration = n * period / 1000
    end = raw[0, start+n]
    expected = (1-u)**2*(1+2*u)*0.5 + u**2*(3-2*u)*end - duration*u*(1-u)
    np.testing.assert_allclose(q[0, start:start+n+1], expected)


def test_bezier_respects_step_indices_without_explicit_joint_list():
    raw, (q, v, a, _) = bridge(200., 3.75)
    np.testing.assert_array_equal(q[1], raw[1])
    assert not v[1].any() and not a[1].any()


def test_first_chunk_and_insufficient_horizon():
    raw, (q, _, _, _) = bridge(200., 3.75, first=True)
    np.testing.assert_array_equal(q, raw)
    with pytest.raises(ValueError, match="remaining chunk"):
        bridge(200., 3.75, start=90)
