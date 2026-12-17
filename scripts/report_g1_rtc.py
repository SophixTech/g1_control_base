"""Paired conditional targets, not a simulation of new robot feedback."""
import argparse
import json
from pathlib import Path

import numpy as np
from scipy.interpolate import PchipInterpolator
from client.core.g1_limits import limit_predictions, LOW, HIGH


def report(run, results):
    pairs = {p['chunk_id']: p for p in map(json.loads, (run/'rtc-prefixes.jsonl').read_text().splitlines())}
    rows = list(map(json.loads, results.read_text().splitlines()))
    if not rows:
        raise ValueError('Missing predictions')
    print('paired chunks', len(rows))
    for label in ('normal', 'rtc'):
        metrics = []
        for row in rows:
            p = pairs[row['chunk_id']]
            h = p['frame']
            t = np.arange(len(p['old'])) * h
            old = PchipInterpolator(t, limit_predictions(p['old'])[:, :14])
            raw = np.asarray(row[label])[:, :14]
            new = PchipInterpolator(t, limit_predictions(raw)[:, :14])
            u = p['switch']
            v = u + p['observation'] - p['old_time']
            progress = old(v) - old(p['old_index'])
            correction = new(u) - old(v)
            post = max(u, len(p['prefix'])*h) + 2*h
            gap = new(post) - old(v+post-u)
            times = np.arange(u, u+.13, .00375)
            metrics.append((progress @ progress, correction @ progress, abs(correction).mean(),
                            abs(gap).mean(), np.mean(abs(new(u+.13)-new(u)))/.13,
                            np.max(abs(new(times, 1))), np.max(abs(new(times, 2))),
                            np.any((raw < LOW) | (raw > HIGH))))
        energy, dot, gap, post, speed, peak_v, peak_a, pos = np.array(metrics).T
        print(label, dict(progress=1+dot.sum()/energy.sum() if energy.sum() else None,
                          backward=int((dot<0).sum()), switch_deg=np.rad2deg(gap.mean()),
                          after_prefix_deg=np.rad2deg(post.mean()), net130ms_rad_s=speed.mean(),
                          chunks_v_gt3=int((peak_v>3).sum()), chunks_a_gt10=int((peak_a>10).sum()),
                          raw_position_violations_chunks=int(pos.sum())))


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('results', type=Path)
    args = parser.parse_args()
    report(args.results.parent, args.results)
