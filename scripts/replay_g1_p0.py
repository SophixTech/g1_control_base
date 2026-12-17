"""Replay RTC P0 on recorded requests. Fixed observations and SDK clocks, no hardware."""
import argparse
from pathlib import Path
from itertools import groupby

import numpy as np
import orjson
from scipy.interpolate import PchipInterpolator

from client.core.g1_limits import LOW,HIGH,limit_predictions
from client.core.g1_local_smooth import LocalSmooth
from server.models.lingbot_v2.soft_join import adaptive_join,reversal_join


def records(stream):
    for f in sorted((root/'rtc').glob('rtc-'+stream+'-*')):
        with f.open('rb') as src:
            for line in src:
                if line.endswith(b'\n'):
                    yield orjson.loads(line)


def gripper_metrics(x):
    # Large instruction change followed by an immediate return on the next SDK send.
    pulse = (abs(x[1:-1]-x[:-2])>.6)&(abs(x[2:]-x[:-2])<.2)
    pulse &= (np.maximum(np.diff(gt)[1:],np.diff(gt)[:-1])<.060)[:,None]
    stale = (abs(x[1:-1]-history[1:-1])<1.e-5)&in_prefix[1:-1,None]
    return dict(pulses=int(pulse.sum()),repeated_history_pulses=int((pulse&stale).sum()),
                at_old_pulse=int((pulse&old_pulse).sum()),
                large_jumps=int((abs(np.diff(x,axis=0))>.6).sum()))


def replay(label):
    smooth=LocalSmooth()
    cmds=[]
    targets={}
    previous=None
    turns=[]
    stats=[]
    for cid,idx in groups.items():
        m=plans[cid]
        h=m['raw_period_s']
        obs=m['observation_pc_s']
        q=np.asarray(m['actions'],np.float32)
        changed=[]
        if cid in pairs and label!='actual':
            req=requests[cid]
            k=len(req['rtc_known_actions'])
            free=np.array(pairs[cid]['legacy' if label=='legacy' else 'free'],np.float32)
            if label=='p0':
                q,_,changed=reversal_join(free,k,req['rtc_cycle_s'],h)
            else:
                q,_=adaptive_join(free,k,req['rtc_cycle_s'],h)
            np.testing.assert_array_equal(q[:k,:14],np.asarray(req['rtc_known_actions'],np.float32)[:,:14])
        targets[cid]=q
        knots=(np.arange(len(q))*h).astype(np.float32)
        f=PchipInterpolator(knots,limit_predictions(q)[:,:14].astype(np.float32))
        grid=np.array([arms[j][0]['planned_offset_s'] for j in idx])
        x,v,a=[f(grid,n) for n in range(3)]
        if previous is not None:
            old,ot,ou=previous
            u=grid[0];w=u+obs-ot
            d=old(w)-old(ou);e=f(u)-old(w)
            stats.append([d@d,d@e,abs(e).mean(),abs(v).max(),abs(a).max(),
                          (abs(v)>3).any(1).sum(),(abs(a)>10).any(1).sum(),
                          ((q[:,:14]<LOW)|(q[:,:14]>HIGH)).any(),len(changed)])
        previous=f,obs,grid[0]
        for j,tar,vel,acc in zip(idx,x,v,a):
            r,o=arms[j]
            chunk,period,mv,ma,window,gains=r['local_join']
            p=smooth.preview(tar,vel,o,r['preview_ns'],chunk,period,mv,ma,window,gains,acc)
            smooth.guard_send(p,r['guard_ns'],mv,ma)
            smooth.commit(p,r['send_start_ns'],period)
            cmds.append(p)
    commands=np.array(cmds)
    grip=np.clip(np.asarray([targets[r['chunk_id']][n,14:] for r,n in zip(grips,raw_index)],float),0,1)
    if label=='actual':
        np.testing.assert_array_equal(commands,actual)
        np.testing.assert_array_equal(grip,grip_actual)
    dt=np.diff(t)
    v=np.diff(commands,axis=0)/dt[:,None]
    a=2*np.diff(v,axis=0)/(dt[1:]+dt[:-1])[:,None]
    for j,axis,sign in turn_cases:
        dv=v[j-1:j+63,axis]*sign
        turns.append([dv[:30].mean()>0,dv[30:].mean()>0,dv[:30].mean(),dv[30:].mean()])
    st=np.array(stats)
    out=gripper_metrics(grip)
    out.update(turn_n=len(turns),response=np.mean(turns,0).tolist() if turns else [],
               adjusted=int(st[:,8].sum()),switches=len(st),retreat=int((st[:,1]<0).sum()),
               progress=1+st[:,1].sum()/st[:,0].sum(),gap_deg=np.degrees(st[:,2].mean()),
               velocity=abs(v).mean(),p95_acc=np.percentile(abs(a),95),peak_v=abs(v).max(),
               peak_a=abs(a).max(),raw_q=int(st[:,7].sum()),target_v=int(st[:,5].sum()),
               target_a=int(st[:,6].sum()),target_v_peak=st[:,3].max(),target_a_peak=st[:,4].max(),
               excess=[int(((commands<LOW)|(commands>HIGH)).any(1).sum()),
                       int((abs(v)>3.000001).any(1).sum()),int((abs(a)>10.000001).any(1).sum())])
    for h in (.13,.5,1.):
        g=np.arange(0,t[-1]-h,1/30)
        out[str(h)]=np.mean([np.mean(abs(np.interp(g+h,t,y)-np.interp(g,t,y)))/h for y in commands.T])
    print(label,out,flush=True)
    np.savez(folder/(label+'.npz'),commands=commands,grip=grip,turns=turns)
    return out


