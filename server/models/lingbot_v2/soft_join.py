"""G1 absolute arm positions at the native action rate. Grippers stay discrete."""
import numpy as np
from client.core.g1_limits import PLAN_LOW, PLAN_HIGH
JOIN_STEPS = 10


def arm_extension(prefix, horizon):
    if not 2 <= len(prefix) < horizon:
        raise ValueError("Velocity matching requires two historical samples and a future sample")
    p = np.asarray(prefix, dtype=float)[:, :14]
    steps = np.arange(1, min(4, horizon-len(p))+1)[:, None]
    return np.clip(p[-1]+steps*(p[-1]-p[-2]), PLAN_LOW, PLAN_HIGH).astype(np.float32)


def join_velocity(actions, k):
    """Match the first free secant to the last committed secant at uniform dt."""
    result = actions.copy()
    p = np.asarray(actions, dtype=float)[:, :14]
    if not 2 <= k < len(p):
        raise ValueError('Invalid RTC boundary')
    # Quintic fade has zero first and second derivatives at both ends.
    # Keep the hard prefix untouched. Position limits override extrapolation.
    count = min(JOIN_STEPS, len(p)-k)
    start = p[k-1]
    delta = start-p[k-2]
    i = np.arange(count)[:, None]
    u = i/count
    w = (1-u)**3*(1+3*u+6*u**2)
    free = p[k:k+count]
    result[k:k+count,:14] = np.clip(free + w*(start+(i+1)*delta-free), PLAN_LOW, PLAN_HIGH)
    return result


def release_fraction(offset, steps):
    """Weight on the free position. The first free frame preserves velocity."""
    u = np.clip(np.asarray(offset, float) / steps, 0., 1.)
    return u**3 * (10 - 15*u + 6*u**2)


def adaptive_join(actions, k, cycle_s, frame_s=1/30, mode='balanced'):
    """Return joined actions and release lengths for the 14 arm joints.

    Use the last completed request interval, never the next switch time.
    The discrete tests guide blending only. Final limits stay in Smooth A.
    """
    if mode not in ('balanced','fast'):
        raise ValueError("Unknown RTC release mode")
    if not np.isfinite(frame_s) or frame_s <= 0:
        raise ValueError("Expected a positive action period")
    if not 2 <= k < len(actions):
        raise ValueError("Invalid RTC boundary")
    if (cycle_s is None or not np.isfinite(cycle_s) or not .02 <= cycle_s <= .4
            or len(actions)-k < JOIN_STEPS+2):
        return join_velocity(actions,k), np.full(14,min(JOIN_STEPS,len(actions)-k))
    minimum = int(np.clip(np.ceil(cycle_s/frame_s), 3, JOIN_STEPS))
    lengths = np.arange(minimum, JOIN_STEPS+1)
    # Include two free samples beyond the longest fade to inspect its exit.
    i = np.arange(JOIN_STEPS+2)
    free = np.asarray(actions[k:k+len(i), :14],float)
    last = np.asarray(actions[k-1,:14],float)
    tangent = last + (i[:,None]+1)*(last-actions[k-2,:14])
    fraction = release_fraction(i[None,:], lengths[:,None])
    paths = tangent + fraction[:,:,None]*(free-tangent)
    paths = np.clip(paths,PLAN_LOW,PLAN_HIGH)
    v = np.diff(paths,axis=1)/frame_s
    a = np.diff(v,axis=1)/frame_s
    # Leave room for PCHIP extrema and the derivative at the first free frame.
    # These are selection thresholds, not the robot's 3 and 10 SDK limits.
    ok = (abs(a[:,:minimum]).max(axis=1) <= 3.) & (abs(v).max(axis=1) <= 2.)
    # Evaluate near the next switch. Extend individual fades when the model
    # diverges from the local tangent, with ten frames as a best-effort cap.
    lead = paths[:,minimum] - tangent[minimum]
    if mode == 'balanced':
        ok &= abs(lead) <= .004
    else:
        # Fast release lets corrections against the current motion through.
        ahead = lead * (last-actions[k-2,:14]) > 0
        ok &= (~ahead) | (abs(lead) <= .002)
    ok[-1] = True  # fall back to the previous ten-frame join
    choice = ok.argmax(axis=0)
    steps = lengths[choice]
    result = actions.copy()
    use = i[:,None] < steps
    result[k:k+len(i),:14] = np.where(use,paths[choice,:,np.arange(14)].T,free)
    return result,steps


def reversal_join(actions, k, cycle_s, frame_s=1/30, mode='balanced'):
    """Shorten the fade only on joints with sustained opposite motion.

    Use pre-join predictions for direction. Keep the last committed secant
    for the first free step, and let the SDK guard enforce actual limits.
    """
    result, steps = adaptive_join(actions,k,cycle_s,frame_s,mode)
    if (cycle_s is None or not .02 <= cycle_s <= .4 or len(actions)-k < JOIN_STEPS+2):
        return result, steps, []
    q = np.asarray(actions,dtype=float)[:,:14]
    last = q[k-1]
    delta = last-q[k-2]
    incoming = delta/frame_s
    # Ignore the jump from the hard prefix to the first unconstrained sample.
    future = np.diff(q[k+1:k+6],axis=0)/frame_s
    direction = np.sign(incoming)
    opposing = -future*direction
    turning = ((abs(incoming) > .06) & (opposing.mean(axis=0) > .06)
               & ((opposing > .02).sum(axis=0) >= 3))
    if not turning.any():
        return result, steps, []
    lengths = np.arange(2,JOIN_STEPS+1)
    i = np.arange(JOIN_STEPS+2)
    free = q[k:k+len(i)]
    tangent = last+(i[:,None]+1)*delta
    fraction = release_fraction(i[None,:],lengths[:,None])
    paths = np.clip(tangent+fraction[:,:,None]*(free-tangent),PLAN_LOW,PLAN_HIGH)
    vel = np.diff(paths,axis=1)/frame_s
    acc = np.diff(vel,axis=1)/frame_s
    ok = ((abs(vel).max(axis=1)<=2.) & (abs(acc[:,:5]).max(axis=1)<=10.)
          & (lengths[:,None]<steps) & turning)
    chosen = np.flatnonzero(ok.any(axis=0))
    for j in chosen:
        idx = ok[:,j].argmax()
        n = lengths[idx]
        result[k:k+n,j] = paths[idx,:n,j]
        result[k+n:,j] = actions[k+n:,j]
        steps[j] = n
    return result,steps,chosen.tolist()
