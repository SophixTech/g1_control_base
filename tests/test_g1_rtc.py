import base64
import json
from types import SimpleNamespace as NS

import cv2
import numpy as np

from client.core.g1_recorder import Recorder
from client.core.g1_rtc_archive import CAMERAS
from client.core.g1_rtc_prefix import Latency, build_prefix
from client.core.vla_client import VLAClient
from scripts.infer_g1_rtc import decode
from scripts.prepare_g1_rtc import records


def test_request_camera_roundtrip(tmp_path, monkeypatch):
    monkeypatch.setenv('G1_RTC_RECORD', '1')
    root = tmp_path/'run-a'
    c = VLAClient.__new__(VLAClient)
    c.config = NS(language=NS(auto_mode=True))
    c._request_id = 0
    c.joint_trace = Recorder(root, 'client')
    meta = {}
    c.vla_zmq = NS(sendMessage=lambda data, **kw: meta.update(kw['meta']) or True,
                   recvMessage=lambda timeout_ms: dict(meta=meta, data={}))
    obs = dict(state=np.arange(16, dtype=np.float32), language=['demo'])
    for i, key in enumerate(CAMERAS):
        img = np.full((16, 32, 3), (50*i, 15, 100), dtype=np.uint8)
        obs[key] = memoryview(cv2.imencode('.jpg', img)[1])
    c._request_inference([dict(obs=obs, ref_timestamp=123, loc_timestamp=1.5)])
    c.joint_trace.close()
    assert not c.joint_trace.archive.error
    row = next(records(root, 'client'))
    assert row['chunk_id'] == meta['request_id']
    restored = decode(row)
    assert restored['ref_timestamp'] == 123 and restored['loc_timestamp'] == 1.5
    assert restored['obs']['language'] == ['demo']
    np.testing.assert_array_equal(restored['obs']['state'], obs['state'])
    for key in CAMERAS:
        assert base64.b64decode(row['cameras'][key]) == bytes(obs[key])
        expected = cv2.imdecode(np.frombuffer(obs[key], np.uint8), cv2.IMREAD_COLOR)
        np.testing.assert_array_equal(restored['obs'][key], expected[:,:,::-1])
    assert 'cameras' not in next(root.glob('g1-*.jsonl')).read_text()


def test_sdk_history_and_guarded_forecast():
    latency = Latency()
    assert latency.seconds == .16
    for t in [.13, .13, .34, 1.]:
        latency.add(t)
    assert latency.seconds == .13
    def sample(ms):
        return dict(send_start_ns=ms*10**6, send_end_ns=ms*10**6+1, positions=[0.1]*14,
                    local_join=(3,.00375,3.,10.,.06,[10.,4.,4.,.3]))
    arms = [sample(i) for i in range(950, 1000, 4)]
    grips = [dict(sample(950), positions=[.5, .1], input_target=.3)]
    plan = dict(mono_ns=990000000, raw_period_s=1/30, observation_pc_s=.86,
                actions=np.full((50,16), .8))
    p = build_prefix(.99, 1., latency.seconds, arms, grips, [.1]*14, plan)
    assert p.shape == (5,16)
    np.testing.assert_allclose(p[0,:14], .1)
    np.testing.assert_allclose(p[:,15], .3)
    assert .1 < p[-1,0] < .2
    assert build_prefix(.99,1.,.13,arms,[],[.1]*14,plan) is None
    arm_only = build_prefix(.99,1.,.13,arms,[],[.1]*14,plan,arm_only=True)
    np.testing.assert_array_equal(arm_only[:,:14],p[:,:14])
    assert not arm_only[:,14:].any()
    assert build_prefix(.99,1.,.13,arms,grips,[.1]*14,dict(plan,mono_ns=1000000001)) is None


def test_no_camera_when_disabled(tmp_path, monkeypatch):
    monkeypatch.setenv('G1_RTC_RECORD','0')
    rec = Recorder(tmp_path, 'client')
    rec.record('request', _rtc_cameras={'cam.head': b'private'})
    rec.close()
    assert not (tmp_path/'rtc').exists()
    assert 'cam.head' not in next(tmp_path.glob('g1-*.jsonl')).read_text()
