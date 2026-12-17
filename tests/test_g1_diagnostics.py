"""Offline tests, no robot, network, camera or model initialization."""
import json
import logging
import time
from types import SimpleNamespace as NS

import numpy as np
import pytest

from client.core.g1_recorder import Recorder
from client.core.inter_chunk_fuser import InterChunkFuser
from client.core.intra_chunk_smoother import IntraChunkSmoother
from client.core.realtime_data_manager import RealtimeDataManager
from client.core.vla_client import VLAClient
from conf.client_conf import get_client_config


def rows(folder):
    return [json.loads(line) for path in sorted(folder.glob('*.jsonl'))
            for line in path.read_text().splitlines()]


@pytest.mark.parametrize('mode', ['bezier', 'smooth_velocity'])
def test_two_chunks(tmp_path, mode):
    c = VLAClient.__new__(VLAClient)
    c.config = cfg = get_client_config()
    cfg.intra_chunk.intra_chunk_mode = 'pchip'
    cfg.inter_chunk.inter_chunk_mode = mode
    cfg.language.auto_mode = True
    cfg.vision.history_frame = False
    c.logger = logging.getLogger('test')
    c._request_id = 0
    c.is_inference_thread_running = c.is_control_thread_running = True
    c.robot = NS(_robot_type='agibot_g1', get_joint_indices=lambda: list(range(14)), get_step_indices=lambda: [14, 15])
    c.observe_period = 1/30
    c.joint_trace = Recorder(tmp_path/'run-a', 'client')
    c.intra_chunk_smoother = IntraChunkSmoother(cfg.intra_chunk)
    c.inter_chunk_fuser = InterChunkFuser(cfg.inter_chunk)
    c.realtime_data_manager = r = RealtimeDataManager(cfg.rdm)
    for _ in range(5):
        r.add_observe_data({})
    c.task_language_manager = NS(confirm_advance_subtask=lambda **kw: None)
    action = np.linspace(0, 0.1, 50*16).reshape(50, 16)
    meta = {}
    def reply(timeout_ms):
        return dict(meta=meta.copy(), data=dict(type='vla_action', pred_action=action.copy(),
                    ref_timestamp=time.time_ns(), loc_timestamp=time.perf_counter()))
    c.vla_zmq = NS(status={}, sendMessage=lambda data, **kw: meta.update(kw['meta']) or True,
                   recvMessage=reply)
    for fn in (c._inference_first, c._inference_step):
        r.add_observe_data(dict(obs=dict(language=['demo'], state=np.zeros(16))))
        fn()
        sample, context = r.get_action_fitted(with_trace=True)
        assert context['chunk_id'] == meta['request_id']
        assert context['remaining'] > 0
        if mode == 'smooth_velocity':
            assert context['local_join'][1:] == (.00375, 3., 10., .060, (10., 4., 4., .3))
        assert len(sample[0]) == 16
    c.joint_trace.close()
    records = rows(tmp_path/'run-a')
    for name in ['request', 'response', 'model_chunk', 'intra_chunk', 'inter_chunk']:
        events = [r for r in records if r['event'] == name]
        assert len(events) == 2
        assert events[1]['chunk_id'] == meta['request_id']
    assert len(events[1]['positions']) == 16
    assert not c.joint_trace.error and not c.joint_trace.dropped


def test_gap_and_rotation(tmp_path):
    d = tmp_path/'run-b'
    t = Recorder(d, 'robot', interval=.25)
    stamp = NS(sec=1, nanosec=3)
    msg = NS(header=NS(stamp=stamp), DESCRIPTOR=NS(full_name='ArmState'),
             SerializeToString=lambda: b'xyz', force_data=[1.0]*6)
    t.message('left_arm_data', msg)
    time.sleep(.95)
    t.message('left_arm_data', msg)
    time.sleep(.1)
    t.close()
    events = rows(d)
    assert {'topic_gap','topic_recovered'} <= {r['event'] for r in events}
    assert next(r for r in events if r['event']=='topic')['payload_b64'] == 'eHl6'
    assert len(list(d.glob('*.keep.jsonl'))) >= 2


