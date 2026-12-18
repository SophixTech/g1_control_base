"""G1 full PD and local chunk joins in the SDK worker, after coalescing stale commands."""
import numpy as np
from numba import njit

from client.core.g1_limits import PLAN_LOW, PLAN_HIGH, check_arm_command


@njit(cache=True, nogil=True)
def _step(q, measured, pos, vel, offset, slope, duration, reference,
          elapsed, dt, previous_dt, max_vel, max_acc, pd_speed):
    """Apply the local join and project each step onto the motion limits."""
    output = np.empty(14)
    next_reference = np.empty(14)
    effective_velocity = np.empty(14)
    dv = max_acc * min(dt, previous_dt)
    # Leave braking reserve for irregular intervals. Account for this step's travel.
    a = .5 * max_acc
    for j in range(14):
        if pd_speed.size:
            desired = pd_speed[j]
            next_reference[j] = q[j]
        else:
            u = min(elapsed / duration[j], 1.)
            # The correction vanishes with zero slope at the end of the window.
            correction = (1-u)**2 * ((1+2*u)*offset[j] + u*duration[j]*slope[j])
            ref = min(max(q[j]+correction, PLAN_LOW[j]), PLAN_HIGH[j])
            next_reference[j] = ref
            # Follow reference increments exactly when unconstrained. Recover
            # any lag left by a previous saturated step with a 100 ms time constant.
            desired = (ref-reference[j])/dt + (reference[j]-pos[j])*10.
        ahead = max(0., PLAN_HIGH[j] - max(pos[j], measured[j]))
        behind = max(0., min(pos[j], measured[j]) - PLAN_LOW[j])
        upper = np.sqrt((a*dt)**2 + 2*a*ahead) - a*dt
        lower = a*dt - np.sqrt((a*dt)**2 + 2*a*behind)
        desired = max(lower, min(desired, upper))
        speed = max(-max_vel, min(max_vel, max(vel[j]-dv, min(desired, vel[j]+dv))))
        # If starting within the margin, only permit motion back into range.
        output[j] = min(max(pos[j]+speed*dt, min(pos[j], PLAN_LOW[j])),
                        max(pos[j], PLAN_HIGH[j]))
        # Position saturation can shorten the step. Use the integration clock
        # even then, never the later SDK dispatch timestamp.
        effective_velocity[j] = (output[j]-pos[j])/dt
    return output, next_reference, effective_velocity


# Observed guard-to-SDK delays reached 43.821 us in the G1 trace.
_GUARD_DELAY_S = 45e-6


@njit(cache=True)
def _guard_send(candidate, previous, last_speed, planned, dt, delta_v, max_vel):
    """Intersect displacement bounds for dispatch now and at the delay budget."""
    late_dt = dt + _GUARD_DELAY_S
    for j in range(14):
        lo = max(-max_vel, last_speed[j]-delta_v)
        hi = min(max_vel, last_speed[j]+delta_v)
        # During braking a later send reduces the actual speed magnitude.
        # Both bounds are linear in time, so the endpoints cover every delay.
        lower = max(min(previous[j], PLAN_LOW[j]), previous[j]+max(lo*dt, lo*late_dt))
        upper = min(max(previous[j], PLAN_HIGH[j]), previous[j]+min(hi*dt, hi*late_dt))
        if lower > upper:
            raise RuntimeError("No feasible G1 arm command within motion limits")
        limited = min(upper, max(lower, candidate[j]))
        if limited != candidate[j]:
            # A real constraint changed this joint's command. Inherit the
            # constrained speed only for that joint, using the guard's own dt.
            candidate[j] = limited
            planned[j] = (limited-previous[j])/dt


