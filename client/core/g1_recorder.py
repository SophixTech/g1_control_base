"""Bounded diagnostic recorder shared by the PC and the read-only Orin agent.

No SDK imports. Control threads only enqueue immutable fields or array snapshots.
Disk I/O, JSON conversion, gap checks and retention run on a separate thread.
"""
from collections import deque
if __package__:
    from .g1_rtc_archive import ReplayArchive
else:
    from g1_rtc_archive import ReplayArchive
import base64
import json
import logging
import os
from pathlib import Path
import queue
import shutil
import threading
import time

try:
    import orjson
except ImportError:
    orjson = None

FAULTS = {'arm_stall_suspect', 'controller_alert', 'arm_state_change_fault','control_error', 'sdk_error', 'inference_error', 'request_timeout',
          'send_failed', 'feedback_stale', 'topic_gap', 'status_fault',
          'reset_error', 'resume_error', 'hal_error', 'manual_trigger',
          'motor_fault', 'model_error', 'invalid_feedback', 'control_start_error', 'tracking_suspect',
          'held_trajectory', 'clock_step', 'feedback_clock_jump', 'capture_error'}
FEEDBACK = ('arm_joint_state', 'left_arm_data', 'right_arm_data',
            'left_ee_data', 'right_ee_data', 'whole_body_status')


def _default(obj):
    if isinstance(obj, bytes):
        return base64.b64encode(obj).decode('ascii')
    if hasattr(obj, 'tolist'):
        return obj.tolist()
    return str(obj)


def encode(row):
    if orjson:
        return orjson.dumps(row, default=_default, option=orjson.OPT_SERIALIZE_NUMPY |
                             orjson.OPT_APPEND_NEWLINE)
    return (json.dumps(row, default=_default, allow_nan=False, separators=(',', ':')) + '\n').encode()