def test_status_and_worker(tmp_path):
    d = tmp_path/'run-c'
    t = Recorder(d, 'robot')
    msg = NS(header=NS(stamp=NS(sec=1, nanosec=3)),
             DESCRIPTOR=NS(full_name='WholeBodyStatus', fields=[NS(name='left_arm_error')]),
             SerializeToString=lambda:b'x', left_arm_error=12)
    t.message('whole_body_status', msg)
    time.sleep(.15)
    t.close()
    assert any(r['event']=='status_fault' and r['flags']['left_arm_error']==12 for r in rows(d))
    assert list(d.glob('*.keep.jsonl'))


def test_server_trace(tmp_path, monkeypatch):
    from server.core.vla_server import VLAServer
    from concurrent.futures import Future
    s = VLAServer.__new__(VLAServer)
    import threading
    s.thread_lock = threading.Lock()
    s.avg_inference_time = 0.
    s.act_info = {}
    messages = []
    s.zmq_server = NS(sendMessage=lambda **kw: messages.append(kw) or True)
    s.diagnostics = Recorder(tmp_path/'run-s','server')
    f = Future()
    f.set_result(dict(pred_action=np.zeros((50,16))))
    now = time.perf_counter()
    s.inference_callback(f, 0, now-.12, {}, 'test', now-.14, now-.13, now-.12, [now-.1], True)
    s.diagnostics.close()
    assert abs(messages[0]['meta']['diagnostics']['queue_ms']-20)<.01
    assert any(r['event']=='model_done' for r in rows(tmp_path/'run-s'))


def test_stationary_left_with_moving_right(tmp_path):
    folder = tmp_path/'run-freeze'
    t = Recorder(folder, 'robot')
    for n in range(7):
        now = n*100_000_000
        t._compare(dict(event='sdk_command', channel='arm', mono_ns=now,
                        positions=[0.2]*7+[n*.01]*7, source='policy'))
        t._compare(dict(event='topic', topic='arm_joint_state', mono_ns=now,
                        position=[0]*7+[n*.01]*7))
    t.close()
    assert [r['side'] for r in rows(folder) if r['event']=='tracking_suspect'] == ['left']


def test_invalid_value_survives_and_disk_limit(tmp_path):
    other = tmp_path/'run-old'
    other.mkdir()
    keep = other/'g1-robot-123.keep.jsonl'
    keep.write_text('x')
    old = other/'g1-robot-234.jsonl'
    old.write_bytes(b'x'*(1024**2+100))
    d = tmp_path/'run-new'
    t = Recorder(d,'client',limit_mb=1)
    t.record('bad_sample', q=float('nan'))
    t.record('manual_trigger')
    t.close()
    assert keep.exists() and not old.exists()
    assert any(r['event']=='manual_trigger' for r in rows(d))


def test_motor_error_snapshot(tmp_path):
    folder = tmp_path/'run-motor'
    t = Recorder(folder, 'robot')
    motor = NS(id=3, enable=True, position=.1, velocity=.2, effort=0, current=1,
               voltage=24, temperature=34, status=1, err_code=9)
    msg = NS(header=NS(stamp=NS(sec=1,nanosec=0)), motor_states=[motor],
             system_error=0, DESCRIPTOR=NS(full_name='ArmState'), force_data=[0]*6)
    t.message('left_arm_data',msg)
    motor.err_code = 0
    t.message('left_arm_data',msg)
    time.sleep(.15)
    t.close()
    data = rows(folder)
    assert [r['codes'] for r in data if r['event']=='motor_fault'] == [{'3':9}]
    assert any(r['event']=='motor_recovered' for r in data)


