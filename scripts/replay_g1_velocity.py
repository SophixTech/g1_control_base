"""Compare G1 velocity inheritance on matched arm_check/command_submit/sdk_command samples.

X: SDK seconds, 14 arm radians, command ID, chunk, grid index, wall seconds.
Y: submit seconds, 16 targets, command ID. V: PCHIP derivatives. obs: arm_check.
The legacy recorder lacks preview_ns. Infer the shared step interval from the
old PD motion equation across unsaturated joints and also sweep fixed delays.
"""
import argparse
import csv
import numpy as np
from client.core.g1_limits import LOW,HIGH
from client.core.g1_local_smooth import LocalSmooth


def estimate(stamps, q, target, derivatives):
    dt = np.diff(stamps)*1e-9
    dx = np.diff(q,axis=0)
    v = dx/dt[:,None]
    a = (10*(target[2:]-q[1:-1])-4*v[:-1]+4*derivatives[2:,0]+.3*derivatives[2:,1])
    h = dt[1:,None]
    u = np.broadcast_to(h, a.shape).copy()
    for _ in range(5):
        derivative = v[:-1]+2*a*u
        u -= (u*(v[:-1]+a*u)-dx[1:])/np.where(abs(derivative)>1e-7,derivative,1.)
    delay = (h-u)*1e9
    keep = (abs(a)<8)&(abs(v[:-1])>.01)&(delay>0)&(delay<.5*h*1e9)
    medians = np.array([np.median(row[ok]) if ok.any() else np.nan for row,ok in zip(delay,keep)])
    fallback = np.nanmedian(medians)
    print('Estimated delay us p5/50/95', np.nanpercentile(medians,[5,50,95])/1000,
          'fallback samples', np.isnan(medians).sum())
    return np.r_[0,0,np.nan_to_num(medians,nan=fallback)].round().astype(np.int64)


def main(path, output):
    with np.load(path) as data:
        x,y,derivatives,obs = [data[k] for k in ('X','Y','V','obs')]
    assert np.array_equal(x[:,15],y[:,17])
    t = np.rint(x[:,0]*1e9).astype(np.int64)
    original,target = x[:,1:15],y[:,1:15]
    intervals = np.diff(t)*1e-9
    assert np.all((intervals>0)&(intervals<.1))
    elapsed = (t-t[0])*1e-9
    grid = np.arange(0,elapsed[-1],.25)
    delays = estimate(t,original,target,derivatives)

    def run(delay,legacy,tail_ns=None):
        motion = LocalSmooth()
        motion.commit(original[0], t[0], .00375)
        motion.position = original[1].copy()
        motion.stamp, motion.interval = t[1],intervals[0]
        motion.velocity = (original[1]-original[0])/intervals[0]
        motion.dispatched_velocity = motion.velocity.copy()
        qs = list(original[:2])
        for i in range(2,len(t)):
            pos = motion.preview(target[i],derivatives[i,0],obs[i],t[i]-delay[i],
                                 x[i,16],.00375,gains=(10.,4.,4.,.3),target_acc=derivatives[i,1])
            if tail_ns is not None:
                residual = tail_ns[i] if isinstance(tail_ns,np.ndarray) else tail_ns
                motion.guard_send(pos,t[i]-min(residual, delay[i]),3.,10.)
            motion.commit(pos,t[i],.00375)
            if legacy:
                motion.velocity = motion.dispatched_velocity
            qs.append(pos)
        return np.array(qs)

    def metrics(name,q):
        v = np.diff(q,axis=0)/intervals[:,None]
        a = np.diff(v,axis=0)/((intervals[:-1]+intervals[1:])*.5)[:,None]
        coarse = np.array([np.interp(grid,elapsed,j) for j in q.T])
        return dict(mode=name, mean_speed=abs(v).mean(),p95_speed=np.percentile(abs(v),95),
                    peak_speed=abs(v).max(), net250=abs(np.diff(coarse,axis=1)).mean()/.25,
                    p95_acc=np.percentile(abs(a),95),peak_acc=abs(a).max(),
                    above_acc=int((abs(a)>10.000001).any(1).sum()),
                    above_speed=int((abs(v)>3.000001).any(1).sum()),
                    outside=int(((q<LOW)|(q>HIGH)).any(1).sum()),
                    min_J4=np.degrees(q[:,3].min()),
                    target_mae_deg=np.degrees(abs(q-target).mean()),
                    logged_mae_deg=np.degrees(abs(q-original).mean()))
    rows=[metrics('recorded',original)]
    for label,delay in [('estimated',delays),('0us',delays*0),('40us',delays*0+40000),('54us',delays*0+54000)]:
        for legacy in (True,False):
            rows.append(metrics(('old_' if legacy else 'new_')+label,run(delay,legacy)))
    for tail in (0, 5000, 10000):
        rows.append(metrics(f'guard_tail_{tail}ns',run(delays,False,tail)))
    jitter = np.random.default_rng(17).integers(1000,10001,len(t))
    rows.append(metrics('guard_jitter_1_10us',run(delays,False,jitter)))
    with open(output,'w',newline='') as f:
        writer=csv.DictWriter(f,fieldnames=list(rows[0]))
        writer.writeheader()
        writer.writerows(rows)
    for row in rows:
        print(row['mode'], *[round(float(s),5) for s in list(row.values())[1:]])


if __name__=='__main__':
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('path')
    parser.add_argument('output')
    main(**vars(parser.parse_args()))
