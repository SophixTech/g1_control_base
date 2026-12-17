"""G1 adapter for the native Qwen3-VL LingBot V2 policy."""

import copy
import importlib
from pathlib import Path
import sys
from tempfile import NamedTemporaryFile

import numpy as np
import yaml

from server.models.lingbot_image_profile import ImageProfile


def _convert_experts(state, target, count):
    """Adapt the in-memory checkpoint before strict loading. Preserve expert order."""
    import torch

    root = 'model.qwenvl_with_expert.qwen_expert.model.layers.'
    suffix = '.mlp.experts.'
    prefixes = {key.split(suffix)[0] + suffix for key in state
                if key.startswith(root) and suffix in key}
    converted = 0
    for prefix in sorted(prefixes):
        packed = prefix + 'gate_proj' in state
        if packed == (prefix + '0.gate_proj.weight' in state):
            raise ValueError(f'Invalid or mixed MoE layout at {prefix}')
        if packed == (target == 'fused'):
            continue
        for proj in ('gate_proj', 'up_proj', 'down_proj'):
            key = prefix + proj
            parts = [f'{prefix}{i}.{proj}.weight' for i in range(count)]
            if packed:
                tensor = state.pop(key)
                if tensor.ndim != 3 or tensor.shape[0] != count:
                    raise ValueError(f'Invalid expert shape at {key}: {tensor.shape}')
                state.update(zip(parts, tensor.unbind(0), strict=True))
            else:
                state[key] = torch.stack([state.pop(k) for k in parts])
        converted += 1
    return converted, len(prefixes)


# G1 raw layout: left arm, right arm, left gripper, right gripper.
G1_MAPPING = {
    'states': [
        {'observation.state.arm.position': {'origin_keys': [
            {'observation.state': {'start': 0, 'end': 7}},
            {'observation.state': {'start': 7, 'end': 14}},
        ]}},
        {'observation.state.effector.position': {'origin_keys': [
            {'observation.state': {'start': 14, 'end': 15}},
            {'observation.state': {'start': 15, 'end': 16}},
        ]}},
    ],
    'actions': [
        {'action.arm.position': {
            'origin_keys': [
                {'action': {'start': 0, 'end': 7}},
                {'action': {'start': 7, 'end': 14}},
            ],
            # Each predicted arm delta is relative to the same observed pose.
            'subtract_state': True,
            'relative_type': None,
        }},
        {'action.effector.position': {
            'origin_keys': [
                {'action': {'start': 14, 'end': 15}},
                {'action': {'start': 15, 'end': 16}},
            ],
            'subtract_state': False,
        }},
    ],
    'images': [
        {'observation.images.camera_top': {'origin_keys': 'observation.images.cam_high_rgb'}},
        {'observation.images.camera_wrist_left': {'origin_keys': 'observation.images.cam_left_wrist_rgb'}},
        {'observation.images.camera_wrist_right': {'origin_keys': 'observation.images.cam_right_wrist_rgb'}},
    ],
    'norm_stats': None,
}


