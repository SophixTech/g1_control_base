from enum import Enum
from ml_collections import ConfigDict
import os
from pathlib import Path

class ModelType(str, Enum):
    MOCK = 'mock'
    ACT = 'act'
    GR00T_N1 = 'gr00t_n1'
    GR00T_N1_5 = 'gr00t_n1_5'
    GR00T_N1_6 = 'gr00t_n1_6'
    RDT = 'rdt'
    SMOLVLA = 'smolvla'
    GO1 = 'go1'
    PI0 = 'pi0'
    PI05 = 'pi05'
    TAO = 'tao'
    DM05 = 'dm05'
    WALLX = 'wallx'
    LINGBOT_VLA = 'lingbot_vla'
    LINGBOT_ECOT = 'lingbot_ecot'
    LINGBOT_ORI = 'lingbot_ori'
    LINGBOT_NEWARTI = 'lingbot_newarti'
    LINGBOT_V2 = 'lingbot_v2'
    LINGBOT_ECOT_V2 = 'lingbot_ecot_v2'

def get_mock_config():
    """Generate configuration for MOCK model.
    
    Returns:
        ConfigDict: Configuration dictionary containing model path for MOCK.
    """
    config = ConfigDict()
    config.model_path = '/path/to/model'
    return config

def get_gr00t_config():
    """Generate configuration for GR00T model.
    
    Returns:
        ConfigDict: Configuration dictionary containing model path for GR00T.
    """
    config = ConfigDict()
    config.model_path = '/path/to/model'
    config.embodiment_tag = 'a2d'
    config.data_config_key = 'a2d_arms_only'
    return config

def get_act_config():
    """Generate configuration for ACT model.
    
    Returns:
        ConfigDict: Configuration dictionary containing model path for ACT.
    """
    config = ConfigDict()
    config.model_path = '/path/to/model'
    return config

def get_rdt_config():
    """Generate configuration for RDT model.
    
    Returns:
        ConfigDict: Configuration dictionary containing paths for RDT model, config file, vision encoder, and language embeddings.
    """
    config = ConfigDict()
    config.model_path = '/path/to/model'
    config.config_path = '/path/to/config'
    config.vision_encoder_name_or_path = '/path/to/vision_encoder'
    config.lang_embd_path = '/path/to/lang_embds/place_bottle.pt'
    return config

def get_smolvla_config():
    """Generate configuration for RDT model.
    
    Returns:
        ConfigDict: Configuration dictionary containing paths for RDT model, config file, vision encoder, and language embeddings.
    """
    config = ConfigDict()
    config.model_path = '/path/to/model'
    config.root_path = '/path/to/root'
    return config

def get_go1_config():
    cfg = ConfigDict()
    cfg.model_path = "/path/to/model"      # 权重目录

    cfg.exp_path   = "/path/to/exppath" #  能 import evaluate.deploy
    cfg.data_stats_path = cfg.data_stats_path = os.path.join(cfg.model_path, "dataset_stats.json")                  
    return cfg

def get_pi0_config():
    """Generate configuration for pi model.
    
    Returns:
        ConfigDict: Configuration dictionary containing model path for pi.
    """
    config = ConfigDict()
    config.config = 'pi0_a2d'
    config.model_path = '/path/to/model'
    config.is_hand = False
    return config


def get_pi05_config():
    """Generate configuration for pi model.
    
    Returns:
        ConfigDict: Configuration dictionary containing model path for pi.
    """
    config = ConfigDict()
    config.config = 'pi05_a2d'
    config.model_path = '/path/to/model'
    config.is_hand = False
    return config


def get_tao_config():
    """Generate configuration for TAO model.
    
    Returns:
        ConfigDict: Configuration dictionary containing model path for TAO.
    """
    config = ConfigDict()
    config.model_path = '/path/to/model'
    config.embodiment_tag = 'a2d_gripper'

    return config

def get_dm05_config():
    """Generate configuration for the DM0.5 (OpenDM) model.

    Returns:
        ConfigDict: Configuration dictionary for the DM05 in-process policy.
    """
    config = ConfigDict()
    config.model_path = '/path/to/model'
    config.repo_path = '/path/to/repo'
    config.action_mode = 'absolute' # relative | absolute
    config.backend = 'fast'  # 'fast' | 'default' | 'compile'
    config.vision_trt_engine_path = '/path/to/dm05_vision.engine'
    config.diffusion_steps = 10
    config.vision_attn_implementation = 'flash_attention_2'
    config.execute_horizon = 16  # steps actually sent to the robot per cycle
    return config


