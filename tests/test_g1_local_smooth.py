"""No live transport. Exercise index ownership and post-queue join state."""
import numpy as np
import pytest

from client.core.g1_limits import PLAN_HIGH, PLAN_LOW
from client.core.g1_local_smooth import LocalSmooth
from client.core.realtime_data_manager import RealtimeDataManager
from conf.client_conf import get_client_config


def test_local_reader_includes_first_future_sample():
    r = RealtimeDataManager(get_client_config().rdm)
    grid = np.arange(40)*.00375
    q = np.tile(grid, (16,1))
    r.update_action_chunk_raw(q.T, grid)
    for index in (7, 11):
        r.update_action_chunk_fitted(q, q, q, grid, index,
                                     local_join=(.00375,3.,10.,.06))
        first, context = r.get_action_fitted(with_trace=True)
        assert context['fitted_index'] == index
        assert context['local_join'][0] == (1 if index == 7 else 2)
        np.testing.assert_array_equal(first[0], q[:,index])
        assert r.get_action_fitted(with_trace=True)[1]['fitted_index'] == index+1


def test_straight_line_no_braking_on_switch():
    motion = LocalSmooth()
    dt = .00375
    ns = 3750000
    v = np.full(14,.35)
    motion.commit(v*dt,ns,dt)
    motion.velocity = v.copy()  # seed an already moving arm
    for i in range(2,120):
        expected = v*dt*i
        p = motion.preview(expected,v,expected,i*ns,i//30,dt)
        np.testing.assert_allclose(p,expected,atol=1e-12)
        motion.commit(p,i*ns,dt)
    motion.reset()
    np.testing.assert_array_equal(motion.preview(v,v,-v,0,5,dt),-v)


def test_irregular_sdk_steps_feedback_and_limits():
    motion = LocalSmooth()
    q = np.zeros(14)
    q[3] = PLAN_LOW[3]+.05
    q[10] = PLAN_HIGH[10]-.05
    t = 0
    previous_v = np.zeros(14)
    dt = .00375
    for i in range(500):
        command = np.zeros(14)
        command[3],command[10] = (-3.,3.) if i < 250 else (0.,0.)
        t += 7800000 if i % 23 == 0 else 3900000
        p = motion.preview(command,np.zeros(14),q,t,i//33,.00375)
        assert (p >= PLAN_LOW).all() and (p <= PLAN_HIGH).all()
        motion.commit(p,t,.00375)
        assert np.max(abs(motion.velocity)) <= 3.
        assert np.max(abs(motion.velocity-previous_v)) <= 10*min(dt,motion.interval)+1.e-10
        previous_v,dt,q = motion.velocity,motion.interval,p
    with pytest.raises(RuntimeError,match='stale'):
        motion.preview(q,previous_v,q,t+200000000,99,.00375)


@pytest.mark.parametrize('delay_ns', [0, 40000, 54000, 100000])
def test_full_pd_inherits_integrated_velocity_not_sdk_difference(delay_ns):
    motion = LocalSmooth()
    z = np.zeros(14)
    v = np.full(14, .35)
    motion.commit(z, 0, .004)
    motion.velocity = v.copy()
    for i in range(1, 251):
        stamp = i * 4000000
        p = motion.preview(motion.position, v, z, stamp-delay_ns, i//32, .004,
                           gains=(10., 4., 4., .3), target_acc=z)
        np.testing.assert_allclose(motion.velocity, v, atol=1e-10)
        motion.commit(p, stamp, .004)
        np.testing.assert_allclose(motion.velocity, v, atol=1e-10)
        np.testing.assert_allclose(motion.dispatched_velocity,
                                   v*(1-delay_ns/4000000), atol=1e-10)


def test_guard_only_changes_constrained_joint_and_waits_for_commit():
    motion = LocalSmooth()
    z = np.zeros(14)
    motion.commit(z, 0, .004)
    motion.velocity[:2] = [.4, .1]
    motion.dispatched_velocity[1] = .099
    p = motion.preview(z, motion.velocity, z, 3950000, 1, .004,
                       gains=(10.,4.,4.,.3), target_acc=z)
    motion.guard_send(p, 3995000, 3., 10.)
    assert motion.velocity[0] == .4
    motion.commit(p, 4000000, .004)
    assert motion.velocity[0] == pytest.approx(.95 * 10 * .003995)
    assert motion.velocity[1] == pytest.approx(.1)
    assert motion.dispatched_velocity[1] == pytest.approx(.09875)
    with pytest.raises(RuntimeError):
        motion.commit(p, 8000000, .004)


@pytest.mark.parametrize("delay_ns", [0, 7417, 7682, 9817, 22500, 45000])
def test_braking_guard_covers_dispatch_delay_in_both_directions(delay_ns):
    motion = LocalSmooth()
    # Previous interval and guard timing from the left J6 braking case.
    motion.commit(np.zeros(14), 0, .004003847)
    motion.dispatched_velocity[:2] = [1.221726, -1.221726]
    motion.velocity[:] = motion.dispatched_velocity
    previous = motion.dispatched_velocity.copy()
    previous_dt = motion.interval
    guard_ns = 4071142
    zeros = np.zeros(14)
    target = -previous
    p = motion.preview(target, zeros, zeros, guard_ns - 1000, 1, .004,
                       gains=(10., 4., 4., .3), target_acc=zeros)
    motion.guard_send(p, guard_ns, 3., 10.)
    motion.commit(p, guard_ns + delay_ns, .004)
    acceleration = 2 * (motion.dispatched_velocity - previous) / (previous_dt + motion.interval)
    assert np.max(np.abs(acceleration)) <= 9.5 + 1e-9
    assert acceleration[0] < 0 < acceleration[1]
    np.testing.assert_array_equal(p[2:], zeros[2:])