if __name__=='__main__':
    parser=argparse.ArgumentParser()
    parser.add_argument('run',type=Path)
    parser.add_argument('--limit',type=int)
    args=parser.parse_args()
    root=args.run
    folder=root/('p0-preview' if args.limit else 'p0-results')
    folder.mkdir(exist_ok=True)
    pairs={}
    with (root/'p0-paired.jsonl').open('rb') as src:
        for line in src:
            if line.endswith(b'\n'):
                r=orjson.loads(line);pairs[r['chunk_id']]=r
            if args.limit and len(pairs)>=args.limit:
                break
    arms=[];grips=[];plans={};requests={}
    for r in records('robot'):
        if r['event']=='arm_check':
            feedback=r['position']
        elif r.get('channel')=='arm':
            arms.append((r,feedback))
        elif r.get('channel')=='gripper':
            grips.append(r)
    for r in records('client'):
        if r['event']=='request':
            r.pop('cameras',None)
            requests[r['chunk_id']]=r
        elif r['event']=='model_chunk':
            plans[r['chunk_id']]=r
    if args.limit:
        last=plans[next(reversed(pairs))]['request_ns']
        arms=[p for p in arms if p[0]['request_ns']<=last]
        grips=[p for p in grips if p['request_ns']<=last]
    groups={k:list(g) for k,g in groupby(range(len(arms)),lambda j:arms[j][0]['chunk_id'])}
    assert {c for c in groups if plans[c].get('rtc_release')=='balanced'}==pairs.keys()
    actual=np.asarray([r['positions'] for r,o in arms])
    t=np.array([r['send_start_ns'] for r,o in arms]);t=(t-t[0])*1.e-9
    assert np.max(np.diff(t))<.1
    grip_actual=np.array([r['positions'] for r in grips])
    gt=np.array([r['send_start_ns'] for r in grips])*1.e-9
    raw_index=[];history=[];in_prefix=[]
    for r in grips:
        c=r['chunk_id'];m=plans[c]
        n=np.searchsorted((np.arange(50)*m['raw_period_s']).astype(np.float32),r['planned_offset_s'],side='right')-1
        raw_index.append(n)
        p=requests[c].get('rtc_known_actions') or []
        in_prefix.append(n<len(p))
        history.append(p[n][14:] if n<len(p) else [-1.,-1.])
    history=np.array(history);in_prefix=np.array(in_prefix)
    old_pulse=(abs(grip_actual[1:-1]-grip_actual[:-2])>.6)&(abs(grip_actual[2:]-grip_actual[:-2])<.2)
    turn_cases=[]
    for cid,g in groups.items():
        j=g[0]
        if j<22 or j+65>=len(t) or t[j+64]-t[j-21]>.36:
            continue
        # Identical event set across variants: actual pre-switch velocity and
        # original logged target trend, never select on the new response.
        x=np.asarray(plans[cid]['actions'])
        v=(actual[j-1]-actual[j-21])/(t[j-1]-t[j-21])
        future=(x[10,:14]-x[6,:14])/(4*plans[cid]['raw_period_s'])
        for axis in np.flatnonzero((v*future<0)&(abs(v)>.12)&(abs(future)>.12)):
            turn_cases.append((j,axis,np.sign(future[axis])))
    result={k:replay(k) for k in ('actual','legacy','free','p0')}
    (folder/'comparison.json').write_bytes(orjson.dumps(result,option=orjson.OPT_INDENT_2|orjson.OPT_SERIALIZE_NUMPY))
