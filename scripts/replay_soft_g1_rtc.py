"""Replay the paired hard and soft sampler outputs using recorded Smooth A timing.

PYTHONPATH=. .venv/bin/python scripts/replay_soft_g1_rtc.py <run>
The raw field is the output before the velocity join. Always recompute that
join so its window can be evaluated without changing model noise or sampling.
"""
import argparse
import csv
from collections import Counter
from itertools import groupby
from pathlib import Path

import numpy as np
import orjson
from scipy.interpolate import PchipInterpolator

from client.core.g1_limits import LOW, HIGH, limit_predictions
from client.core.g1_local_smooth import LocalSmooth

from server.models.lingbot_v2.soft_join import JOIN_STEPS, adaptive_join, join_velocity, release_fraction
parser = argparse.ArgumentParser()
parser.add_argument('run', type=Path)
parser.add_argument('--dynamic',action='store_true',help='Compare fixed and per-joint adaptive release')
parser.add_argument('--release', choices=['balanced','fast'], default='balanced')
parser.add_argument('--partial',action='store_true')
args = parser.parse_args()
root = args.run

def records(stream):
    for path in sorted((root/'rtc').glob('rtc-'+stream+'-*')):
        with path.open('rb') as src:
            for line in src:
                if line.endswith(b'\n'):
                    yield orjson.loads(line)

def index(path):
    with (root/path).open('rb') as src:
        return {r['chunk_id']:r for r in map(orjson.loads, src)}

def curve(actions, frame):
    # Match RealtimeDataManager storage, including which side of a PCHIP knot
    # is selected for the second derivative at grid index 80 (0.300 s).
    raw = np.asarray(actions, np.float32)
    grid = np.asarray(np.arange(len(raw))*frame, np.float32)
    return PchipInterpolator(grid, limit_predictions(raw)[:, :14].astype(np.float32))

def motion(x, ref, stamps):
    t = (stamps - stamps[0])*1.e-9
    dt = np.diff(stamps)*1.e-9
    v = np.diff(x,axis=0)/dt[:,None]
    a = 2*np.diff(v,axis=0)/(dt[:-1]+dt[1:])[:,None]
    result = dict(samples=len(x), seconds=t[-1], mean_abs_velocity=abs(v).mean(),
                  peak_velocity=abs(v).max(), p95_acceleration=np.percentile(abs(a),95),
                  peak_acceleration=abs(a).max(), frames_above_9=(abs(a)>9).any(1).sum(),
                  position_excess=((x<LOW)|(x>HIGH)).any(1).sum(),
                  velocity_excess=(abs(v)>3.000001).any(1).sum(),
                  acceleration_excess=(abs(a)>10.000001).any(1).sum(),
                  error_deg=np.degrees(abs(x-ref).mean()))
    for h in (.13,.25,.5,1.):
        grid = np.arange(0,t[-1]-h,1/30)
        if not grid.size:
            continue
        def displacement(q):
            return np.array([np.interp(grid+h,t,j)-np.interp(grid,t,j) for j in q.T])/h
        u, r = displacement(x), displacement(ref)
        result[f'net_{h}'] = abs(u).mean()
        result[f'projected_{h}'] = (u*r).sum()/(r*r).sum()
    return result

