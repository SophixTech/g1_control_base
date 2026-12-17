"""Compare original and arms-only masks using recorded RTC requests and paired noise."""
import argparse
import json
import os
from pathlib import Path

import numpy as np
from scripts.infer_soft_g1_rtc import infer, ROOT, ModelVLA, CameraMask, decode


def events(run, channel, event):
    for path in sorted((run/'rtc').glob('rtc-'+channel+'-*')):
        with path.open('rb') as src:
            for line in src:
                if line.endswith(b'\n'):
                    row = json.loads(line)
                    if row['event']==event:
                        yield row


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('run',type=Path)
    parser.add_argument('--norm',required=True)
    args = parser.parse_args()
    ids = {r['chunk_id'] for r in events(args.run,'robot','sdk_command') if r['channel']=='arm'}
    chunks = {r['chunk_id']:r for r in events(args.run,'client','model_chunk')
              if r['chunk_id'] in ids and r.get('rtc_release')=='balanced'}
    checkpoint, = {r['model_path'] for r in chunks.values()}
    os.environ.setdefault('QWEN3VL_PATH',str(ROOT.parent/'models/Qwen3-VL-4B-Instruct'))
    repo = ROOT.parent/'lingbot-vla_zzc-dev-lingbotV2-accelrate'
    model = ModelVLA(dict(repo_path=str(repo),model_path=checkpoint,norm_path=args.norm,
                          chunk_size=50,num_denoising_step=5,use_compile=True))
    settings = model.image_mask_defaults
    mask = None
    if settings.get('image_mask_enabled'):
        mask = CameraMask(settings['image_mask_path'],settings.get('image_mask_camera') or 'observation.images.cam_high_rgb')
    with (args.run/'p0-paired.jsonl').open('x') as dest:
        for seed,row in enumerate(events(args.run,'client','request'),42):
            cid=row['chunk_id']
            if cid not in chunks:
                continue
            m=chunks.pop(cid)
            prefix=np.asarray(row['rtc_known_actions'],np.float32)
            frame=decode(row,mask)
            data=dict(chunk_id=cid,seed=seed)
            for legacy,key in [(True,'legacy'),(False,'free')]:
                _,raw=infer(model,frame,prefix,seed,True,row['rtc_cycle_s'],m['raw_period_s'],legacy=legacy)
                data[key]=raw.tolist()
            dest.write(json.dumps(data)+'\n')
            dest.flush()
    if chunks:
        raise RuntimeError('Missing requests')


if __name__=='__main__':
    main()