class Recorder:
    # Preserve the scalar fields used by the original single-joint instrumentation.
    joint = 0
    full = True

    def __init__(self, directory, stream, *, limit_mb=2048, interval=10, queue_size=4096):
        self.directory = str(directory)
        self.folder = Path(directory)
        self.folder.mkdir(mode=0o700, parents=True, exist_ok=True)
        self.archive = ReplayArchive(self.folder, stream)
        self.stream = stream
        self.limit = limit_mb * 1024**2
        self.interval = interval
        self._queue = queue.Queue(queue_size)
        self._closing = threading.Event()
        self.dropped = 0
        self.error = None
        self._last = {}
        self._missing = set()
        self._flags = {}
        self._motor_faults = {}
        self._stamps = {}
        self._target = None
        self._tracking = {}
        self._hold = None
        self._arm_states = {}
        self._window = deque()
        self._cmd_count = self._cmd_time = self._summary_time = 0
        self._cmd_gap = False
        self._stall_at = {}
        self._candidates = {}
        self._last_trigger = {}
        self._last_clock = None
        self._until = 0
        self._marker = self.folder / (stream + '.trigger')
        self._thread = threading.Thread(target=self._write, daemon=True, name='g1-log-' + stream)
        self._thread.start()
        self.record('stream_start', schema=3, pid=os.getpid(), stream=stream,
                    layout='left[0:7],right[7:14],grippers[14:16]', arm_units='rad')

    @property
    def status(self):
        return dict(directory=self.directory, stream=self.stream, dropped=self.dropped,
                    error=self.error, rtc_error=self.archive.error, queued=self._queue.qsize())

    def record(self, event, **fields):
        if self.error or (self._closing.is_set() and threading.current_thread() is not self._thread):
            return
        try:
            self._queue.put_nowait(dict(event=event, mono_ns=time.monotonic_ns(),
                                        wall_ns=time.time_ns(), **fields))
        except queue.Full:
            self.dropped += 1

    def message(self, topic, msg):
        """Snapshot vendor protobufs before callbacks return. Never retain a mutable message."""
        try:
            stamp = msg.header.stamp
            stamp_ns = int(stamp.sec)*10**9 + int(stamp.nanosec)
            fields = dict(topic=topic, device_stamp_ns=stamp_ns)
            if topic == 'whole_body_status':
                fields['flags'] = {f.name: getattr(msg, f.name) for f in msg.DESCRIPTOR.fields
                                   if f.name.endswith(('_error', '_estop', '_control'))}
            if topic == 'arm_joint_state' or topic.endswith('_command'):
                fields.update(position=list(msg.position), velocity=list(msg.velocity),
                              effort=list(msg.effort), names=list(msg.name))
            else:
                fields['protobuf'] = msg.DESCRIPTOR.full_name
                motors = getattr(msg, 'motor_states', getattr(msg, 'end_state', None))
                if motors is not None:
                    fields['motors'] = [dict(id=m.id, enable=m.enable, position=m.position,
                                             velocity=m.velocity, effort=m.effort, current=m.current,
                                             voltage=m.voltage, temperature=m.temperature,
                                             status=m.status, err_code=m.err_code) for m in motors]
                else:
                    fields['payload_b64'] = msg.SerializeToString()
                for k in ('system_error', 'arm_state', 'force_state', 'force_coordinate', 'controlled', 'type'):
                    if hasattr(msg, k):
                        fields[k] = getattr(msg, k)
                if topic.endswith('_ee_data'):
                    fields['position'] = [x.position for x in msg.end_state]
                if topic.endswith('_arm_data'):
                    fields['force'] = list(msg.force_data)
            self.record('topic', **fields)
        except Exception as exc:
            self.record('capture_error', topic=topic, error=str(exc))

    def _compare(self, row):
        # A diagnostic heuristic only. Never feeds back into execution.
        now = row['mono_ns']
        if row['event'] == 'command_submit':
            if not row.get('held_last'):
                self._hold = None
            elif not self._hold or self._hold[0] != row.get('chunk_id'):
                self._hold = (row.get('chunk_id'), now)
            elif now-self._hold[1] > 500_000_000:
                self.record('held_trajectory', chunk_id=self._hold[0])
                self._hold = None
        if ((row['event']=='sdk_command' and row.get('channel')=='arm') or
                row.get('topic')=='arm_command'):
            q = row.get('positions', row.get('position'))
            if q is not None and len(q)==14:
                if not self._target or now-self._target[0] > 200_000_000:
                    self._tracking.clear()
                self._target = (now, q, row.get('source','subscriber'))
        if row['event'] != 'topic' or row.get('topic') != 'arm_joint_state' or not self._target:
            return
        ts, desired, source = self._target
        actual = row['position']
        if len(actual)!=14 or not 0 <= now-ts <= 200_000_000:
            self._tracking.clear()
            return
        for side, i in (('left',0), ('right',7)):
            diff = [abs(a-b) for a,b in zip(desired[i:i+7],actual[i:i+7])]
            j = i + diff.index(max(diff))
            if max(diff) < 0.05:
                self._tracking.pop(side,None)
                continue
            prev = self._tracking.get(side)
            if not prev or prev[1]!=j or abs(actual[j]-prev[2]) > 0.002:
                self._tracking[side] = (now, j, actual[j])
            elif now-prev[0] > 500_000_000:
                self.record('tracking_suspect', side=side, joint=j, source=source,
                            observed=actual[j], target=desired[j], duration_ms=(now-prev[0])/1e6)
                self._tracking.pop(side,None)

    def _arm_observe(self, row):
        """Compare bus/SDK targets against measured positions on the writer thread."""
        topic = row.get('topic')
        now = row['mono_ns']
        if topic in ('left_arm_data', 'right_arm_data') and 'motors' in row:
            state = {k: row.get(k) for k in ('system_error', 'arm_state', 'force_state')}
            state['joints'] = [[m['id'], m['enable'], m['status'], m['err_code']]
                               for m in row['motors']]
            old = self._arm_states.get(topic)
            if state != old:
                self._arm_states[topic] = state
                fault = (state['system_error'] or state['force_state'] or state['arm_state'] not in (0,1,None)
                         or any(not j[1] or j[3] for j in state['joints']))
                self.record('arm_state_change_fault' if fault else 'arm_state_change',
                            topic=topic, previous=old, state=state,
                            sample_ns=now, device_stamp_ns=row.get('device_stamp_ns'))
        if topic == 'arm_command' or (row['event']=='sdk_command' and row.get('channel')=='arm'):
            self._cmd_count += 1
            if self._cmd_time and now-self._cmd_time > 50_000_000:
                self.record('command_resumed', gap_ms=(now-self._cmd_time)/1e6,
                            sample_ns=now, source=topic or 'sdk_command')
                self._window.clear()
            self._cmd_time = now
            self._cmd_gap = False
            return
        if topic != 'arm_joint_state' or not self._target or len(row['position']) != 14:
            return
        ts, goal, source = self._target
        if not 0 <= now-ts <= 50_000_000 or ts != self._cmd_time:
            self._window.clear()
            return
        if self._window and now-self._window[-1][0] < 10_000_000:
            return
        if self._window and now-self._window[-1][0] > 50_000_000:
            self._window.clear()
        self._window.append((now, goal, row['position'], self._cmd_count))
        while now-self._window[0][0] > 300_000_000:
            self._window.popleft()
        start, _, _, count = self._window[0]
        if now-start < 240_000_000 or now-self._summary_time < 50_000_000:
            return
        self._summary_time = now
        def spans(index):
            return [max(v)-min(v) for v in zip(*(s[index] for s in self._window))]
        target, actual = spans(1), spans(2)
        sides = {}
        for side, i in (('left',0), ('right',7)):
            sl = slice(i,i+7)
            errors = [abs(x-y) for x,y in zip(goal[sl],row['position'][sl])]
            sides[side] = dict(target_span_rad=max(target[sl]), actual_span_rad=max(actual[sl]),
                               error_rad=max(errors), joint_1based=1+errors.index(max(errors)))
        fields = dict(sample_ns=now, source=source, duration_ms=(now-start)/1e6,
                      commands=self._cmd_count-count, last_command_age_ms=(now-ts)/1e6, sides=sides)
        self.record('arm_window', **fields)
        for side, data in sides.items():
            # Logging heuristic only. This is not a controller fault code.
            if (data['actual_span_rad'] < .005 and data['target_span_rad'] > .015
                    and data['error_rad'] > .05 and fields['commands'] >= 5):
                previous, n = self._candidates.get(side, (0, 0))
                n = n+1 if now-previous < 100_000_000 else 1
                self._candidates[side] = (now, n)
                if n < 3 or now-self._stall_at.get(side, -10**12) <= 3_000_000_000:
                    continue
                self._stall_at[side] = now
                self.record('arm_stall_suspect', side=side, **fields)

    def _observe(self, row):
        clock = row['wall_ns']-row['mono_ns']
        if self._last_clock is not None and abs(clock-self._last_clock)>100_000_000:
            self.record('clock_step', delta_ms=(clock-self._last_clock)/1e6)
        self._last_clock = clock
        self._compare(row)
        if row['event'] in ('topic','sdk_command'):
            self._arm_observe(row)
        topic = row.get('topic')
        if 'motors' in row:
            codes = {str(m['id']): m['err_code'] for m in row['motors'] if m['err_code']}
            if row.get('system_error'):
                codes['system_error'] = row['system_error']
            if self._motor_faults.get(topic, {}) != codes:
                self.record('motor_fault' if codes else 'motor_recovered', topic=topic, codes=codes)
                self._motor_faults[topic] = codes
        if row['event'] != 'topic' or topic not in FEEDBACK:
            return
        now = row['mono_ns']
        stamp = row.get('device_stamp_ns')
        if stamp:
            previous = self._stamps.get(topic)
            if previous and (stamp < previous[0] or stamp == previous[0] and now-previous[1] > 500_000_000):
                self.record('feedback_clock_jump', topic=topic, stamp_ns=stamp, prev_stamp_ns=previous[0])
                previous = None
            if not previous or stamp != previous[0]:
                self._stamps[topic] = (stamp, now)
        prev = self._last.get(topic)
        self._last[topic] = now
        if topic in self._missing:
            self._missing.remove(topic)
            self.record('topic_recovered', topic=topic, gap_ms=(now-prev)/1e6)
        elif prev and now-prev > 500_000_000:
            self.record('topic_gap', topic=topic, gap_ms=(now-prev)/1e6)
        if topic == 'arm_joint_state' and len(row['position']) != 14:
            self.record('invalid_feedback', count=len(row['position']))
        if topic == 'whole_body_status':
            flags = row['flags']
            if flags != self._flags:
                fault = any(v for k,v in flags.items() if k.endswith(('_error','_estop')))
                lost = any(self._flags.get(k) and not v for k,v in flags.items() if k.endswith('_control'))
                self.record('status_fault' if fault or lost else 'status_change',
                            previous=self._flags, flags=flags)
                self._flags = flags

    def _check_gaps(self, now):
        if self._cmd_time and not self._cmd_gap and now-self._cmd_time > 200_000_000:
            self._cmd_gap = True
            self.record('command_idle', gap_ms=(now-self._cmd_time)/1e6)
        for topic, last in self._last.items():
            if now-last > 500_000_000 and topic not in self._missing:
                self._missing.add(topic)
                self.record('topic_gap', topic=topic, gap_ms=(now-last)/1e6)

    def _retain(self, now):
        # Only touch our own closed segments. Prefer removing non-incident data.
        paths = []
        for p in self.folder.parent.glob('run-*/g1-*'):
            if p.suffix not in ('.jsonl', '.part') or p.is_symlink():
                continue
            try:
                st = p.stat()
            except FileNotFoundError:
                continue
            if p.suffix == '.part' and time.time()-st.st_mtime < 3600:
                continue
            # Keep a rolling pre-event window even when old incidents fill the quota.
            recent = time.time()-st.st_mtime <= 70
            paths.append((recent, '.keep.' in p.name, st.st_mtime_ns, p, st.st_size))
        total = sum(x[-1] for x in paths)
        for _, _, _, path, size in sorted(paths):
            if total <= self.limit:
                break
            try:
                path.unlink()
            except FileNotFoundError:
                pass
            total -= size
        if shutil.disk_usage(self.folder).free < 256*1024**2:
            raise OSError('Less than 256 MiB free, stopping diagnostics')

    def _protect(self, now):
        for marker in self.folder.glob('*.trigger'):
            try:
                trigger = int(marker.read_text())
            except (OSError, ValueError):
                continue
            if trigger + 30*10**9 <= self._until:
                continue
            self._until = trigger + 30*10**9
            for p in self.folder.glob(f'g1-{self.stream}-*.jsonl'):
                if '.keep.' not in p.name and int(p.stem.split('-')[-1]) >= trigger-70*10**9:
                    p.rename(p.with_suffix('.keep.jsonl'))

    def _write(self):
        handle = None
        last_check = last_flush = last_stats = 0
        try:
            while True:
                now = time.monotonic_ns()
                if handle is None or now-start >= self.interval*1e9 or handle.tell() >= 32*1024**2:
                    if handle:
                        self._protect(now)
                        handle.close()
                        path.rename(path.with_suffix('.keep.jsonl' if start <= self._until else '.jsonl'))
                        handle = None
                    self._retain(now)
                    start = now
                    path = self.folder / f'g1-{self.stream}-{start}.part'
                    handle = path.open('xb')
                if now-last_check >= 200_000_000:
                    self._check_gaps(now)
                    self._protect(now)
                    last_check = now
                if now-last_flush >= 250_000_000:
                    handle.flush()
                    last_flush = now
                if now-last_stats >= 5*10**9 and not self._closing.is_set():
                    self.record('health', **self.status, missing=sorted(self._missing),
                                seen=sorted(self._last))
                    last_stats = now
                try:
                    row = self._queue.get(timeout=0.1)
                except queue.Empty:
                    if self._closing.is_set():
                        break
                    continue
                try:
                    cameras = row.pop("_rtc_cameras", None)
                    self._observe(row)
                    payload = encode(row)
                except Exception as exc:
                    self.dropped += 1
                    payload = encode(dict(event='encode_error', error=str(exc), mono_ns=now,
                                          wall_ns=time.time_ns()))
                handle.write(payload)
                self.archive.write(row, payload, cameras, encode)
                kind = row['event']
                if kind in FAULTS and now-self._last_trigger.get(kind, -10**15) > 10*10**9:
                    self._last_trigger[kind] = now
                    self._marker.write_text(str(now))
                    self._protect(now)
                    handle.flush()
            handle.write(encode(dict(event='stream_end', mono_ns=time.monotonic_ns(),
                                     wall_ns=time.time_ns(), dropped=self.dropped)))
            self._protect(time.monotonic_ns())
            handle.close()
            path.rename(path.with_suffix('.keep.jsonl' if start <= self._until else '.jsonl'))
        except Exception as exc:
            self.error = str(exc)
            logging.getLogger(__name__).exception('G1 diagnostic writer stopped')
        finally:
            self.archive.finish()
            if handle:
                handle.close()

    def close(self):
        self._closing.set()
        self._thread.join(timeout=3)
