"""Offline G1 PCHIP/Smooth counterfactual. No vendor SDK or command publisher."""
import argparse
import csv
from bisect import bisect_right
from pathlib import Path
import numpy as np
import orjson
from client.core.g1_local_smooth import LocalSmooth
from client.core.g1_limits import LOW, HIGH, limit_predictions
from client.core.inter_chunk_fuser import InterChunkFuser
from client.core.intra_chunk_smoother import IntraChunkSmoother
from conf.client_conf import get_client_config


def records(root, role, events):
    prefixes = tuple(b'{"event":"' + e.encode() + b'"' for e in events)
    for path in sorted(root.glob(f'g1-{role}-*.jsonl')):
        with path.open('rb') as stream:
            for line in stream:
                if line.startswith(prefixes):
                    yield orjson.loads(line)


def replay(root, first, last, output):
    cfg = get_client_config()
    cfg.inter_chunk.inter_chunk_mode = 'smooth_velocity'
    cfg.intra_chunk.intra_chunk_mode = 'pchip'
    cfg.inter_chunk.smooth_velocity.kf_vel = 2.5  # historical baseline
    smooth = InterChunkFuser(cfg.inter_chunk)
    fit = IntraChunkSmoother(cfg.intra_chunk)
    snapshots, times, sent = [], [], {}
    local = LocalSmooth()
    local_rows = []
    full = LocalSmooth()
    full_rows = []
    references, raw_refs, matched_rows = [], [], []
    feedback = None
    for r in records(root, 'robot', ['observation', 'arm_check', 'sdk_command']):
        if r['event'] == 'arm_check':
            feedback = r['position']
            continue
        if r['event'] == 'observation':
            times.append(r['mono_ns'])
            snapshots.append(np.array(r['state'][:14]))
        elif r['source'] == 'policy' and r['channel'] == 'arm':
            k = int(r['chunk_id'].split('-')[-1])
            if first <= k <= last:
                r['feedback'] = feedback
                sent.setdefault(k, []).append(r)
    assert all(x <= y for x, y in zip(times, times[1:]))
    chunks = {}
    for r in records(root, 'client', ['request','model_chunk','intra_chunk','inter_chunk']):
        k = int(r['chunk_id'].split('-')[-1])
        if first <= k <= last:
            chunks.setdefault(k, {})[r['event']] = r
    rows, errors, ages = [], [], []
    matched_cfg = get_client_config().inter_chunk
    matched_cfg.inter_chunk_mode = 'smooth_velocity'
    matched_cfg.smooth_velocity.kf_vel = matched_cfg.smooth_velocity.k_d
    matched_fuser = InterChunkFuser(matched_cfg)
    old = new = matched = recorded = None
    dt = .00375
    joints = list(range(14))
    for k in range(first, last+1):
        data = chunks[k]
        r = data['intra_chunk']
        z = data['inter_chunk']
        i = r['target_index']
        assert z['control'] and i == z['target_index']
        before = np.array(z['positions'])
        v = np.array(z['velocity'])[:, i]
        a = np.array(z['acceleration'])[:, i]
        pos = before[:, i] - v * dt
        vel = v - a * dt
        if recorded is None:
            states = [(pos, vel, a)] * 3
        else:
            # Recover exact old plan index from logged first integrated sample.
            err = np.max(abs(recorded[:14] - pos[:14, None]), axis=0)
            idx = int(err.argmin())
            assert err[idx] < 1e-8, (k, err[idx])
            states = [tuple(arr[:, idx] for arr in plan[:3]) for plan in (old, new, matched)]
        recorded = before
        m = np.array(data['model_chunk']['actions'])
        fbidx = bisect_right(times, r['mono_ns'])-1
        assert fbidx >= 0
        ages.append((r['mono_ns']-times[fbidx])/1e6)
        assert ages[-1] < 500
        plans = []
        for guarded, state in enumerate(states[:2]):
            raw = limit_predictions(m) if guarded else m
            t = np.arange(len(m))/30.
            q, dq, ddq, grid, _ = fit.process(t, raw.T, time_step=3.75,
                task_progress=t, joint_indices=joints, step_indices=[14,15])
            if not guarded:
                original = q
                matched = matched_fuser.process(q, dq, ddq, grid, i, *states[2],
                                                 joint_indices=joints, step_indices=[14,15])
            plan = smooth.process(q, dq, ddq, grid, i, *state, joint_indices=joints,
                step_indices=[14,15], arm_feedback=snapshots[fbidx] if guarded else None)
            plans.append(plan)
        old, new = plans
        for cmd in sent[k]:
            j = cmd['fitted_index']
            actual = np.array(cmd['positions'])
            # Old reader incremented the supplied first-future index before use.
            h = max(i, j-1)
            stamp = cmd['send_start_ns']
            references.append(q[:14,h])
            raw_refs.append(original[:14,j])
            matched_rows.append(matched[0][:14,j])
            candidate = local.preview(q[:14,h], dq[:14,h], cmd['feedback'], stamp, k, dt)
            local.commit(candidate, stamp, dt)
            local_rows.append(candidate)
            pd = full.preview(q[:14,h], dq[:14,h], cmd['feedback'], stamp, k, dt,
                              gains=(10., 4., 4., .3), target_acc=ddq[:14,h])
            full.commit(pd, stamp, dt)
            full_rows.append(pd)
            errors.append(abs(old[0][:14,j]-actual).max())
            rows.append([cmd['send_start_ns'],k,j,*actual,*new[0][:14,j],
                         *new[1][:14,j],*new[2][:14,j]])
    x = np.array(rows)
    print('commands',len(x),'max baseline error rad',max(errors),'max feedback age ms',max(ages))
    if max(errors) > 1e-5:
        raise ValueError('Baseline mismatch: check replay config and missing records')
    elapsed = (x[:,0]-x[0,0])*1e-9
    intervals = np.diff(elapsed)
    if not np.all(intervals > 0):
        raise ValueError("SDK send timestamps must increase")
    same = np.diff(x[:,1]) == 0
    step = np.diff(x[:,2])[same,None]*dt
    time_grid = np.arange(0,elapsed[-1],.25)
    metrics = []
    for name, q in [('logged', x[:,3:17]),('guarded',x[:,17:31]),('local',np.array(local_rows)),
                    ('full_pd',np.array(full_rows))]:
        vel = np.diff(q,axis=0)/intervals[:,None]
        acc = np.diff(vel,axis=0)/((intervals[1:]+intervals[:-1])/2)[:,None]
        bad = ((q<LOW)|(q>HIGH)).any(axis=1)
        coarse = np.stack([np.interp(time_grid,elapsed,col) for col in q.T])
        metric = dict(mode=name, commands=len(q), outside=int(bad.sum()),
                      j4_min_deg=np.degrees(q[:,3].min()),
                      mean_speed=abs(vel).mean(), p95_speed=np.percentile(abs(vel),95),
                      peak_speed=abs(vel).max(), peak_acc=abs(acc).max(),
                      p95_acc=np.percentile(abs(acc),95),
                      peak_join_acc=abs(acc[~same[1:]]).max(),
                      speed_excess=int((abs(vel)>3+1e-6).any(1).sum()),
                      acc_excess=int((abs(acc)>10+1e-6).any(1).sum()),
                      net_250ms=abs(np.diff(coarse,axis=1)).mean()/.25,
                      within_chunk=abs(np.diff(q,axis=0)[same]/step).mean())
        metrics.append(metric)
        print(name, {k:round(float(v),6) for k,v in metric.items() if k!='mode'})
    for label, points in [('raw PCHIP',raw_refs),('matched kf_vel=kd',matched_rows),
                          ('protected PCHIP, corrected index',references)]:
        print(label, 'within chunk',abs(np.diff(points,axis=0)[same]/step).mean())
    if output:
        with Path(output).with_suffix('.metrics.csv').open('w',newline='') as out:
            writer = csv.DictWriter(out,fieldnames=list(metrics[0]))
            writer.writeheader()
            writer.writerows(metrics)
        np.savetxt(output,np.column_stack((elapsed,x[:,1:3],np.degrees(x[:,[6,20]]),
                                           np.degrees(np.array(local_rows)[:,3]),np.degrees(np.array(full_rows)[:,3]))),
                   delimiter=',',header='elapsed_s,chunk,old_index,logged_left_J4_deg,guarded_left_J4_deg,local_left_J4_deg,full_pd_left_J4_deg',
                   comments='',fmt=['%.6f','%d','%d','%.6f','%.6f','%.6f','%.6f'])


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('root', type=Path)
    parser.add_argument('first', type=int)
    parser.add_argument('last', type=int)
    parser.add_argument('--output')
    replay(**vars(parser.parse_args()))
