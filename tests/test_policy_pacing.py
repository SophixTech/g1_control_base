"""Policy timing tests with a virtual clock, no hardware or SDK."""
import queue
import threading
from types import SimpleNamespace

from client.robots import robot_proxy


def test_worker_paces_bursts_and_invalidates_paused_commands(monkeypatch):
    now = 100_000_000
    period = 3_750_000
    epoch = SimpleNamespace(value=1, get_lock=threading.Lock)
    commands = queue.Queue()
    worker = robot_proxy._RobotWorker("agibot_g1", None, None, None, None, None,
                                       commands, queue.Queue(), epoch, 4)
    calls = []
    waits = []
    def send(action):
        nonlocal now
        calls.append((action, now))
        body._policy_arm_start_ns = now
        if action == 1:
            # Worker resumes after a slow SDK call.
            now += 6_000_000
            commands.put((1, 2, None, 0, period))
        elif action == 2:
            commands.put((1, 3, None, 0, period))
        elif action == 4:
            commands.put((1, 5, None, 0, period))
        else:
            worker._control_stop.set()

    def wait(seconds):
        nonlocal now
        waits.append(seconds)
        assert len(waits) <= 2
        now += round(seconds * 1e9)
        if len(waits) == 1:
            commands.put((1, 4, None, 0, period))
        else:
            epoch.value += 1
        return False

    def discarded(context, reason):
        if reason == 'paused_or_reset':
            commands.put((2, 6, None, 0, period))
            commands.put((1, 7, None, 0, period))

    body = SimpleNamespace(control_robot=send)
    worker._robot = body
    monkeypatch.setattr(robot_proxy, 'time', SimpleNamespace(perf_counter_ns=lambda: now))
    monkeypatch.setattr(worker._control_stop, 'wait', wait)
    monkeypatch.setattr(worker, '_trace_discard', discarded)
    commands.put((1, 1, None, 0, period))
    worker._control_loop()
    assert calls == [(1, 100_000_000), (2, 106_000_000),
                     (4, 109_750_000), (6, 113_500_000)]


def test_g1_policy_period():
    proxy = robot_proxy.RobotProxy.__new__(robot_proxy.RobotProxy)
    proxy._robot_type = 'agibot_g1'
    proxy.set_policy_period_ms(3.75)
    assert proxy._policy_period_ns == 3_750_000
    proxy.set_policy_period_ms(5)
    assert proxy._policy_period_ns == 5_000_000
