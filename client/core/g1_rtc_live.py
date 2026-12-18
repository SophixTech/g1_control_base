"""G1 SDK-to-client history. No hardware imports or IPC calls to the SDK."""
import time

import numpy as np


def suppress_gripper_echo(actions, last, k):
    """Suppress a transient reversal at the prefix edge using this plan alone."""
    edge = k - 1
    if edge < 0 or edge + 4 >= len(actions) or not np.isfinite(actions[:, 14:]).all():
        return actions
    out = actions.copy()
    for side, prior in enumerate(last):
        x = np.clip(actions[:, 14 + side], 0., 1.)
        # At 39 Hz the two confirmation points are 77 and 103 ms ahead.
        if (abs(x[edge] - prior) > .5 and abs(x[edge + 3] - prior) < .25
                and abs(x[edge + 4] - prior) < .25):
            out[max(edge - 2, 0):edge + 3, 14 + side] = prior
    return out


class SdkHistory:
    """One writer; never wait for the inference thread in a control callback."""
    size = 128
    width = 45

    def __init__(self, ctx):
        self.lock = ctx.Lock()
        self.buffer = ctx.RawArray('d', self.size*self.width)
        self.count = ctx.RawValue('Q', 0)

    def clear(self):
        with self.lock:
            self.count.value = 0

    def arm(self, motion, feedback, request_ns):
        if not self.lock.acquire(False):
            return
        try:
            index = self.count.value % self.size
            row = np.frombuffer(self.buffer, np.float64, self.width, 8*self.width*index)
            row[0:3] = motion.stamp, time.perf_counter_ns(), request_ns
            row[3:17] = motion.position
            row[17:31] = motion.velocity
            row[31:] = feedback
            self.count.value += 1
        finally:
            self.lock.release()

    def gripper(self, start, left, right):
        if not self.lock.acquire(False):
            return
        try:
            index = self.count.value % self.size
            row = np.frombuffer(self.buffer, np.float64, self.width, 8*self.width*index)
            row[:5] = start, time.perf_counter_ns(), -1, left, right
            self.count.value += 1
        finally:
            self.lock.release()

    def snapshot(self):
        if not self.lock.acquire(timeout=.001):
            return None
        try:
            end = self.count.value
            values = np.frombuffer(self.buffer, np.float64).copy()
            now = time.perf_counter_ns()
        finally:
            self.lock.release()
        rows = values.reshape(self.size,self.width)[np.arange(max(0,end-self.size),end)%self.size]
        return now, rows[rows[:,1] >= now-300_000_000]


class LiveRTC:
    """Keep prediction work outside the SDK worker, including Numba compilation."""
    def __init__(self, history):
        from client.core.g1_rtc_prefix import Latency
        from client.core.g1_local_smooth import LocalSmooth
        self.history = history
        self.latency = Latency()
        self.plan = None
        self.last_request = 0
        self.applied = 0
        self.fallback = 0
        self.reason = 'startup'
        m = LocalSmooth()
        zero = np.zeros(14)
        m.commit(zero, 0, .00375)
        p = m.preview(zero,zero,zero,4000000,0,.00375,gains=(10.,4.,4.,.3),target_acc=zero)
        m.guard_send(p,4000000,3.,10.)

    def filter_gripper(self, actions, k):
        snap = self.history.snapshot()
        if snap is None:
            return actions
        now, rows = snap
        grips = rows[rows[:, 2] == -1]
        if not len(grips) or now - grips[-1, 1] >= 60_000_000:
            return actions
        return suppress_gripper_echo(actions, grips[-1, 3:5], k)

    def remember(self, actions, observation, frame_s):
        self.plan = dict(actions=np.array(actions,copy=True),observation_pc_s=observation,
                         raw_period_s=frame_s, mono_ns=time.perf_counter_ns())

    def prefix(self, observation, join, frame_s):
        from client.core.g1_rtc_prefix import build_prefix
        self.reason = 'history'
        plan = self.plan
        if not plan or not join or join[-1] is None or plan['raw_period_s'] != frame_s:
            return None
        snap = self.history.snapshot()
        if snap is None:
            return None
        now, rows = snap
        if now-plan['mono_ns'] > 100_000_000:
            self.reason = 'stale_plan'
            return None
        arms = []
        for row in rows:
            start,end,request = map(int,row[:3])
            if request == -1:
                continue
            if request > self.last_request:
                self.latency.add((start-request)*1e-9)
                self.last_request = request
            arms.append(dict(send_start_ns=start,send_end_ns=end,positions=row[3:17],
                             smooth_velocity=row[17:31],local_join=(0,*join)))
            feedback = row[31:]
        if len(arms) < 2:
            return None
        result = build_prefix(observation,now*1e-9,self.latency.seconds,arms,[],feedback,plan,arm_only=True)
        if result is None or len(result)<2:
            self.reason = 'timing'
            return None
        self.reason = 'balanced'
        return result

    @property
    def status(self):
        return dict(mode='rtc', applied=self.applied, fallback=self.fallback,
                    last=self.reason, latency_ms=round(self.latency.seconds*1000,2))