def process(label):
    model = LocalSmooth()
    commands, stats = [], []
    previous = None
    for cid, group in groups.items():
        current = plans[cid]
        h = current['raw_period_s']
        raw = np.asarray(paired[cid][label] if label != 'logged' and cid in paired else current['actions'])
        f = curve(raw,h)
        grid = np.array([r['planned_offset_s'] for r,o in group])
        pos, vel, acc = (f(grid,j) for j in range(3))
        if cid in paired:
            p = prefixes[cid]
            k = len(p['prefix'])
            u = grid[0]
            v = u + p['observation'] - p['old_time']
            post = max(u,k*h)+2*h
            old = curve(p['old'],h)
            assert previous is not None and previous_time == p['old_time']
            # Direct position weight of the free prediction at executed grid times.
            # This is not the full nonlinear PCHIP/PD response.
            knots = np.arange(len(raw))
            lengths = paired[cid]['lengths'] if label == 'dynamic' else np.full(14, JOIN_STEPS)
            fraction = release_fraction(knots[:,None]-k,lengths)
            direct = np.interp(grid, knots*h, fraction.mean(1))
            jump = (raw[k,:14]-2*raw[k-1,:14]+raw[k-2,:14])/h
            # Inspect a longer interval too, even if the next chunk replaces it.
            future_grid = np.arange((k-1)*h, min((k+12)*h, f.x[-1]), 0.001)
            row = dict(chunk=cid, cycle_s=paired[cid]['cycle_s'], join_mean=lengths.mean(),
                       direct=direct.mean(), at_end=direct[-1], jump=abs(jump).max(), extended_v=abs(f(future_grid,1)).max(),
                       extended_a=abs(f(future_grid,2)).max(), prefix=k, samples=len(group), paired_previous=prev_id in paired,
                       sdk_gap_deg=np.degrees(abs(pos[0]-actual[len(commands)-1]).mean()),
                       post_gap_deg=np.degrees(abs(f(post)-old(v+post-u)).mean()),
                       raw_position_excess=int(((raw[:,:14]<LOW)|(raw[:,:14]>HIGH)).any()),
                       peak_v=abs(vel).max(), peak_a=abs(acc).max(),
                       frames_v=(abs(vel)>3).any(1).sum(), frames_a=(abs(acc)>10).any(1).sum(),
                       first33ms_v=((abs(vel)>3).any(1) & (grid<k*h)).sum(),
                       nominal_net_500=abs(f(.5)-f(0)).mean()/.5)
            for name, base in [('fixed',old),('consecutive',previous)]:
                advance = base(v)-base(p['old_index'])
                change = f(u)-base(v)
                row[name+'_energy'] = advance@advance
                row[name+'_dot'] = advance@change
                row[name+'_gap_deg'] = np.degrees(abs(change).mean())
            stats.append(row)
        previous, previous_time, prev_id = f,current['observation_pc_s'],cid
        for (r,obs),q,dq,ddq in zip(group,pos,vel,acc):
            if r['smooth_velocity'] is None:
                model.reset()
            chunk,dt,mv,ma,w,gains = r['local_join']
            candidate = model.preview(q,dq,obs,r['preview_ns'],chunk,dt,mv,ma,w,gains,ddq)
            model.guard_send(candidate,r['guard_ns'],mv,ma)
            model.commit(candidate,r['send_start_ns'],dt)
            commands.append(candidate)
    x = np.array(commands)
    if label=='logged':
        np.testing.assert_array_equal(x,actual)
    with (output/(label+'-switch.csv')).open('w') as dest:
        writer = csv.DictWriter(dest,fieldnames=stats[0].keys())
        writer.writeheader()
        writer.writerows(stats)
    summary = {}
    for name in ('fixed','consecutive'):
        valid = [r for r in stats if name=='fixed' or r['paired_previous']]
        dot = np.array([r[name+'_dot'] for r in valid])
        energy = sum(r[name+'_energy'] for r in valid)
        summary[name] = dict(count=len(valid), back=int((dot<0).sum()),
                             retained=1+dot.sum()/energy,
                             gap_deg=np.mean([r[name+'_gap_deg'] for r in valid]))
    if label in ('soft','dynamic'):
        summary['mean_end_position_weight'] = np.mean([r['at_end'] for r in stats])
        summary['mean_steps'] = np.mean([r['join_mean'] for r in stats])
        if label == 'dynamic':
            summary['step_histogram'] = dict(Counter(str(n) for cid in paired for n in paired[cid]['lengths']))
        summary['mean_free_position_weight'] = np.average(
            [r['direct'] for r in stats],weights=[r['samples'] for r in stats])
    for key in ('sdk_gap_deg','post_gap_deg','nominal_net_500'):
        summary[key] = np.mean([r[key] for r in stats])
    for key in ('raw_position_excess','frames_v','frames_a','first33ms_v','samples'):
        summary[key] = int(sum(r[key] for r in stats))
    for key,limit in [('peak_v',3),('peak_a',10),('jump',1e-5),('extended_v',3),('extended_a',10)]:
        summary[key] = max(r[key] for r in stats)
        summary[key+'_chunks'] = int(sum(r[key]>limit for r in stats))
    summary['segments'] = [motion(x[s],actual[s],timestamps[s]) for s in segments]
    print(label,summary,flush=True)
    np.save(output/(label+'-commands.npy'),x)
    return summary

pairs_path = 'paired-42.jsonl'
paired = index(pairs_path)
prefixes = index('rtc-prefixes.jsonl')
assert paired.keys()==prefixes.keys()
plans = {r['chunk_id']:r for r in records('client') if r['event']=='model_chunk'}
arms = []
for r in records('robot'):
    if r['event']=='arm_check':
        feedback = r['position']
    elif r.get('channel')=='arm':
        arms.append((r,feedback))