class LocalSmooth:
    def __init__(self):
        z = np.zeros(14)
        self._empty = np.empty(0)
        _step(z, z, z, z, z, z, np.ones(14), z, 0., .00375, .00375, 3., 10., self._empty)
        _guard_send(z, z, z, z, .00375, .0375, 3.)
        self.reset()

    def reset(self):
        self.position = self.velocity = self.stamp = self.chunk = None
        self._pending_velocity = None
        self.dispatched_velocity = None

    def preview(self, target, target_velocity, feedback, now_ns, chunk, period,
                max_vel=3., max_acc=10., window=.060, gains=None, target_acc=None):
        """Return a candidate; commit only after move_arm returns successfully."""
        self._pending_velocity = None
        q = np.ascontiguousarray(target, dtype=float)
        v = np.ascontiguousarray(target_velocity, dtype=float)
        measured = np.ascontiguousarray(feedback, dtype=float)
        if any(x.shape != (14,) or not np.isfinite(x).all() for x in (q, v, measured)):
            raise ValueError('Expected 14 finite G1 joint values')
        if not all(np.isfinite(x) and x > 0 for x in (period, max_vel, max_acc, window)):
            raise ValueError('Invalid G1 motion limits')
        if gains is not None:
            kp, kd, kfv, kfa = gains
            target_acc = np.asarray(target_acc, dtype=float)
            if target_acc.shape != (14,) or not np.isfinite(target_acc).all() or not np.isfinite(gains).all():
                raise ValueError("Invalid G1 PD inputs")
        if self.position is None:
            check_arm_command(measured)
            return measured.copy()
        dt = (now_ns - self.stamp) * 1e-9
        if dt <= 0 or dt > .1:
            raise RuntimeError('Invalid or stale SDK command interval')
        pos, vel = self.position, self.velocity
        if gains is not None:
            # Full trajectory PD, integrated once from the last successful send.
            # Use PCHIP derivatives, never differentiate across chunk boundaries.
            acc = kp*(q-pos) - kd*vel + kfv*v + kfa*target_acc
            desired = vel + dt*acc
            result, _, self._pending_velocity = _step(q, measured, pos, vel, self._empty, self._empty,
                              self._empty, self._empty, 0., dt, self.interval,
                              float(max_vel), float(max_acc), desired)
            self.chunk = None
            return result
        if chunk != self.chunk:
            # The incoming sample is the first future target. Extrapolate back
            # one grid step to match the outgoing command and slope at t=0.
            self.origin = self.stamp
            self.offset = pos - (q - v * period)
            self.slope = vel - v
            self.duration = np.maximum(window, np.maximum(
                np.sqrt(6 * abs(self.offset) / max_acc), 4 * abs(self.slope) / max_acc))
            self.reference = pos
            self.chunk = chunk

        result, self.reference, self._pending_velocity = _step(
            q, measured, pos, vel, self.offset, self.slope, self.duration, self.reference,
            (now_ns-self.origin)*1e-9, dt, self.interval, float(max_vel), float(max_acc), self._empty)
        return result

    def guard_send(self, candidate, guard_ns, max_vel, max_acc):
        """Check actual command spacing independently of the PD integrator."""
        if self.position is None:
            return
        dt = (guard_ns-self.stamp)*1e-9
        if dt <= 0 or dt > .1:
            raise RuntimeError("Stale G1 command before SDK dispatch")
        # Reserve 5% for timing jitter between the final guard and SDK invocation.
        delta_v = .95*float(max_acc)*min(dt, self.interval)
        _guard_send(candidate, self.position, self.dispatched_velocity,
                    self._pending_velocity, dt, delta_v, float(max_vel))

    def commit(self, position, stamp_ns, period):
        """Commit the constrained plan on SDK success, keeping send telemetry separate."""
        if self.position is None:
            self.velocity = np.zeros(14)
            self.dispatched_velocity = np.zeros(14)
            self.interval = period
        else:
            if self._pending_velocity is None or stamp_ns <= self.stamp:
                raise RuntimeError('Expected a fresh motion preview and increasing SDK timestamp')
            self.interval = (stamp_ns - self.stamp) * 1e-9
            self.dispatched_velocity = (position-self.position)/self.interval
            self.velocity = self._pending_velocity
        self._pending_velocity = None
        self.position, self.stamp = position.copy(), stamp_ns
