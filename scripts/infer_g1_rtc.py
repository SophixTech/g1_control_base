"""Offline only. Run under the LingBot accelerator environment after prepare_g1_rtc."""
import argparse
import base64
import json
import os
from pathlib import Path

import cv2
import numpy as np

from client.core.g1_rtc_archive import CAMERAS
from server.models.lingbot_v2 import ModelVLA
from server.utils.image_mask import CameraMask

ROOT = Path(__file__).resolve().parents[1]


def decode(row, mask=None):
    obs = {'state': np.asarray(row['state'], np.float32), 'language': list(row['language'])}
    for key in CAMERAS:
        raw = base64.b64decode(row['cameras'][key], validate=True)
        image = cv2.imdecode(np.frombuffer(raw, np.uint8), cv2.IMREAD_COLOR)
        if image is None:
            raise ValueError(f'Invalid {key} image in {row["chunk_id"]}')
        image = image[:, :, ::-1]
        obs[key] = mask.apply(key, image) if mask else image
    return dict(obs=obs, ref_timestamp=row['ref_timestamp'], loc_timestamp=row['observation_pc_s'])


def infer_pair(model, frame, prefix, seed):
    import torch
    policy = model.policy
    sample = policy.sample_actions_fn
    noise = None

    def paired(*args, **kwargs):
        nonlocal noise
        state = args[4]
        if noise is None:
            cfg = policy.vla.model.config
            generator = torch.Generator(device=state.device).manual_seed(seed)
            noise = torch.randn((state.shape[0], cfg.n_action_steps, cfg.max_action_dim),
                                device=state.device, dtype=state.dtype, generator=generator)
        # Native flow sampler updates x_t in place.
        return sample(*args, **kwargs, noise=noise.clone())

    policy.sample_actions_fn = paired
    try:
        with torch.inference_mode():
            regular = model.infer([frame])['pred_action']
            constrained = dict(frame, obs=dict(frame['obs'], rtc_known_actions=prefix))
            rtc = model.infer([constrained])['pred_action']
    finally:
        policy.sample_actions_fn = sample
    if noise is None or not np.array_equal(rtc[:len(prefix)], prefix):
        raise RuntimeError('Noise injection or prefix validation failed')
    return regular, rtc


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('run', type=Path)
    parser.add_argument('--norm', required=True, type=Path)
    parser.add_argument('--model', required=True, type=Path)
    parser.add_argument('--steps', type=int, default=5)
    parser.add_argument('--seed', type=int, default=42)
    parser.add_argument('--limit', type=int)
    parser.add_argument('--compile', action='store_true')
    args = parser.parse_args()
    pairs = {p['chunk_id']: p for p in map(json.loads, (args.run/'rtc-prefixes.jsonl').read_text().splitlines())}
    if not pairs or any(Path(p['model']).resolve() != args.model.resolve() for p in pairs.values()):
        raise ValueError('Pair list empty or checkpoint differs from recorded model')
    os.environ.setdefault('QWEN3VL_PATH', str(ROOT.parent/'models/Qwen3-VL-4B-Instruct'))
    repo = ROOT.parent/'lingbot-vla_zzc-dev-lingbotV2-accelrate'
    model = ModelVLA(dict(repo_path=str(repo), model_path=str(args.model), norm_path=str(args.norm),
                          chunk_size=50, num_denoising_step=args.steps, use_compile=args.compile))
    settings = model.image_mask_defaults
    mask = None
    if settings.get('image_mask_enabled'):
        mask = CameraMask(settings['image_mask_path'], settings.get('image_mask_camera') or 'observation.images.cam_high_rgb')
    out = args.run/f'paired-{args.seed}.jsonl'
    count = 0
    with out.open('x') as dest:
        for path in sorted((args.run/'rtc').glob('rtc-client-*')):
            with path.open('rb') as src:
                for line in src:
                    if not line.endswith(b'\n'):
                        continue
                    row = json.loads(line)
                    cid = row.get('chunk_id')
                    if row['event'] != 'request' or cid not in pairs:
                        continue
                    p = pairs.pop(cid)
                    prefix = np.asarray(p['prefix'], np.float32)
                    seed = args.seed + count
                    a, b = infer_pair(model, decode(row, mask), prefix, seed)
                    dest.write(json.dumps(dict(chunk_id=cid, seed=seed, steps=args.steps,
                                               norm=str(args.norm), normal=a.tolist(), rtc=b.tolist()))+'\n')
                    dest.flush()
                    count += 1
                    if args.limit and count >= args.limit:
                        return
    if pairs:
        raise RuntimeError(f'{len(pairs)} missing observations')


if __name__ == '__main__':
    main()
