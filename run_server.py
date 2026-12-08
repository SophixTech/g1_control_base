import time
import argparse
import threading
from datetime import datetime
from conf.models_conf import ModelType
from conf.server_conf import get_vla_server_config
from server.core.vla_server import VLAServer
from server.core.zmq_server import ZMQServer
from rich.live import Live
from rich.console import Console
from server.utils.util import create_layout

def get_model(config):
    """Create and return a VLA model instance based on configuration
    
    Args:
        config: Configuration object containing model type and settings
        
    Returns:
        ModelVLA: VLA model instance for the specified type
        
    Raises:
        ValueError: If model type is not supported
    """
    if config.type == ModelType.MOCK:
        from server.models.mock.mock import ModelVLA as MOCK
        return MOCK(config.mock)
    elif config.type == ModelType.ACT:
        from server.models.act import ModelVLA as ACT
        return ACT(config.act)
    elif config.type == ModelType.GR00T_N1:
        from server.models.gr00t.gr00t_n1 import ModelVLA as GR00T_N1
        return GR00T_N1(config.gr00t)
    elif config.type == ModelType.GR00T_N1_5:
        from server.models.gr00t.gr00t_n1_5 import ModelVLA as GR00T_N1_5
        return GR00T_N1_5(config.gr00t)
    elif config.type == ModelType.GR00T_N1_6:
        from server.models.gr00t.gr00t_n1_6 import ModelVLA as GR00T_N1_6
        return GR00T_N1_6(config.gr00t)
    elif config.type == ModelType.RDT:
        from server.models.rdt import ModelVLA as RDT
        return RDT(config.rdt)
    elif config.type == ModelType.SMOLVLA:
        from server.models.smolvla import ModelVLA as SMOLVLA
        return SMOLVLA(config.smolvla)
    elif config.type == ModelType.GO1:
        from server.models.go1 import ModelVLA as GO1
        return GO1(config.go1)
    elif config.type == ModelType.PI0:
        from server.models.openpi.pi0 import ModelVLA as PI0
        return PI0(config.pi0)
    elif config.type == ModelType.PI05:
        from server.models.openpi.pi05 import ModelVLA as PI05
        return PI05(config.pi05)
    elif config.type == ModelType.TAO:
        from server.models.tao import ModelVLA as TAO
        return TAO(config.tao)
    elif config.type == ModelType.DM05:
        from server.models.dm05 import ModelVLA as DM05
        return DM05(config.dm05)
    elif config.type == ModelType.WALLX:
        from server.models.wallx import ModelVLA as WallX
        return WallX(config.wallx)
    elif config.type == ModelType.LINGBOT_VLA:
        from server.models.lingbot_vla import ModelVLA as LingBot
        return LingBot(config.lingbot_vla)
    elif config.type == ModelType.LINGBOT_ECOT:
        from server.models.lingbot_ecot import ModelVLA as LingBotECOT
        return LingBotECOT(config.lingbot_ecot)
    elif config.type == ModelType.LINGBOT_ORI:
        from server.models.lingbot_ori import ModelVLA as LingBotORI
        return LingBotORI(config.lingbot_ori)
    elif config.type == ModelType.LINGBOT_NEWARTI:
        from server.models.lingbot_newarti import ModelVLA as LingBotNewarti
        return LingBotNewarti(config.lingbot_newarti)
    elif config.type == ModelType.LINGBOT_ECOT_V2:
        from server.models.lingbot_ecot_v2 import ModelVLA as LingBotEcotV2
        return LingBotEcotV2(config.lingbot_ecot_v2)
    elif config.type == ModelType.LINGBOT_V2:
        from server.models.lingbot_v2 import ModelVLA as LingBotV2
        return LingBotV2(config.lingbot_v2)
    else:
        raise ValueError("Invalid model type")