class ModelVLA:
    MODULE = 'deploy.lingbot_vla_v2_policy'
    CAMERA_KEYS = {
        'cam.head': 'observation.images.cam_high_rgb',
        'cam.hand_left': 'observation.images.cam_left_wrist_rgb',
        'cam.hand_right': 'observation.images.cam_right_wrist_rgb',
    }

    @staticmethod
    def _check_import_origins(repo):
        for name, module in list(sys.modules.items()):
            if not (name in ('deploy', 'lingbotvla') or name.startswith(('deploy.', 'lingbotvla.'))):
                continue
            origins = list(getattr(module, '__path__', []))
            if getattr(module, '__file__', None):
                origins.append(module.__file__)
            for origin in origins:
                if not Path(origin).resolve().is_relative_to(repo):
                    raise ImportError(f'V2 import collision: {name} comes from {origin}; start a fresh server')

    def __init__(self, config):
        self.cfg = config
        self.chunk_size = config['chunk_size']
        self.image_profile = ImageProfile(config.get('image_profile', 'original'))
        for key in ('repo_path', 'model_path', 'norm_path'):
            if not config.get(key):
                raise ValueError(f'V2 requires an explicit {key}')
        repo, checkpoint, norm = (Path(config[k]).expanduser().resolve()
                                  for k in ('repo_path', 'model_path', 'norm_path'))
        # Use the same project config for validation and native model loading.
        training_path = Path(__file__).resolve().parents[3] / 'lingbotvla_cli.yaml'
        training = yaml.safe_load(training_path.read_text())
        # Let the transport apply checkpoint camera masks before cropping or resizing.
        training_data = training.get('data') or {}
        self.image_mask_defaults = {
            key: training_data[key]
            for key in ('image_mask_enabled', 'image_mask_path', 'image_mask_camera')
            if key in training_data
        }
        mask_path = self.image_mask_defaults.get('image_mask_path')
        if mask_path:
            self.image_mask_defaults['image_mask_path'] = str(repo / Path(mask_path).expanduser())
        horizon = training['train'].get('chunk_size', training['model'].get('chunk_size', 50))
        if self.chunk_size != horizon:
            raise ValueError(f'V2 chunk_size={self.chunk_size} differs from training horizon={horizon}')
        if not norm.is_file():
            raise FileNotFoundError(norm)
        if config['num_denoising_step'] <= 0:
            raise ValueError('num_denoising_step must be positive')
        self._check_import_origins(repo)
        sys.path.insert(0, str(repo))
        module = importlib.import_module(self.MODULE)
        self._check_import_origins(repo)

        mode = config.get('moe_implementation', 'auto')
        if mode not in ('auto', 'fused', 'eager'):
            raise ValueError(f'Invalid MoE mode: {mode}')

        class V2Policy(module.LingbotVLAv2Server):
            training_config_path = training_path

            def merge_qwen_config(self, qwen_config):
                super().merge_qwen_config(qwen_config)
                # Native loader builds the action expert immediately after this merge.
                target = 'fused' if mode == 'auto' else mode
                self.config.moe_implementation = target
                self.config._moe_implementation = target

            def load_model_weights(self, path_to_pi_model, strict=True):
                target = self.config._moe_implementation

                def adapt(module, state, *args):
                    converted, total = _convert_experts(state, target, self.config.token_num_experts)
                    print(f'LingBot MoE requested={mode} effective={target} '
                          f'converted_layers={converted}/{total}', flush=True)

                hook = self.vla.register_load_state_dict_pre_hook(adapt)
                try:
                    return super().load_model_weights(path_to_pi_model, strict=strict)
                finally:
                    hook.remove()

            def reset(self, robo_name, path_to_pi_model=None):
                if robo_name != 'package_a2d' or path_to_pi_model is not None:
                    raise ValueError('Start a new V2 server to change checkpoint or robot')
                self.global_step = 0
                self.last_action_chunk = None
                self.last_normalized_action_chunk = None
                self.robot_config = copy.deepcopy(G1_MAPPING)
                data_config = copy.copy(self.data_config)
                # YAML may contain mappings; native FeatureTransform parses strings.
                for name in ('joints', 'norm_type'):
                    values = getattr(data_config, name, None)
                    if values is not None:
                        setattr(data_config, name, [repr(v) if isinstance(v, dict) else v for v in values])
                # The native constructor reads the mapping synchronously from a path.
                with NamedTemporaryFile(mode='w', suffix='.yaml', encoding='utf-8') as mapping:
                    yaml.safe_dump(self.robot_config, mapping, sort_keys=False)
                    mapping.flush()
                    self.vla.feature_transform = module.FeatureTransform(
                        mapping.name, data_config, self.config, self.processor,
                        chunk_size=self.config.chunk_size, norm_stats_path=self.robot_norm_path,
                    )
                self.action_key = self.vla.feature_transform.org_features['actions']

        self.policy = V2Policy(
            path_to_pi_model=str(checkpoint), robot_norm_path=str(norm),
            use_length=self.chunk_size, chunk_ret=True,
            use_compile=config.get('use_compile', False),
        )
        # Native sample_actions reads model.config.num_steps at inference time.
        self.policy.config.num_steps = config['num_denoising_step']
        self.policy.vla.model.config.num_steps = config['num_denoising_step']
        self.policy.reset('package_a2d')
        if self.policy.config.chunk_size != self.chunk_size:
            raise ValueError('Loaded V2 action horizon differs from the requested chunk_size')

    def warmup_g1(self):
        """Compile both branches before serving. No camera, SDK or command output."""
        import torch
        state = np.zeros(16, dtype=np.float32)
        obs = {key: np.zeros((height,width,3),dtype=np.uint8)
               for key,(height,width) in zip(self.CAMERA_KEYS, ((800,1280),(480,848),(480,848)))}
        obs.update(state=state, language=['Cross-belt sorter feeding'])
        with torch.random.fork_rng(devices=[torch.cuda.current_device()]):
            for n in (0,5,4,0):
                sample = dict(obs)
                if n:
                    sample.update(rtc_known_actions=np.tile(state,(n,1)),rtc_soft=True,
                                  rtc_release='balanced',rtc_cycle_s=.13,rtc_frame_s=1/30)
                result = self.infer([dict(obs=sample,loc_timestamp=0.,ref_timestamp=0)])
                if n:
                    np.testing.assert_array_equal(result['pred_action'][:n,:14],sample['rtc_known_actions'][:,:14])
                    if result['ext'].get('rtc_release') != 'balanced':
                        raise RuntimeError('RTC warm-up failed')
        self.policy.reset('package_a2d')
        print('G1 A + balanced RTC warm-up complete', flush=True)

    def infer(self, sequence):
        if len(sequence) != 1:
            raise ValueError('V2 expects one current observation')
        data = sequence[0]
        obs = data['obs']
        state = np.asarray(obs['state'])
        if state.shape not in ((16,), (20,)) or not np.isfinite(state[:16]).all():
            raise ValueError('V2 state must contain 16 finite arm/gripper values')
        language = obs['language']
        if isinstance(language, str) or len(language) != 1 or not isinstance(language[0], str):
            raise ValueError('V2 language must contain one task string')
        observation = {'observation.state': np.array(state[:16], dtype=np.float32, copy=True),
                       'task': language[0]}
        for source, target in self.CAMERA_KEYS.items():
            observation[target] = self.image_profile.apply(source, obs[source])
        if 'rtc_known_actions' in obs:
            if not hasattr(self.policy, '_prepare_rtc_input'):
                raise RuntimeError('This policy does not support RTC conditioning')
            prefix = np.asarray(obs['rtc_known_actions'], dtype=np.float32)
            if (prefix.ndim != 2 or prefix.shape[1] != 16 or
                    not 0 < len(prefix) < self.chunk_size or not np.isfinite(prefix).all()):
                raise ValueError('Invalid RTC prefix')
            observation['rtc_known_actions'] = prefix.copy()
            if obs.get('rtc_soft', False):
                from server.models.lingbot_v2.soft_join import arm_extension
                observation['rtc_arm_only'] = True
                observation['rtc_soft_arms'] = arm_extension(prefix, self.chunk_size)
        import torch
        with torch.inference_mode():
            response = self.policy.infer(observation)
        # Native unapply maps internal joint slots back to raw 16-D absolute targets.
        # Do not slice the first 16 values from the internal 55-D action tensor.
        actions = np.array(response['action'], dtype=np.float32, copy=True)
        if actions.shape != (self.chunk_size, 16) or not np.isfinite(actions).all():
            raise ValueError(f'V2 actions must be finite with shape ({self.chunk_size}, 16)')
        ext = {}
        if 'rtc_soft_arms' in observation:
            from server.models.lingbot_v2.soft_join import reversal_join
            actions, lengths, reversals = reversal_join(actions, len(prefix), obs.get('rtc_cycle_s'),
                                       obs.get('rtc_frame_s', 1/30), obs.get('rtc_release', 'balanced'))
            ext.update(rtc_release=obs.get('rtc_release','balanced'), rtc_steps=lengths.tolist(),
                       rtc_prefix=len(prefix), rtc_arm_only=True, rtc_reversals=reversals)
        return dict(type='vla_action', pred_action=actions,
                    ref_timestamp=data['ref_timestamp'], loc_timestamp=data['loc_timestamp'], ext=ext)