def get_wallx_config():
    config = ConfigDict()
    config.model_path = '/path/to/model'
    config.repo_path = str(Path(__file__).resolve().parents[2] / 'wall-x')
    config.embodiment_tag = 'a2d_gripper'
    config.device = 'cuda:0'
    config.flow_steps = 10
    return config


def get_lingbot_vla_config():
    """LingBot package_a2d policy; select a matching checkpoint, stats and horizon."""
    config = ConfigDict()
    config.repo_path = str(Path(__file__).resolve().parents[2] / 'lingbot-vla')
    config.model_path = ''  # Explicit hf_ckpt directory; never choose the latest automatically.
    config.norm_path = ''  # Normalization statistics from this checkpoint's training data.
    config.chunk_size = None  # Required: 25 or 50, matching train.chunk_size.
    config.num_denoising_step = 10
    return config


def get_lingbot_ecot_config():
    """Independent ECOT deployment; never inherit the legacy LingBot config."""
    config = ConfigDict()
    config.repo_path = str(Path(__file__).resolve().parents[2] / 'worktrees' / 'branch-ecot')
    config.model_path = ''
    config.norm_path = ''
    config.chunk_size = 50
    config.num_denoising_step = 10
    return config


def get_lingbot_ori_config():
    """Independent ORI deployment; never inherit the legacy LingBot config."""
    config = ConfigDict()
    config.repo_path = str(Path(__file__).resolve().parents[2] / 'ORI-lingbot-vla')
    config.model_path = ''
    config.norm_path = ''
    config.chunk_size = 50
    config.num_denoising_step = 10
    config.image_profile = 'original'
    config.image_mask_enabled = None  # Inherit checkpoint unless explicitly overridden.
    config.image_mask_path = None
    config.image_mask_camera = None
    return config


def get_lingbot_newarti_config():
    """Independent NEWARTI deployment; never inherit the legacy LingBot config."""
    config = ConfigDict()
    config.repo_path = str(Path(__file__).resolve().parents[2] / 'ORI-lingbo-vla-newarti')
    config.model_path = ''
    config.norm_path = ''
    config.chunk_size = 50
    config.num_denoising_step = 10
    config.image_profile = 'original'
    return config


def get_lingbot_v2_config():
    """Independent Qwen3-VL V2 deployment configuration."""
    config = ConfigDict()
    config.repo_path = str(Path(__file__).resolve().parents[2] / 'ORI-lingbot-vlaV2')
    config.model_path = ''
    config.norm_path = ''
    config.chunk_size = 50
    config.num_denoising_step = 10
    config.use_compile = False
    config.image_profile = 'original'
    return config

def get_lingbot_ecot_v2_config():
    """Independent Qwen2.5 ECOT label K/V deployment configuration."""
    config = ConfigDict()
    config.repo_path = str(Path(__file__).resolve().parents[2] / 'worktrees' / 'branch-ecot-v2')
    config.model_path = ''
    config.norm_path = ''
    config.chunk_size = 50
    config.num_denoising_step = 10
    config.image_profile = 'original'
    return config


def get_models_config():
    """Generate configuration for all available VLA models.
    
    This function creates a comprehensive configuration dictionary that includes
    settings for all supported VLA models (GR00T, ACT, RDT) and specifies
    which model type to use by default.
    
    Returns:
        ConfigDict: Configuration dictionary containing:
            - type: Default model type to use
            - gr00t: GR00T model configuration
            - act: ACT model configuration  
            - rdt: RDT model configuration
    """
    config = ConfigDict()
    config.type = ModelType.GR00T_N1_5
    config.mock = get_mock_config()
    config.gr00t = get_gr00t_config()
    config.act = get_act_config()
    config.rdt = get_rdt_config()
    config.go1 = get_go1_config()
    config.smolvla = get_smolvla_config()
    config.pi0 = get_pi0_config()
    config.pi05 = get_pi05_config()
    config.tao = get_tao_config()
    config.dm05 = get_dm05_config()
    config.wallx = get_wallx_config()
    config.lingbot_vla = get_lingbot_vla_config()
    config.lingbot_ecot = get_lingbot_ecot_config()
    config.lingbot_ori = get_lingbot_ori_config()
    config.lingbot_newarti = get_lingbot_newarti_config()
    config.lingbot_v2 = get_lingbot_v2_config()
    config.lingbot_ecot_v2 = get_lingbot_ecot_v2_config()
    return config
