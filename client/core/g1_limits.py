"""G1 arm radians, left J1..J7 then right J1..J7 (threshold_parameters.yaml)."""
import numpy as np

LOW = np.deg2rad([-180, -120, -180, -105, -180, -100, -180,
                 -180, -120, -180, -85, -180, -100, -180])
HIGH = np.deg2rad([180, 120, 180, 85, 180, 100, 180,
                  180, 120, 180, 105, 180, 100, 180])
MARGIN = np.deg2rad(1.0)
PLAN_LOW, PLAN_HIGH = LOW + MARGIN, HIGH - MARGIN


def g1_model_state(raw_state):
    """Convert G1 raw gripper feedback to the 0..1 training scale, once per request."""
    state = np.array(raw_state, dtype=np.float32, copy=True)
    if state.ndim != 1 or state.size < 16:
        raise ValueError("Expected G1 arm[14] and gripper[2] observations")
    grip = state[14:16]
    if not np.isfinite(grip).all():
        raise ValueError("Non-finite G1 gripper feedback")
    # Feedback units are 0..120 even when a nearly open reading is below 1.
    np.clip(grip / 120.0, 0.0, 1.0, out=grip)
    return state


def limit_predictions(actions):
    """Bound absolute model targets before fitting; leave gripper channels alone."""
    result = np.array(actions, dtype=np.float64, copy=True)
    if result.ndim != 2 or result.shape[1] < 14 or not np.isfinite(result).all():
        raise ValueError("Invalid G1 prediction")
    result[:, :14] = np.clip(result[:, :14], PLAN_LOW, PLAN_HIGH)
    return result


def check_arm_command(positions):
    """Reject invalid SDK commands, including manual/reset paths."""
    q = np.asarray(positions, dtype=float)
    if q.shape != (14,) or not np.isfinite(q).all():
        raise ValueError("G1 arm command requires 14 finite joint positions")
    bad = (q < LOW) | (q > HIGH)
    if bad.any():
        j = int(bad.argmax())
        raise ValueError(f"G1 {'left' if j < 7 else 'right'} J{j%7+1} "
                         f"{np.rad2deg(q[j]):.3f} deg outside "
                         f"[{np.rad2deg(LOW[j]):.1f}, {np.rad2deg(HIGH[j]):.1f}]")
