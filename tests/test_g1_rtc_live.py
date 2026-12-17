import logging
import multiprocessing as mp
import time
from types import SimpleNamespace as NS

import numpy as np
import pytest

from client.core.g1_rtc_live import LiveRTC, SdkHistory
from client.core.vla_client import VLAClient


def _publish(history):
    start = time.perf_counter_ns()
    history.arm(NS(stamp=start, position=np.arange(14), velocity=np.zeros(14)),
                np.ones(14),start-130000000)
    history.gripper(start,.3,.6)


def test_spawn_worker_history():
    ctx = mp.get_context('spawn')
    history = SdkHistory(ctx)
    worker = ctx.Process(target=_publish, args=(history,))
    worker.start()
    worker.join(10)
    assert worker.exitcode == 0
    # The IPC buffer survives the child. Read before applying the stale-data filter.
    rows = np.frombuffer(history.buffer).reshape(history.size,-1)
    assert history.count.value == 2
    np.testing.assert_equal(rows[0,3:17],np.arange(14))
    np.testing.assert_equal(rows[1,3:5],[.3,.6])
    history.clear()
    assert not len(history.snapshot()[1])


@pytest.mark.parametrize('accept',[True,False])
def test_live_client(accept,monkeypatch):
    history = SdkHistory(mp.get_context('spawn'))
    rtc = LiveRTC(history)
    client = VLAClient.__new__(VLAClient)
    client.logger = logging.getLogger('rtc-test')
    client.live_rtc = rtc
    client.is_control_thread_running = True
    client.observe_period = 1/30
    client.config = NS(language=NS(auto_mode=True))
    client._local_join_options = lambda: (.00375,3.,10.,.06,(10.,4.,4.,.3))
    client._request_id = 0
    client.joint_trace = None
    now = 5000000000
    monkeypatch.setattr(time,'perf_counter_ns',lambda:now)
    frame = dict(loc_timestamp=4.86,ref_timestamp=1,obs=dict(state=np.zeros(16),language=['x']))
    sent = {}
    def send(data,meta):
        sent.update(obs=data[-1]['obs'],meta=meta)
        return True
    def reply(timeout_ms):
        prefix = sent['obs'].get('rtc_known_actions')
        a = np.full((50,16),.2,np.float32)
        ext = {}
        if prefix is not None and accept:
            a[:len(prefix),:14] = prefix[:,:14]
            ext = dict(rtc_release='balanced',rtc_prefix=len(prefix),rtc_arm_only=True,rtc_reversals=[])
        return dict(meta=sent['meta'],data=dict(pred_action=a,ext=ext))
    client.vla_zmq = NS(sendMessage=send,recvMessage=reply)
    client._request_inference([frame])
    assert 'rtc_known_actions' not in sent['obs']
    for i in range(32):
        now = 5000000000 + i*4000000
        history.arm(NS(stamp=now,position=np.ones(14)*.1,velocity=np.zeros(14)),
                    np.ones(14)*.1,4870000000)
        if i%9 == 0:
            history.gripper(now,.3,.6)
    now = 5128000000
    rtc.remember(np.full((50,16),.2),4.98,1/30)
    frame['loc_timestamp']=5.115
    if not accept:
        with pytest.raises(RuntimeError,match='RTC response mismatch'):
            client._request_inference([frame])
        return
    client._request_inference([frame])
    assert rtc.applied==1 and rtc.fallback==1
    assert sent['obs']['rtc_cycle_s']==pytest.approx(.128)
    assert sent['obs']['rtc_release']=='balanced'
    prefix = sent['obs']['rtc_known_actions']
    assert prefix.shape==(5,16)
    np.testing.assert_allclose(prefix[0,:14],.1)
    np.testing.assert_allclose(prefix[0,14:],[0.,0.])
    assert prefix[-1,0]>.1
    assert 'rtc_known_actions' not in frame['obs']
    history.clear()
    client._request_inference([frame])
    assert 'rtc_known_actions' not in sent['obs']