def test_robot_adapter_with_fake_sdk(tmp_path,monkeypatch):
    import sys
    import threading
    import importlib
    import types
    # Load the actual adapter source with no vendor transport available.
    for key in ['a2d_sdk', 'a2d_sdk.robot','client.robots.agibot_g1.sdk_robot']:
        monkeypatch.setitem(sys.modules,key,types.ModuleType(key))
    sys.modules['a2d_sdk.robot'].CosineCamera = object
    sys.modules['client.robots.agibot_g1.sdk_robot'].Robot = object
    spec = importlib.util.spec_from_file_location('client.robots.agibot_g1.mock_test_adapter',
                                                'client/robots/agibot_g1/body_robot.py')
    m = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(m)
    body = m.RobotBody.__new__(m.RobotBody)
    arm_calls, grip_calls = [], []
    body.robot = NS(move_arm=arm_calls.append,move_gripper=grip_calls.append)
    body._joint_trace = None
    body._command_source = threading.local()
    d = tmp_path/'run-adapter'
    body.configure_joint_trace(d, 'all')
    with pytest.raises(ValueError, match='left J4'):
        body._send_arm_command(list(range(14)), {'command_id':2}, 'policy')
    assert not arm_calls
    valid = [i / 100 for i in range(14)]
    body._send_arm_command(valid, {'command_id':3}, 'policy')
    body._send_gripper_command([.1,.3], {'command_id':3}, 'policy')
    body._joint_trace.close()
    assert arm_calls == [valid] and grip_calls == [[.1,.3]]
    commands = [r for r in rows(d) if r['event']=='sdk_command']
    assert [r['positions'] for r in commands] == arm_calls + grip_calls
    assert [r['channel'] for r in commands] == ['arm','gripper']

    # Enable local motion with no tracing. The first target is real feedback;
    # a failed SDK call must not change the last successfully submitted position.
    from client.core.gripper_delay import GripperDelay
    body._joint_trace = None
    body._policy_control_ready = True
    body._local_smooth = m.LocalSmooth()
    body.config = {'gripper_freq': 9}
    body._gripper_delay = GripperDelay()
    body.gripper_count = 1
    body._check_live_status = lambda: np.zeros(14)
    motion = ((1, .00375, 3., 10., .06, (10., 4., 4., .3)), np.zeros(14), np.zeros(14))
    body.control_robot(np.ones(16), local_motion=motion)
    np.testing.assert_array_equal(arm_calls[-1],np.zeros(14))
    stamp = body._local_smooth.stamp
    def fail(_):
        raise RuntimeError('SDK failed')
    body.robot.move_arm = fail
    with pytest.raises(RuntimeError, match='SDK failed'):
        body.control_robot(np.ones(16), local_motion=motion)
    assert body._local_smooth.stamp == stamp


def test_command_then_joint_topic_gap(tmp_path):
    d = tmp_path/'run-gap'
    trace = Recorder(d, 'robot')
    trace.record('sdk_command', channel='arm', positions=[0.]*14)
    trace.record('topic', topic='arm_joint_state', position=[0.]*14)
    time.sleep(.85)
    trace.close()
    assert not trace.dropped
    assert any(r['event']=='topic_gap' for r in rows(d))
    assert list(d.glob('*.keep.jsonl'))


def test_arm_window_one_side(tmp_path):
    d = tmp_path/'run-stall'
    rec = Recorder(d,'orin')
    start = time.monotonic_ns()
    for n in range(70):
        now = start+n*10_000_000
        for topic,values in [('arm_command',[n*.002]*14),
                             ('arm_joint_state',[0.]*7+[n*.002]*7)]:
            rec._queue.put(dict(event='topic',topic=topic,position=values,
                                mono_ns=now,wall_ns=time.time_ns()))
    rec.close()
    alerts = [r for r in rows(d) if r['event']=='arm_stall_suspect']
    assert [r['side'] for r in alerts]==['left']
    assert alerts[0]['sides']['right']['error_rad']==0
    assert not rec.dropped and list(d.glob('*.keep.jsonl'))


def test_orin_sources(tmp_path):
    from scripts.g1_diagnostics.orin_sources import emit_line, tail_files
    import threading
    d = tmp_path/'run-files'
    rec = Recorder(d,'hal')
    stop = threading.Event()
    path = tmp_path/'hal.INFO'
    path.write_text('old\n')
    worker = threading.Thread(target=tail_files,args=(rec,d,stop,tmp_path),daemon=True)
    worker.start()
    try:
        for _ in range(50):
            if (d/'hal.txt').exists():
                break
            time.sleep(.02)
        with path.open('a') as f:
            f.write('unfiltered line\n')
        time.sleep(.35)
        path.rename(tmp_path/'old')
        path.write_text('E collision\n')
        time.sleep(.35)
        emit_line(rec,'journal/fault_manager','E VR response timeout',priority='3')
    finally:
        stop.set()
        worker.join(2)
        rec.close()
    assert [(r['event'],r['line']) for r in rows(d) if 'line' in r]==[
        ('hal_log','unfiltered line'),('controller_alert','E collision'),
        ('vr_timeout','E VR response timeout')]
