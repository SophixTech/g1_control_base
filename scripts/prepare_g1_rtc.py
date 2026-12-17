"""Build causal RTC prefixes from the A replay archive without importing the SDK."""
import argparse
from collections import Counter, deque
import json
from pathlib import Path

import numpy as np
from client.core.g1_rtc_prefix import Latency, build_prefix
from client.core.g1_rtc_archive import CAMERAS


def records(root, stream, legacy=False):
    folder = root if legacy else root/'rtc'
    pattern = ('g1-' if legacy else 'rtc-') + stream + '-*'
    for path in sorted(folder.glob(pattern)):
        if path.suffix not in ('.rtc', '.part', '.jsonl'):
            continue
        with path.open('rb') as f:
            for line in f:
                if not line.endswith(b'\n') and path.suffix == '.part':
                    break
                if legacy and not line.startswith((b'{"event":"request"', b'{"event":"model_chunk"',
                                                   b'{"event":"sdk_command"', b'{"event":"arm_check"')):
                    continue
                yield json.loads(line)


def prepare(root, legacy=False):
    # Keep only small, non-image fields in memory.
    plans, requests, first = {}, {}, {}
    for r in records(root, 'client', legacy):
        if r['event'] == 'model_chunk':
            plans[r['chunk_id']] = r
        elif r['event'] == 'request':
            images = r.pop('cameras', {})
            if legacy or (all(images.get(k) for k in CAMERAS) and len(r.get('language', [])) == 1):
                requests[r['chunk_id']] = r
    arms, grips, checks = [], [], []
    for r in records(root, 'robot', legacy):
        if r['event'] == 'arm_check' and r.get('position') is not None:
            checks.append(r)
        if r['event'] != 'sdk_command' or r.get('source') != 'policy':
            continue
        if r['channel'] == 'arm':
            first.setdefault(r['chunk_id'], r)
            arms.append(r)
        elif r['channel'] == 'gripper':
            grips.append(r)
    latency = Latency()
    histories = [deque(), deque(), deque()]
    streams = [iter(arms), iter(grips), iter(checks)]
    heads = [next(s, None) for s in streams]
    pending = iter(first.values())
    event = next(pending, None)
    previous = None
    for cid, plan in plans.items():
        now = plan['request_ns']
        while event and event['send_end_ns'] <= now:
            latency.add((event['send_start_ns'] - event['request_ns'])*1e-9)
            event = next(pending, None)
        for j, history in enumerate(histories):
            while heads[j] and heads[j].get('send_end_ns', heads[j]['mono_ns']) <= now:
                history.append(heads[j])
                heads[j] = next(streams[j], None)
            while history and now-history[0]['mono_ns'] > 300_000_000:
                history.popleft()
        a, g, f = histories
        prior, previous = previous, plan
        if (cid not in first or cid not in requests or not prior or not a or not f
                or now-f[-1]['mono_ns'] > 25_000_000 or not a[-1].get('local_join')
                or prior['chunk_id'] not in first or now-prior['mono_ns'] > 100_000_000):
            continue
        prefix = build_prefix(plan['observation_pc_s'], now*1e-9, latency.seconds,
                              list(a), list(g), f[-1]['position'], prior)
        if prefix is None:
            continue
        start = first[cid]
        yield dict(chunk_id=cid, prefix=prefix.tolist(), latency=latency.seconds,
                   actual_latency=(start['send_start_ns']-now)*1e-9,
                   old=prior['actions'], old_time=prior['observation_pc_s'],
                   old_index=first[prior['chunk_id']]['planned_offset_s'],
                   switch=start['planned_offset_s'], frame=plan['raw_period_s'],
                   model=plan['model_path'], observation=plan['observation_pc_s'])


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('run', type=Path)
    parser.add_argument('--legacy-check', action='store_true', help='Timing-only test without camera inputs')
    args = parser.parse_args()
    pairs = list(prepare(args.run, args.legacy_check))
    if not pairs:
        raise SystemExit('No complete, synchronized Smooth A samples')
    print('Pairs', len(pairs), 'prefix frames', Counter(len(p['prefix']) for p in pairs))
    print('Latency MAE ms', np.mean([abs(p['latency']-p['actual_latency']) for p in pairs])*1000,
          'fixed 160 ms MAE', np.mean([abs(.16-p['actual_latency']) for p in pairs])*1000)
    if not args.legacy_check:
        (args.run/'rtc-prefixes.jsonl').write_text(''.join(json.dumps(p)+'\n' for p in pairs))
