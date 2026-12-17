"""Build a G1 RTC constraint using only events available at request time."""
from bisect import bisect_right
from collections import deque
from statistics import median

import numpy as np
from scipy.interpolate import PchipInterpolator

from client.core.g1_limits import limit_predictions
from client.core.g1_local_smooth import LocalSmooth


class Latency:
    """Request to first applied arm command, including transport and scheduling."""
    def __init__(self):
        self.samples = deque(maxlen=20)

    def add(self, seconds):
        if .02 <= seconds <= .4:
            self.samples.append(seconds)

    @property
    def seconds(self):
        return median(self.samples) if self.samples else .160


def build_prefix(observation, now, latency, arms, grips, feedback, plan, max_steps=12, *, arm_only=False):
    """Times in seconds. SDK history must contain only completed successful sends.
    plan is the latest available model_chunk. Forecast holds the latest feedback
    tracking offset and gripper command. It never mutates the running controller.
    """
    frame = plan['raw_period_s']
    count = int(np.ceil((now - observation + latency) / frame))
    if not 0 <= now-observation < .1 or not 1 <= count <= max_steps:
        return None
    if len(arms) < 2 or (not arm_only and not grips) or plan['mono_ns'] > round(now*1e9):
        return None
    last, prev = arms[-1], arms[-2]
    at = [r['send_start_ns'] * 1e-9 for r in arms]
    gt = [r['send_start_ns'] * 1e-9 for r in grips]
    if (last['send_end_ns'] > round(now*1e9) or now-at[-1] > .025 or observation < at[0]):
        return None
    if not arm_only and (grips[-1]['send_end_ns'] > round(now*1e9) or now-gt[-1] > .2
                         or observation < gt[0]):
        return None
    if np.max(np.diff(at)) > .025 or (not arm_only and len(gt) > 1 and np.max(np.diff(gt)) > .2):
        return None
    chunk, period, vmax, amax, window, gains = last['local_join']
    if gains is None:
        raise ValueError('Replay requires Smooth A full PD')
    interval = (last['send_start_ns']-prev['send_start_ns'])*1e-9
    if not 0 < interval <= .025:
        return None
    motion = LocalSmooth()
    motion.stamp = last['send_start_ns']
    motion.position = np.asarray(last['positions'], float)
    motion.interval = interval
    motion.dispatched_velocity = (motion.position - prev['positions']) / interval
    velocity = last.get('smooth_velocity')
    motion.velocity = motion.dispatched_velocity if velocity is None else np.asarray(velocity, float)
    offset = np.asarray(feedback) - motion.position
    actions = limit_predictions(plan['actions'])
    curve = PchipInterpolator(np.arange(len(actions))*frame, actions[:, :14], axis=0)
    # The SDK can run slower than the interpolation grid. Advance the target
    # index at the grid period, but integrate on the observed SDK clock.
    tick = int(round(median(np.diff(at[-32:]))*1e9))
    if not 500_000 <= tick <= 20_000_000:
        return None
    result = []
    for i in range(count):
        target = observation + i*frame
        if target <= now:
            arm = arms[bisect_right(at, target)-1]['positions']
        else:
            while motion.stamp + tick <= round(target*1e9):
                stamp = motion.stamp + tick
                age = stamp*1e-9 - plan['observation_pc_s']
                u = round(age/period)*period
                if not 0 <= u <= curve.x[-1]:
                    return None
                q = motion.preview(curve(u), curve(u, 1), motion.position + offset,
                                   stamp, chunk, period, vmax, amax, window, gains, curve(u, 2))
                motion.guard_send(q, stamp, vmax, amax)
                motion.commit(q, stamp, period)
            arm = motion.position
        if arm_only:
            # Padding for the 16-D wire layout. These two slots are not constrained.
            result.append([*arm, 0., 0.])
            continue
        grip = grips[bisect_right(gt, min(now, target))-1]
        # The right hand SDK command may be quartic-mapped. The model uses
        # its pre-map value associated with that successful gripper send.
        left, right = grip['positions']
        if grip.get('input_target') is not None:
            right = np.clip(grip['input_target'], 0., 1.)
        result.append([*arm, left, right])
    prefix = np.asarray(result, dtype=np.float32)
    return prefix if prefix.shape == (count, 16) and np.isfinite(prefix).all() else None
