#!/usr/bin/env python3
"""Stream PC segments or an Orin tar archive. No SDK, ROS or robot access."""
import argparse
from collections import Counter, defaultdict
from datetime import datetime
import json
from pathlib import Path
import tarfile
import time

try:
    from orjson import loads
except ImportError:
    from json import loads


def sources(path):
    if path.is_file() and path.suffix == '.tar':
        with tarfile.open(path, 'r|*') as archive:
            for member in archive:
                if member.isfile() and member.name.endswith('.jsonl'):
                    with archive.extractfile(member) as f:
                        yield member.name, f
    else:
        for segment in sorted(path.rglob('g1-*')) if path.is_dir() else [path]:
            if segment.suffix not in ('.part','.jsonl'):
                continue
            try:
                with segment.open('rb') as f:
                    yield str(segment), f
            except FileNotFoundError:
                continue


def summarize(path, start='', end=''):
    counts = Counter()
    loss = defaultdict(int)
    signals = defaultdict(list)
    incidents = []
    events = {'arm_stall_suspect','arm_state_change','arm_state_change_fault','command_idle','command_resumed',
              'process_change','controller_alert','source_unavailable','status_fault','control_error','motor_fault','tracking_suspect','hal_error',
              'topic_gap','topic_recovered','control_start','control_stop','reset_start',
              'reset_end','reset_error','resume_error','request_timeout','sdk_error',
              'inference_error','model_error','command_discard','manual_request',
              'inference_started','inference_stopped','capture_error','encode_error',
              'clock_step','feedback_clock_jump','held_trajectory','control_start_error','invalid_feedback'}
    for name, f in sources(path):
        for line in f:
            try:
                r = loads(line)
                t = r['wall_ns']/1e9
                dt = datetime.fromtimestamp(t).isoformat(timespec='milliseconds')
                if start and dt[11:19]<start or end and dt[11:19]>end:
                    continue
                evt = r['event']
                counts[r.get('topic',evt) if evt=='topic' else evt] += 1
                if evt in ('health','stream_end'):
                    key = (str(Path(name).parent), Path(name).name.split('-')[1])
                    loss[key] = max(loss[key],r.get('dropped',0))
                if evt in events:
                    detail = {k:r[k] for k in ('topic','reason','source','side','joint','target','observed',
                              'gap_ms','delta_ms','error','codes','flags','line','chunk_id','sides','commands','last_command_age_ms','state','processes') if k in r}
                    if len(incidents)<5000:
                        incidents.append((dt,evt,json.dumps(detail, ensure_ascii=False)))
                for k in ('elapsed_ms','queue_ms','model_ms'):
                    if k in r and len(signals[k]) < 200000:
                        signals[k].append(r[k])
            except (KeyError, ValueError, TypeError):
                counts['invalid_line'] += 1
    print('记录数量', dict(counts))
    print('各进程上报的丢失记录总数', sum(loss.values()))
    for key, values in signals.items():
        values.sort()
        print(key, 'median %.2f, p99 %.2f, max %.2f' %
              (values[len(values)//2],values[int(.99*len(values))],values[-1]))
    for item in sorted(incidents):
        print(*item)
    if len(incidents)>=5000:
        print('事件已截断，请使用 --start 和 --end 缩小范围。')


if __name__ == '__main__':
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('path',type=Path,nargs='?',default=Path('logs/g1_diagnostics'))
    parser.add_argument('--start',default='',help='HH:MM:SS')
    parser.add_argument('--end',default='',help='HH:MM:SS')
    parser.add_argument('--mark',action='store_true',help='Protect the current PC recording window')
    args=parser.parse_args()
    if not args.path.exists():
        parser.error('No recording at '+str(args.path))
    if args.mark:
        n=0
        for folder in args.path.glob('run-*'):
            if any(time.time()-p.stat().st_mtime < 15 for p in folder.glob('*.part')):
                (folder/'manual.trigger').write_text(str(time.monotonic_ns()))
                print('已标记',folder)
                n+=1
        if not n:
            parser.error('No active recording found')
    else:
        summarize(args.path,args.start,args.end)
