"""Paired soft-RTC replay against an existing hard-RTC run. No SDK imports."""
import argparse
import json
import os
from pathlib import Path

import numpy as np
import torch

from scripts.infer_g1_rtc import ROOT, ModelVLA, CameraMask, decode


def infer(model, frame, prefix, seed, soft, cycle_s=None, frame_s=1/30, *, legacy=False):
    policy = model.policy
    original = policy.sample_actions_fn
    raw_infer = policy.infer
    raw = []
    def sample(*args, **kw):
        state = args[4]
        cfg = policy.vla.model.config
        generator = torch.Generator(device=state.device).manual_seed(seed)
        noise = torch.randn((state.shape[0], cfg.n_action_steps, cfg.max_action_dim),
                            device=state.device, dtype=state.dtype, generator=generator)
        return original(*args, **kw, noise=noise)

    def capture(*args, **kw):
        if legacy:
            # Offline control group only. The live server always frees grippers.
            args[0]['rtc_arm_only'] = False
        response = raw_infer(*args, **kw)
        raw.append(np.array(response['action'], copy=True))
        return response

    policy.sample_actions_fn = sample
    policy.infer = capture
    try:
        with torch.inference_mode():
            obs = dict(frame['obs'], rtc_known_actions=prefix, rtc_soft=soft, rtc_cycle_s=cycle_s, rtc_frame_s=frame_s)
            x = model.infer([dict(frame, obs=obs)])['pred_action']
    finally:
        policy.sample_actions_fn = original
        policy.infer = raw_infer
    width = 14 if soft and not legacy else 16
    np.testing.assert_array_equal(x[:len(prefix),:width], prefix[:,:width])
    return x, raw[0]


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('run', type=Path)
    parser.add_argument('--model', required=True, type=Path)
    args = parser.parse_args()
    os.environ.setdefault('QWEN3VL_PATH', str(ROOT.parent/'models/Qwen3-VL-4B-Instruct'))
    repo = ROOT.parent/'lingbot-vla_zzc-dev-lingbotV2-accelrate'
    pairs = {p['chunk_id']:p for p in map(json.loads,(args.run/'rtc-prefixes.jsonl').read_text().splitlines())}
    hard = {p['chunk_id']:p for p in map(json.loads,(args.run/'paired-42.jsonl').read_text().splitlines())}
    if not pairs or hard.keys()!=pairs.keys() or any(Path(p['model']).resolve()!=args.model.resolve() for p in pairs.values()):
        raise ValueError('Checkpoint or paired observations mismatch')
    (norm, steps), = {(r['norm'], r['steps']) for r in hard.values()}
    model = ModelVLA(dict(repo_path=str(repo), model_path=str(args.model), norm_path=norm,
                          chunk_size=50, num_denoising_step=steps, use_compile=True))
    settings = model.image_mask_defaults
    mask = None
    if settings.get('image_mask_enabled'):
        mask = CameraMask(settings['image_mask_path'], settings.get('image_mask_camera') or 'observation.images.cam_high_rgb')
    previous_ns = None
    with (args.run/'soft-42.jsonl').open('x') as out:
        for path in sorted((args.run/'rtc').glob('rtc-client-*')):
            with path.open('rb') as src:
                for line in src:
                    row = json.loads(line)
                    cid = row.get('chunk_id')
                    if row['event'] != 'request':
                        continue
                    now = row['request_ns']
                    cycle = (now-previous_ns)*1e-9 if previous_ns is not None else None
                    previous_ns = now
                    if cid not in pairs:
                        continue
                    p = pairs.pop(cid)
                    prefix = np.asarray(p['prefix'], np.float32)
                    seed = hard[cid]['seed']
                    frame = decode(row, mask)
                    if seed % 300 == 42:
                        ref,_ = infer(model,frame,prefix,seed,False)
                        print('Hard replay max error',seed,abs(ref-np.array(hard[cid]['rtc'])).max())
                    soft, raw = infer(model,frame,prefix,seed,True,cycle,p['frame'])
                    out.write(json.dumps(dict(chunk_id=cid, seed=seed, soft=soft.tolist(), raw=raw.tolist()))+'\n')
                    out.flush()
    if pairs:
        raise RuntimeError('Missing camera observations')


if __name__ == '__main__':
    main()
