"""Check continuity across SSH logins and inspect recent writer health without control traffic."""
import json
from pathlib import Path
import subprocess
import time

subprocess.run(['loginctl', 'show-user', 'agi', '-p', 'Linger'])
subprocess.run(['systemctl', '--user', 'show', 'g1-diagnostics.service', '-p', 'ActiveState',
                '-p', 'ActiveEnterTimestamp', '-p', 'NRestarts'])
root = Path.home()/'.local/state/g1-diagnostics'
runs = sorted(root.glob('run-*'), key=lambda d: d.stat().st_mtime_ns, reverse=True)
if not runs:
    raise SystemExit('No recording directories')
for d in runs[:3]:
    print(d.name, flush=True)
    for stream in ('hal', 'orin'):
        files = sorted(d.glob('g1-'+stream+'-*'),key=lambda f:f.stat().st_mtime_ns,reverse=True)
        if not files:
            print(stream, 'no data')
            continue
        print(stream, 'segments',len(files),'last write age (s)',round(time.time()-files[0].stat().st_mtime,2))
        latest = {}
        for f in reversed(files[:2]):
            try:
                with f.open('rb') as handle:
                    for line in handle:
                        if not any(k in line for k in (b'"health"',b'"stream_end"',b'"clock_status"')):
                            continue
                        try:
                            row=json.loads(line)
                        except ValueError:
                            continue
                        latest[row['event']]=row
            except FileNotFoundError:
                continue
        for event in latest.values():
            print(event['event'], {k:event[k] for k in ('missing','dropped','queued','error','timesync') if k in event})
for name in ('hal.txt','journal.txt','processes.txt','topics.txt','dds-start.log'):
    path=runs[0]/name
    if path.is_file():
        with path.open('rb') as f:
            f.seek(max(0,path.stat().st_size-1200))
            print(name, f.read().decode(errors='replace'))

# Inspect startup flags even when the first segment has rotated out of the latest two.
print('Service active now:', subprocess.run(['systemctl','--user','is-active','--quiet',
      'g1-diagnostics.service']).returncode == 0)
latest = {}
for f in sorted(runs[0].glob('g1-orin-*'), reverse=True):
    try:
        with f.open('rb') as handle:
            for line in handle:
                if not any(key in line for key in (b'"status_fault"',b'"status_change"',b'"arm_state_change_fault"',b'"capture_error"')):
                    continue
                try:
                    row = json.loads(line)
                except ValueError:
                    continue
                event = row.get('event')
                key = 'whole_body' if event in ('status_fault','status_change') else event
                if row.get('mono_ns',0) > latest.get(key,{}).get('mono_ns',0):
                    latest[key] = row
    except FileNotFoundError:
        continue
for row in latest.values():
    print('Last recorded event', json.dumps(row,ensure_ascii=False)[:1800])