def parse_args():
    """Parse command line arguments for VLA Server
    
    Returns:
        argparse.Namespace: Parsed command line arguments
    """
    parser = argparse.ArgumentParser(description='VLA Server')
    
    # Keep only the most commonly used parameters
    parser.add_argument('--model_type', type=str, choices=['mock', 'act', 'gr00t_n1', 'gr00t_n1_5', 'gr00t_n1_6', 'rdt', 'smolvla','go1', 'pi0', 'pi05', 'tao', 'dm05', 'wallx', 'lingbot_vla', 'lingbot_ecot', 'lingbot_ori', 'lingbot_newarti', 'lingbot_v2', 'lingbot_ecot_v2'],
                       help='Model type to use for inference')
    parser.add_argument('--model_path', type=str, help='Path to the model checkpoint')
    parser.add_argument('--repo_path', type=str, help='LingBot source repository')
    parser.add_argument('--norm_path', type=str, help='LingBot training normalization statistics')
    parser.add_argument('--chunk_size', type=int, choices=[25, 50],
                        help='LingBot action horizon; must match the checkpoint')
    parser.add_argument('--num_denoising_step', type=int, help='LingBot denoising iterations')
    parser.add_argument('--use_compile', action='store_true',
                        help='LingBot V2: compile model with PyTorch (slow first inference)')
    parser.add_argument('--image_profile', choices=['original', 'crop_1016'],
                        help='ORI/NEWARTI/V2/ECOT-V2 camera preprocessing (default: original)')
    parser.add_argument('--image-mask-enabled', action=argparse.BooleanOptionalAction, default=None,
                        help='ORI: override checkpoint mask on/off')
    parser.add_argument('--image-mask-path', default=None, help='ORI: mask PNG or row-interval JSON')
    parser.add_argument('--image-mask-camera', choices=['observation.images.cam_high_rgb',
                        'observation.images.cam_left_wrist_rgb', 'observation.images.cam_right_wrist_rgb'],
                        default=None, help='ORI: raw camera feature to mask')
    parser.add_argument('--debug', action='store_true', help='Enable debug mode, disable Live interface')
    
    return parser.parse_args()

def override_config_with_args(config, args):
    """Override configuration with command line arguments
    
    Args:
        config: Original configuration object
        args: Command line arguments
    
    Returns:
        config: Updated configuration object
    """
    # Override model type
    if args.model_type:
        config.models.type = ModelType(args.model_type)
    
    # Override model path
    if args.model_path:
        if config.models.type == ModelType.GR00T_N1 or config.models.type == ModelType.GR00T_N1_5 or config.models.type == ModelType.GR00T_N1_6:
            config.models.gr00t.model_path = args.model_path
        elif config.models.type == ModelType.ACT:
            config.models.act.model_path = args.model_path
        elif config.models.type == ModelType.RDT:
            config.models.rdt.model_path = args.model_path
        elif config.models.type == ModelType.GO1:
            config.models.go1.model_path = args.model_path
        elif config.models.type == ModelType.SMOLVLA:
            config.models.smolvla.model_path = args.model_path
        elif config.models.type == ModelType.PI0:
            config.models.pi0.model_path = args.model_path
        elif config.models.type == ModelType.PI05:
            config.models.pi05.model_path = args.model_path
        elif config.models.type == ModelType.TAO:
            config.models.tao.model_path = args.model_path
        elif config.models.type == ModelType.DM05:
            config.models.dm05.model_path = args.model_path
        elif config.models.type == ModelType.WALLX:
            config.models.wallx.model_path = args.model_path
        elif config.models.type == ModelType.LINGBOT_VLA:
            config.models.lingbot_vla.model_path = args.model_path
        elif config.models.type == ModelType.LINGBOT_ECOT:
            config.models.lingbot_ecot.model_path = args.model_path
        elif config.models.type == ModelType.LINGBOT_ORI:
            config.models.lingbot_ori.model_path = args.model_path
        elif config.models.type == ModelType.LINGBOT_NEWARTI:
            config.models.lingbot_newarti.model_path = args.model_path
        elif config.models.type == ModelType.LINGBOT_ECOT_V2:
            config.models.lingbot_ecot_v2.model_path = args.model_path
        elif config.models.type == ModelType.LINGBOT_V2:
            config.models.lingbot_v2.model_path = args.model_path

    if config.models.type == ModelType.LINGBOT_VLA:
        for key in ('repo_path', 'norm_path', 'chunk_size', 'num_denoising_step'):
            value = getattr(args, key)
            if value is not None:
                config.models.lingbot_vla[key] = value
        # The policy keeps mutable inference state; serialize calls to this one instance.
        config.max_infer_workers = 1

    if config.models.type == ModelType.LINGBOT_ECOT:
        for key in ('repo_path', 'norm_path', 'chunk_size', 'num_denoising_step'):
            value = getattr(args, key)
            if value is not None:
                config.models.lingbot_ecot[key] = value
        config.max_infer_workers = 1

    if config.models.type == ModelType.LINGBOT_ORI:
        for key in ('repo_path', 'norm_path', 'chunk_size', 'num_denoising_step'):
            value = getattr(args, key)
            if value is not None:
                config.models.lingbot_ori[key] = value
        config.max_infer_workers = 1

    if config.models.type == ModelType.LINGBOT_NEWARTI:
        for key in ('repo_path', 'norm_path', 'chunk_size', 'num_denoising_step'):
            value = getattr(args, key)
            if value is not None:
                config.models.lingbot_newarti[key] = value
        config.max_infer_workers = 1

    if config.models.type == ModelType.LINGBOT_V2:
        for key in ('repo_path', 'norm_path', 'chunk_size', 'num_denoising_step'):
            value = getattr(args, key)
            if value is not None:
                config.models.lingbot_v2[key] = value
        config.max_infer_workers = 1

    if config.models.type == ModelType.LINGBOT_ECOT_V2:
        for key in ('repo_path', 'norm_path', 'chunk_size', 'num_denoising_step'):
            value = getattr(args, key)
            if value is not None:
                config.models.lingbot_ecot_v2[key] = value
        config.max_infer_workers = 1

    if args.use_compile:
        if config.models.type != ModelType.LINGBOT_V2:
            raise ValueError('--use_compile is supported only for lingbot_v2')
        config.models.lingbot_v2.use_compile = True

    for key in ('image_mask_enabled', 'image_mask_path', 'image_mask_camera'):
        value = getattr(args, key, None)
        if value is not None:
            if config.models.type != ModelType.LINGBOT_ORI:
                raise ValueError('Image mask options are supported only for lingbot_ori')
            config.models.lingbot_ori[key] = value

    image_profile = getattr(args, 'image_profile', None)
    if image_profile is not None:
        targets = {ModelType.LINGBOT_ORI: 'lingbot_ori',
                   ModelType.LINGBOT_NEWARTI: 'lingbot_newarti',
                   ModelType.LINGBOT_V2: 'lingbot_v2',
                   ModelType.LINGBOT_ECOT_V2: 'lingbot_ecot_v2'}
        if config.models.type not in targets:
            raise ValueError('--image_profile is supported only for lingbot_ori, lingbot_newarti, lingbot_v2 and lingbot_ecot_v2')
        config.models[targets[config.models.type]]['image_profile'] = image_profile

    return config

