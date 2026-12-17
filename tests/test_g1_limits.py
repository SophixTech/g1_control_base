import time
import numpy as np
import pytest

from client.core.g1_limits import (LOW, HIGH, PLAN_LOW, PLAN_HIGH,
                                   check_arm_command, limit_predictions)
from client.core.inter_chunk_fuser import InterChunkFuser
from client.robots.robot_proxy import RobotProxy
from conf.client_conf import get_client_config


def test_all_limits_and_unchanged_grippers():
    raw = np.array([[-8.] * 14 + [.8, .1], [8.] * 14 + [.7, .9]])
    q = limit_predictions(raw)
    np.testing.assert_array_equal(q[:, :14], np.stack([PLAN_LOW, PLAN_HIGH]))
    np.testing.assert_array_equal(q[:, 14:], raw[:, 14:])
    assert raw[0, 3] == -8.
    for bound, sign in [(LOW, -1), (HIGH, 1)]:
        check_arm_command(bound)
        for i in range(14):
            bad = bound.copy()
            bad[i] += sign * 1e-5
            with pytest.raises(ValueError):
                check_arm_command(bad)
    with pytest.raises(ValueError):
        check_arm_command([np.nan] * 14)


def test_stale_feedback():
    robot = RobotProxy.__new__(RobotProxy)
    robot._robot_type = 'agibot_g1'
    robot._arm_snapshot = (time.time_ns()-600_000_000, np.zeros(14))
    with pytest.raises(RuntimeError, match="stale"):
        robot.policy_arm_feedback()


def trajectory(direction, measured, speed):
    cfg = get_client_config().inter_chunk
    cfg.inter_chunk_mode = 'smooth_velocity'
    fuser = InterChunkFuser(cfg)
    dt = .00375
    t = np.arange(436)*dt
    z = np.zeros(16)
    pos = z.copy()
    vel = z.copy()
    pos[:14] = (PLAN_HIGH if direction > 0 else PLAN_LOW) - direction*.1
    vel[:14] = direction*speed
    target = np.full((16, len(t)), direction*5.)
    f = pos[:14] if measured is None else measured
    q,v,a,_ = fuser.process(target, target*0, target*0, t, 0, pos, vel, z,
                            list(range(14)), [14,15], arm_feedback=f)
    assert np.all(q[:14] <= PLAN_HIGH[:,None]+1e-12)
    assert np.all(q[:14] >= PLAN_LOW[:,None]-1e-12)
    assert abs(a[:14]).max() <= 10 + 1e-8
    assert len(fuser._smooth_kernel.signatures) == 1
    return v[:14]


@pytest.mark.parametrize("direction", [-1,1])
def test_brakes_in_both_directions_and_uses_feedback(direction):
    bound = HIGH if direction > 0 else LOW
    v = trajectory(direction, None, 1.)
    assert abs(v[:,-1]).max() < 1e-8
    assert (direction * trajectory(direction, None, 0.)[:,0] > 0).all()
    assert not trajectory(direction, bound, 0.).any()
