"""Build an experimental RTC prefix from submitted and planned actions."""

import math
import numpy as np


def build_rtc_prefix(observation_time, request_time, expected_latency_s,
                     raw_period_s, control_period_s, submitted, fitted, current_index,
                     max_steps=12):
    """Sample the old trajectory at new chunk times until the expected reply.

    `submitted` contains successful command submissions with monotonic PC times.
    Future samples come from the currently fitted trajectory and are projections,
    so this remains an experimental RTC estimate rather than measured execution.
    """
    if not (0 < raw_period_s and 0 < control_period_s and expected_latency_s > 0):
        raise ValueError('RTC timing periods and latency must be positive')
    if request_time < observation_time or request_time - observation_time > 1.0:
        return None
    count = min(max_steps, math.ceil((request_time + expected_latency_s - observation_time) / raw_period_s))
    if count <= 0 or fitted is None or current_index is None:
        return None
    fitted = np.asarray(fitted)
    if fitted.ndim != 2 or fitted.shape[0] != 16:
        return None
    history = sorted(((float(t), np.asarray(a, dtype=np.float32)) for t, a in submitted),
                     key=lambda pair: pair[0])
    result = []
    for i in range(count):
        target_time = observation_time + i * raw_period_s
        if target_time <= request_time:
            earlier = [a for t, a in history if t <= target_time]
            if not earlier:
                return None
            value = earlier[-1]
        else:
            column = current_index + round((target_time - request_time) / control_period_s)
            if column < 0 or column >= fitted.shape[1]:
                return None
            value = fitted[:, column]
        if value.shape != (16,) or not np.isfinite(value).all():
            return None
        result.append(value)
    return np.stack(result).astype(np.float32)