def main():
    """Main entry point for VLA Server
    
    This script initializes and runs the VLA server with the specified
    configuration and model type.
    """
    args = parse_args()
    # Get default configuration
    config = get_vla_server_config()
    config = override_config_with_args(config, args)
    
    # Initialize server components
    zmq_server = ZMQServer(config.zmq)
    model = get_model(config.models)
    vla_server = VLAServer(config, zmq_server, model)
    
    try:
        # Start server in a separate thread
        server_thread = threading.Thread(target=vla_server.run, daemon=True)
        server_thread.start()
        print(f"Starting VLA Server with model type: {config.models.type}")
        
        console = Console()
        start_time = time.time()
        live = None
        
        if not args.debug:
            # Rich Live display mode
            live = Live(console=console, refresh_per_second=4)
            live.start()
        else:
            print("Debug mode enabled")
        
        # Main display loop
        while getattr(vla_server, 'running', True):
            try:
                time.sleep(0.1)
                info = {'config': config, 'vla_server': vla_server, 'model': model, 'start_time': start_time}
                
                if live is not None:
                    # Update live display
                    layout = create_layout(info, console.size)
                    live.update(layout)
                elif args.debug:
                    # Debug mode: print simple status
                    uptime = time.time() - start_time
                    print(f"Uptime: {uptime:.1f}s, Infer count: {getattr(vla_server, 'infer_count', 0)}, "
                          f"Avg infer time: {getattr(vla_server, 'avg_inference_time', 0):.4f}s")
                    
            except Exception as e:
                if live is not None:
                    console.print(f"Display error: {e}")
                else:
                    print(f"\nDisplay error: {e}")
                time.sleep(1)
    except KeyboardInterrupt:
        print("\nProgram interrupted")
    finally:
        # Stop Live interface if it was started
        if live is not None:
            live.stop()
        vla_server.close()
        print("Server shutdown complete")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
