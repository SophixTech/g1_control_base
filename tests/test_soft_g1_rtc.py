import numpy as np
import pytest
from client.core.g1_limits import PLAN_HIGH
from server.models.lingbot_v2.soft_join import arm_extension, join_velocity


@pytest.mark.parametrize('k',[4,5,6])
def test_join(k):
    a = np.random.default_rng(k).normal(0,.07,(50,16)).astype(np.float32)
    x = join_velocity(a,k)
    np.testing.assert_array_equal(x[:k],a[:k])
    np.testing.assert_array_equal(x[k+10:],a[k+10:])
    np.testing.assert_array_equal(x[:,14:],a[:,14:])
    np.testing.assert_allclose(x[k,:14]-x[k-1,:14],a[k-1,:14]-a[k-2,:14],atol=1e-7)
    np.testing.assert_array_equal(x[k,:14],arm_extension(a[:k],50)[0])


def test_boundary_has_priority():
    a = np.zeros((50,16))
    a[3,:14] = PLAN_HIGH
    assert np.all(join_velocity(a,4)[4:10,:14]<=PLAN_HIGH)
    with pytest.raises(ValueError):
        arm_extension(a[:1],50)


def test_adaptive_release_period_and_fallback():
    from server.models.lingbot_v2.soft_join import adaptive_join
    actions = np.zeros((50,16),np.float32)
    actions[5:,1] = .5
    actions[:,14:] = .2
    for dt,minimum in ((.12,4),(.14,5),(.18,6)):
        y, steps = adaptive_join(actions,5,dt)
        assert steps[0] == minimum and steps[1] > minimum
        np.testing.assert_array_equal(y[:5], actions[:5])
        np.testing.assert_array_equal(y[5,:14],actions[4,:14])
        np.testing.assert_array_equal(y[:,14:],actions[:,14:])
        for j,n in enumerate(steps):
            np.testing.assert_array_equal(y[5+n:,j],actions[5+n:,j])
    for dt in (None, np.nan, 5., -1.):
        y,steps = adaptive_join(actions,5,dt)
        np.testing.assert_array_equal(y,join_velocity(actions,5))
        assert np.all(steps==10)


def test_adaptive_velocity_on_moving_prefix():
    from server.models.lingbot_v2.soft_join import adaptive_join
    actions = np.arange(50,dtype=float)[:,None]*np.full((1,16),.002)
    actions[6:,3] += .4
    y,steps = adaptive_join(actions,6,.129)
    np.testing.assert_allclose(y[6,:14]-y[5,:14],.002,atol=1.e-7)
    assert steps[3] > steps[0]


def test_lead_guard_keeps_braking_responsive():
    from server.models.lingbot_v2.soft_join import adaptive_join
    a = np.arange(50)[:, None] * np.full((1,16), .003)
    a[5:,0] += .005
    a[5:,1] -= .005
    _,steps = adaptive_join(a,5,.128,mode='fast')
    assert steps[0] > steps[1] == 4


def test_reversal_is_local_and_preserves_prefix_and_grippers():
    from server.models.lingbot_v2.soft_join import reversal_join, adaptive_join
    a = np.zeros((50,16))
    a[:5,:2] = np.arange(5)[:,None]*.004
    a[5:,0] = .016-np.arange(1,46)*.004
    a[5:,1] = .016+np.arange(1,46)*.004
    a[:,14:] = np.arange(50)[:,None]%2
    old,n = adaptive_join(a,5,.128)
    q,l,turns = reversal_join(a,5,.128)
    assert turns==[0] and l[0]<n[0]
    np.testing.assert_array_equal(q[:5],a[:5])
    np.testing.assert_array_equal(q[:,1:],old[:,1:])
    np.testing.assert_allclose(q[5,0]-q[4,0],.004)
    assert q[8,0]<old[8,0]
    a[5:,0]=.01
    a[7,0]=-.02
    assert not reversal_join(a,5,.128)[2]


def test_reversal_rejects_unsafe_jump():
    from server.models.lingbot_v2.soft_join import reversal_join
    a = np.zeros((50,16))
    a[:5,0] = np.arange(5)*.01
    a[5:,0] = -1-np.arange(45)*.01
    assert not reversal_join(a,5,.128)[2]
