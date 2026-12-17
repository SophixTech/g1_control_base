"""Unprivileged, read-only HAL tail and optional Cosine telemetry subscriber."""
import os
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path

from g1_recorder import Recorder
from orin_sources import capture_config, journal_watch, process_watch, tail_files

stop = threading.Event()


def subscribe(folder):
    from cosine_bus.agibotdds_py3 import agibotdds
    from sensor_msgs_pb.msg.JointState_pb2 import JointState
    from genie_msgs_pb.msg.ArmState_pb2 import ArmState
    from genie_msgs_pb.msg.EndState_pb2 import EndState
    from genie_msgs_pb.msg.WholeBodyStatus_pb2 import WholeBodyStatus
    from genie_msgs_pb.msg.WaistState_pb2 import WaistState
    from genie_msgs_pb.msg.HeadState_pb2 import HeadState

    trace = Recorder(folder, 'orin', limit_mb=512)
    node = agibotdds.Node('g1_readonly_diagnostics')
    topics = {'/hal/arm_joint_state': JointState, '/hal/whole_body_status': WholeBodyStatus,
              '/hal/waist_state': WaistState, '/hal/neck_state': HeadState,
              '/wbc/arm_command': JointState, '/wbc/waist_command': JointState,
              '/wbc/head_command': JointState}
    for side in ('left', 'right'):
        topics['/hal/'+side+'_arm_data'] = ArmState
        topics['/hal/'+side+'_ee_data'] = EndState
        topics['/wbc/'+side+'_ee_command'] = JointState
    handles = []
    seen = set()

    def callback(key):
        def receive(message):
            seen.add(key)
            trace.message(key, message)
        return receive

    for topic, cls in topics.items():
        try:
            handles.append(node.create_subscriber(topic, cls, agibotdds.qos(depth=10),
                                                  callback(topic.split('/')[-1])))
        except Exception as exc:
            trace.record('capture_error', topic=topic, error=str(exc))
    while not stop.wait(2):
        (folder/'topics.txt').write_text(' '.join(sorted(seen)) or 'waiting for telemetry')
        if trace.error:
            break
    trace.close()
    # Avoid hanging in vendor DDS teardown after the writer has flushed.
    os._exit(0)


def clock_watch(trace):
    # Query the service in a separate thread, never in the message callbacks.
    while not stop.is_set():
        try:
            result = subprocess.run(['timedatectl','timesync-status'], capture_output=True,
                                    timeout=4, text=True)
            trace.record('clock_status', query_ok=result.returncode == 0,
                         timesync=(result.stdout or result.stderr)[:1200], load=os.getloadavg())
        except (OSError, subprocess.TimeoutExpired) as exc:
            trace.record('clock_status', error=str(exc))
        stop.wait(30)


def main():
    for sig in (signal.SIGTERM, signal.SIGINT):
        signal.signal(sig, lambda *_: stop.set())
    if len(sys.argv) > 1:
        subscribe(Path(sys.argv[1]))
        return
    folder = Path.home()/'.local/state/g1-diagnostics'/('run-'+str(time.time_ns()))
    trace = Recorder(folder, 'hal', limit_mb=512)
    capture_config(trace, folder)
    for observer in (journal_watch, process_watch):
        threading.Thread(target=observer, args=(trace, folder, stop), daemon=True).start()
    threading.Thread(target=clock_watch, args=(trace,), daemon=True).start()
    env = os.environ.copy()
    env.update(LOCATOR_IP='10.42.0.101', AORTA_DISCOVERY_URI='http://10.42.0.101:2379',
               AORTA_DISCOVERY_MODE='1', AORTA_IP_MASK='10.42.0.0/24', USE_PTP_CLOCK='OFF')
    # Keep the HAL reader alive even on firmware without Python DDS bindings.
    with (folder/'dds-start.log').open('w') as out:
        child = subprocess.Popen([sys.executable, __file__, str(folder)], env=env,
                                 stdout=subprocess.DEVNULL, stderr=out)
    def monitor_dds():
        code = child.wait()
        if not stop.is_set():
            trace.record('capture_error', source='dds', error=f'subscriber exited {code}')
            (folder/'topics.txt').write_text(f'subscriber exited {code}')
    threading.Thread(target=monitor_dds, daemon=True).start()
    try:
        tail_files(trace, folder, stop)
    finally:
        stop.set()
        if child.poll() is None:
            child.terminate()
            try:
                child.wait(timeout=4)
            except subprocess.TimeoutExpired:
                child.kill()
        trace.close()


if __name__ == '__main__':
    main()