groups = {cid:list(rows) for cid,rows in groupby(arms,lambda item:item[0]['chunk_id'])}
actual = np.array([r['positions'] for r,o in arms])
timestamps = np.array([r['send_start_ns'] for r,o in arms])
starts = [i for i,(r,o) in enumerate(arms) if r['smooth_velocity'] is None]
segments = [slice(a,b) for a,b in zip(starts,starts[1:]+[len(arms)])]

output = root/('soft-preview' if args.partial else 'soft-comparison')
if args.dynamic:
    output = root/('dynamic-'+args.release+('-preview' if args.partial else '-comparison'))
output.mkdir(exist_ok=True)
soft = index('soft-42.jsonl')
if not args.partial:
    assert soft.keys()==paired.keys()
else:
    paired = {cid:paired[cid] for cid in soft}
    last = list(soft)[-1]
    groups = dict(list(groups.items())[:list(groups).index(last)+1])
    actual = actual[:sum(map(len,groups.values()))]
    timestamps = timestamps[:len(actual)]
previous_request = None
for cid, m in plans.items():
    if cid in paired:
        paired[cid]['cycle_s'] = (m['request_ns']-previous_request)*1e-9 if previous_request is not None else None
    previous_request = m['request_ns']
for cid,row in soft.items():
    plan = paired[cid]
    assert row['seed']==plan['seed']
    prefix = np.asarray(prefixes[cid]['prefix'],np.float32)
    val = join_velocity(np.asarray(row['raw'],np.float32),len(prefix))
    np.testing.assert_array_equal(val[:len(prefix)],prefix)
    plan["soft"] = val
    plan['denoise'] = row['raw']
    if args.dynamic:
        plan['dynamic'],plan['lengths'] = adaptive_join(
            np.asarray(row['raw'],np.float32),len(prefix),plan['cycle_s'],plans[cid]['raw_period_s'],args.release)
        np.testing.assert_array_equal(plan['dynamic'][:len(prefix)],prefix)
labels = ('logged','soft','dynamic') if args.dynamic else ('logged','normal','rtc','denoise','soft')
if not args.partial:
    np.testing.assert_array_equal(actual,np.load(root/'logged-commands.npy'))
report = {label:process(label) for label in labels}

def single_chunk(label):
    results = []
    model = LocalSmooth()
    offset = 0
    for cid,group in groups.items():
        j = offset
        offset += len(group)
        if cid not in paired:
            continue
        last = arms[j-1][0]
        dt = (timestamps[j-1]-timestamps[j-2])*1.e-9
        model.reset()
        model.position = actual[j-1].copy()
        model.dispatched_velocity = (actual[j-1]-actual[j-2])/dt
        model.velocity = np.array(last['smooth_velocity'])
        model.stamp = last['send_start_ns']
        model.interval = dt
        raw = plans[cid]['actions'] if label=='logged' else paired[cid][label]
        f = curve(raw,plans[cid]['raw_period_s'])
        cmds = [model.position]
        for r,obs in group:
            k,period,mv,ma,w,ga = r['local_join']
            u = r['planned_offset_s']
            p = model.preview(f(u),f(u,1),obs,r['preview_ns'],k,period,mv,ma,w,ga,f(u,2))
            model.guard_send(p,r['guard_ns'],mv,ma)
            model.commit(p,r['send_start_ns'],period)
            cmds.append(p)
        x = np.array(cmds)
        if label=='logged':
            np.testing.assert_array_equal(x,actual[j-1:offset])
        span = (timestamps[offset-1]-timestamps[j-1])*1e-9
        delta = x[-1]-x[0]
        ref = actual[offset-1]-x[0]
        results.append((span,abs(delta).mean(),abs(np.diff(x,axis=0)).sum(0).mean(),
                        delta@ref,ref@ref,abs(delta-ref).mean()))
    total = np.array(results).sum(0)
    print('local',label,'net/mean/projected/end MAE deg',total[1]/total[0],total[2]/total[0],
          total[3]/total[4],np.degrees(total[5]/len(results)))

    report[label]['single_chunk'] = dict(net=total[1]/total[0],mean=total[2]/total[0],
        projected=total[3]/total[4],end_deg=np.degrees(total[5]/len(results)))
if not args.partial:
    for label in labels:
        single_chunk(label)
(output/'comparison.json').write_bytes(orjson.dumps(report,option=orjson.OPT_SERIALIZE_NUMPY|orjson.OPT_INDENT_2))
