"""Read-only service observations, independent of the control process and DDS."""
import json
import os
from pathlib import Path
import re
import subprocess
import time

ALERT = re.compile(r'collision|碰撞|急停|保护|overcurrent|overload|over.?speed|reject|'
                   r'protect|brake|estop|限位|fault code|掉使能|command.*fail', re.I)


def emit_line(trace, source, line, **fields):
    # Keep recurring VR heartbeats as evidence without marking every segment.
    if 'VR response timeout' in line:
        event = 'vr_timeout'
    elif ALERT.search(line) or fields.get('priority') in ('0','1','2','3'):
        event = 'controller_alert'
    elif line.startswith(('E','F')) or source.endswith('.ERROR'):
        event = 'hal_error'
    else:
        event = 'hal_log' if source.startswith('hal.') else 'service_log'
    trace.record(event, source=source, line=line[:8192], **fields)


def tail_files(trace, folder, stop, root=Path('/data/logs')):
    files = {}
    paths = [root/(s+'.'+level) for s in ('hal','fault_manager')
             for level in ('INFO','WARNING','ERROR')]
    status = {}
    last = {}
    last_health = 0
    try:
        while not stop.wait(.2):
            for path in paths:
                name = path.name
                try:
                    st = path.stat()
                    handle = files.get(name)
                    if (not handle or os.fstat(handle.fileno()).st_ino != st.st_ino
                            or handle.tell() > st.st_size):
                        if handle:
                            handle.close()
                            del files[name]
                        handle = files[name] = path.open('rb')
                        if name not in status or (name not in last and st.st_size > 1024**2):
                            handle.seek(0, 2)
                        trace.record('hal_open', source=name, file=path.resolve().name)
                    for _ in range(500):
                        raw = handle.readline(8192)
                        if not raw:
                            break
                        last[name] = time.time_ns()
                        emit_line(trace, name, raw.decode(errors='replace').rstrip())
                    status[name] = 'watching'
                except OSError as exc:
                    if status.get(name) != str(exc):
                        trace.record('source_unavailable', source=name, error=str(exc))
                    status[name] = str(exc)
            if time.monotonic()-last_health >= 2:
                last_health = time.monotonic()
                (folder/'hal.txt').write_text(json.dumps(dict(files=status, last_line_ns=last)))
            if trace.error:
                raise RuntimeError(trace.error)
    finally:
        for handle in files.values():
            handle.close()


def journal_watch(trace, folder, stop):
    # A separate process reads only these two program names. Resume with a cursor on retry.
    cursor = None
    last = 0
    status = folder/'journal.txt'
    while not stop.is_set():
        args = ['journalctl','--no-pager','-f','-o','json','_COMM=fault_manager','_COMM=hal']
        args += ['--after-cursor='+cursor] if cursor else ['-n','0']
        try:
            with subprocess.Popen(args, stdout=subprocess.PIPE, stderr=subprocess.STDOUT) as proc:
                try:
                    status.write_text('following hal + fault_manager, awaiting messages')
                    for raw in proc.stdout:
                        if stop.is_set():
                            break
                        try:
                            entry = json.loads(raw)
                        except ValueError:
                            trace.record('journal_notice', line=raw[:400].decode(errors='replace'))
                            continue
                        cursor = entry.get('__CURSOR')
                        name = entry.get('_COMM')
                        if name not in ('hal','fault_manager'):
                            continue
                        msg = entry.get('MESSAGE','')
                        if isinstance(msg, list):
                            msg = bytes(msg).decode(errors='replace')
                        emit_line(trace,'journal/'+name,str(msg), priority=str(entry.get('PRIORITY')),
                                  service_pid=entry.get('_PID'), journal_us=entry.get('__REALTIME_TIMESTAMP'),
                                  journal_mono_us=entry.get('__MONOTONIC_TIMESTAMP'))
                        if time.monotonic()-last > 2:
                            last = time.monotonic()
                            status.write_text(f'following hal + fault_manager, last={name} {time.time_ns()}')
                finally:
                    if proc.poll() is None:
                        proc.terminate()
                reason = 'journalctl exited'
        except OSError as exc:
            reason = str(exc)
        if not stop.is_set():
            status.write_text(reason)
            trace.record('source_unavailable', source='journal',error=reason)
            stop.wait(5)


def process_watch(trace, folder, stop):
    base = Path('/proc')
    names = ('hal','fault_manager','teleop_main_nod')
    seen = {}
    scan = 0
    previous = None
    while not stop.is_set():
        if time.monotonic() >= scan:
            scan = time.monotonic()+10
            seen = {}
            for path in base.glob('[0-9]*/comm'):
                try:
                    name = path.read_text().strip()
                    if name in names:
                        seen[path.parent] = name
                except OSError:
                    pass
        info = {}
        for path,name in seen.items():
            try:
                data = (path/'stat').read_text().rsplit(')',1)[1].split()
                info[path.name] = dict(name=name,state=data[0],cpu_ticks=int(data[11])+int(data[12]),
                                       threads=int(data[17]),start_ticks=int(data[19]),rss_pages=int(data[21]))
            except (OSError,IndexError,ValueError):
                scan = 0
        ids = sorted((p,v['name'],v['start_ticks']) for p,v in info.items())
        if ids != previous:
            trace.record('process_change', previous=previous, processes=info)
            (folder/'processes.txt').write_text(json.dumps(info))
            previous = ids
        trace.record('process_sample', processes=info, load=os.getloadavg())
        stop.wait(1)


def capture_config(trace, folder, app=Path('/home/agi/app')):
    """Only extract driver identifiers and public message layouts, never whole configs."""
    lines = []
    path = app/'conf/hal/config.yaml'
    try:
        for line in path.read_text(errors='replace').splitlines():
            line = line.partition('#')[0]
            lines.extend(re.findall(r'\b(?:realman|jaka|ctek|oymotion|robotiq|skillhand|omnipicker)(?:_[a-z0-9]+)*(?:\.yaml)?\b',line,re.I))
    except OSError as exc:
        trace.record('source_unavailable',source=str(path),error=str(exc))
    text = ['config references (not proof of active driver): '+str(sorted(set(lines)))]
    for rel in ('arm/ArmState.msg','common/MotorState.msg','fault_manager/FimArm.msg',
                'fault_manager/FaultStatus.msg','fault_manager/PublicFaultMsg.msg'):
        try:
            text.append(rel+'\n'+(app/'share/genie_msgs'/rel).read_text(errors='replace')[:8192])
        except OSError as exc:
            text.append(str(exc))
    (folder/'interfaces.txt').write_text('\n'.join(text))
    trace.record('driver_config_references',names=sorted(set(lines)))
