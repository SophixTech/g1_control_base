import cv2
import time
import logging
import threading
import os
import tempfile
from pathlib import Path
import numpy as np

from queue import Queue, Empty, Full
from typing import Optional
from ml_collections import ConfigDict
from concurrent.futures import ThreadPoolExecutor

from client.utils import misc
from client.utils.util import run_time_decorator
from client.utils.multi_thread_timer import MultiThreadTimer
from client.core.zmq_client import ZMQClient
from client.core.joint_trace import JointTrace
from client.core.g1_recorder import Recorder
from client.core.g1_rtc_archive import CAMERAS
from client.core.mask_preview import HeadMaskPreview
from server.models.lingbot_image_profile import ImageProfile
from client.core.inter_chunk_fuser import InterChunkFuser
from client.core.g1_limits import g1_model_state, limit_predictions
from client.core.intra_chunk_smoother import IntraChunkSmoother
from client.core.realtime_data_manager import RealtimeDataManager
from client.core.task_language_manager import TaskLanguageManager
from client.core.visualize_server import VisualizeServer
from client.core.data_record_manager import DataRecordManager
from client.core.shared_memory_manager import SharedMemoryManager
from client.robots.base_robot import RobotBase


class VLAClient:
    """VLA (Vision-Language-Action) Client for real-time robot control.
    
    This class manages the complete pipeline for VLA-based robot control, including:
    - Observation data collection from robot sensors
    - Communication with VLA inference server
    - Trajectory generation and fitting
    - Real-time robot control
    - Data recording for dataset creation

    Core functionalities and key methods include:
    - Pipeline Management: `start()`, `pause()`, `resume()`, and `close()` to control the lifecycle of observation, inference, control, and visualization threads.
    - Data Recording: `start_recording()`, `stop_recording()`, and `pause_recording()` for capturing observation and action data to build datasets.
    - Task Management: `reset_task()` and `reset_sub_task()` to handle language instructions and task progression.
    - Status Monitoring: Properties like `thread_status`, `runtime_status`, and `server_status` to monitor the real-time state of the system.

    Example:
        >>> config = load_config("config.yaml")
        >>> robot = MyRobot()
        >>> client = VLAClient(
        ...     config=config,
        ...     realtime_data_manager=rdm,
        ...     inter_chunk_fuser=fuser,
        ...     intra_chunk_smoother=smoother,
        ...     task_language_manager=task_mgr,
        ...     vla_zmq_client=zmq_client,
        ...     robot=robot
        ... )
        >>> client.start()
        >>> client.start_recording()
        >>> # ... perform robot tasks ...
        >>> client.stop_recording()
        >>> client.close()

    Args:
        config (ConfigDict): Configuration dictionary containing all system parameters.
        realtime_data_manager (RealtimeDataManager): Real-time data manager for handling observation and action data.
        inter_chunk_fuser (InterChunkFuser): Inter-chunk fuser for blending consecutive action chunks smoothly.
        intra_chunk_smoother (IntraChunkSmoother): Intra-chunk smoother for action smoothing and fitting within a single chunk.
        task_language_manager (TaskLanguageManager): Manager for handling task language instructions and sub-task progression.
        vla_zmq_client (ZMQClient): ZMQ client for communication with the VLA inference server.
        robot (RobotBase): Robot interface for observation collection and action execution.

    Notes:
        - Threading: This class internally manages multiple threads (observation, inference, control, and visualization). Ensure thread-safe operations when accessing shared resources externally.
        - Resource Cleanup: It is crucial to call `close()` to properly stop all running threads, close ZMQ connections, and release system resources before the object is destroyed to prevent zombie threads and memory leaks.
        - Network Dependency: Real-time inference heavily depends on the connection quality with the VLA server. Network latency or timeouts may cause the control loop to drop frames or pause temporarily.
    """
    def __init__(self, config: ConfigDict,
                realtime_data_manager: RealtimeDataManager,
                inter_chunk_fuser: InterChunkFuser,
                intra_chunk_smoother: IntraChunkSmoother,
                task_language_manager: TaskLanguageManager,
                vla_zmq_client: ZMQClient,
                robot: RobotBase):
        """
        Initialize the controller/manager instance with required configurations and components.

        Args:
            config (ConfigDict): The main configuration dictionary for the system.
            realtime_data_manager (RealtimeDataManager): Manager for handling real-time data streams.
            inter_chunk_fuser (InterChunkFuser): Fuser for integrating data across different chunks.
            intra_chunk_smoother (IntraChunkSmoother): Smoother for processing data within a single chunk.
            task_language_manager (TaskLanguageManager): Manager for handling task-level language instructions.
            vla_zmq_client (ZMQClient): ZeroMQ client for Vision-Language-Action (VLA) model communication.
            robot (RobotBase): The base robot instance to be controlled.
        """
        self.logger = logging.getLogger(__name__)
        self.config = config
        self.realtime_data_manager = realtime_data_manager
        self.inter_chunk_fuser = inter_chunk_fuser
        self.intra_chunk_smoother = intra_chunk_smoother
        self.task_language_manager = task_language_manager
        self.vla_zmq = vla_zmq_client
        self.robot = robot
        self.live_rtc = None
        policy_mode = os.getenv('G1_POLICY_MODE', 'a')
        if policy_mode not in ('a', 'rtc'):
            raise ValueError('G1_POLICY_MODE must be a or rtc')
        if policy_mode == 'rtc':
            from client.core.g1_rtc_live import LiveRTC
            join = self._local_join_options()
            if not join or join[-1] is None or self.robot.rtc_history is None:
                raise ValueError('Balanced RTC requires the G1 Smooth A worker')
            self.live_rtc = LiveRTC(self.robot.rtc_history)
        self.logger.info('G1 inference mode: %s', policy_mode)
        if hasattr(robot, 'set_policy_period_ms'):
            robot.set_policy_period_ms(self.config.controller.period)
        self.intra_chunk_smoother.set_action_layout(action_layout=self.robot.config.action_layout)
        # Initialize the dataset writer with the provided recording configuration
        self.shared_memory_manager = SharedMemoryManager(ring_size=30)
        self.data_record_manager = DataRecordManager(record_config=self.config.record)
        # Create visualization WebSocket server for live image and trajectory updates
        self.visualize_server = VisualizeServer(visualize_config=self.config.visualize)
        self.is_running = False
        self.is_observe_thread_running = False
        self.is_inference_thread_running = False
        self.is_control_thread_running = False
        
        # Define image preprocess function
        self.update_preprocess_func()
        self.preview_image_profile = ImageProfile(os.environ.get("OPEN_RAIL_PREVIEW_IMAGE_PROFILE", "original"))
        self.set_mask_preview(self.config.visualize.get('head_mask_preview_enabled', False),
                              self.config.visualize.get('head_mask_preview_path', ''))

        self.observe_thread = threading.Thread(target=self._observe_thread_fun, daemon=True)
        self.process_observe_thread = threading.Thread(target=self._process_observe_thread_fun, daemon=True)
        self.inference_thread = threading.Thread(target=self._inference_thread_fun, daemon=True)
        self.control_thread_timer = MultiThreadTimer(self.config.controller.period, self._control_thread_fun)
        # self.visualize_thread_timer = MultiThreadTimer(self.config.controller.period, self._visualize_thread_fun)

        self.show_thread_lock = threading.Lock()
        self._inference_execution_lock = threading.Lock()
        self._control_execution_lock = threading.Lock()

        # Raw observation queue: no frame dropping in VLA client pipeline.
        self._raw_observe_queue = Queue(maxsize=2)
        self._raw_observe_shm_cache = {}

        # Shared thread pool for image encoding (avoid per-frame pool creation overhead)
        self._img_executor = ThreadPoolExecutor(max_workers=3, thread_name_prefix="img_enc")

        # Inference variables
        self.set_observe_period(speed=self.config.controller.speed)
        self._request_id = 0
        self.inference_error = None
        self.inference_error_count = 0

        # Information for monitoring current action and state (left arm 7 + right arm 7 + left gripper 1 + right gripper 1)
        self.image_process_time = 0.0
        self.current_prob_progress = 0.0
        # self.info_obs, self.info_act = {}, {}
        self.camera_shape_dict = None
        self.joint_trace = None
        self._trace_command_id = 0
        self._last_empty = 0
        trace_joint = os.environ.get('OPEN_RAIL_TRACE_JOINT')
        robot_type = getattr(getattr(self.config, 'robots', None), 'type', None)
        if (trace_joint is None and os.environ.get('G1_DIAGNOSTICS') == '1'
                and getattr(robot_type, 'value', robot_type) == 'agibot_g1'):
            try:
                root = Path(os.environ.get('G1_LOG_DIR', 'logs/g1_diagnostics')).resolve()
                directory = root / f'run-{time.time_ns()}'
                self.joint_trace = Recorder(directory, 'client')
                self.robot.configure_joint_trace(str(directory), 'all')
                self.diagnostic('session_config', policy_mode=policy_mode, control_period_ms=self.config.controller.period,
                                raw_fps=self.config.controller.raw_fps, speed=self.config.controller.speed,
                                intra_chunk=self.config.intra_chunk.intra_chunk_mode,
                                inter_chunk=self.config.inter_chunk.inter_chunk_mode,
                                infer_timeout_ms=self.config.vla_zmq.infer_timeout)
                self.logger.info('G1 diagnostics: %s', directory)
            except Exception:
                self.logger.exception('Full diagnostics unavailable')
                if self.joint_trace:
                    self.joint_trace.close()
                self.joint_trace = None
        elif trace_joint is not None:
            if not hasattr(self.robot, 'configure_joint_trace'):
                raise ValueError('Joint tracing currently requires the G1 robot adapter')
            root = Path(os.environ.get('OPEN_RAIL_TRACE_DIR', 'logs/joint_traces')).resolve()
            root.mkdir(parents=True, exist_ok=True)
            directory = tempfile.mkdtemp(prefix=time.strftime('%Y%m%d_%H%M%S_'), dir=root)
            self.joint_trace = JointTrace(directory, 'client', int(trace_joint))
            try:
                self.robot.configure_joint_trace(directory, int(trace_joint))
            except Exception:
                self.joint_trace.close()
                raise
            self.logger.info('Joint trace enabled: %s (joint %s)', directory, trace_joint)
        self.control_thread_timer.start()
        self.logger.info('VLAClient initialized.')

    ######################### VLAClient APIs #########################
    def diagnostic(self, event, **fields):
        trace = getattr(self, 'joint_trace', None)
        if getattr(trace, 'full', False):
            trace.record(event, **fields)

    def start_observe(self):
        """
        Starts the observation process by activating the observation thread.

        This method sets the running and observation thread flags to True, and starts the observation thread if it is not currently alive.

        Returns:
            None
        """
        self.is_running = True
        self.is_observe_thread_running = True
        if not self.observe_thread.is_alive():
            self.observe_thread.start()
        if not self.process_observe_thread.is_alive():
            self.process_observe_thread.start()
        self.logger.info('VLAClient observe thread started.')
        self.diagnostic('observe_started')

    def stop_observe(self):
        self.is_observe_thread_running = False
        self.logger.info('VLAClient observe thread stopped.')
        self.diagnostic('observe_stopped')

    def start_inference(self):
        self.is_running = True
        if not self.inference_thread.is_alive():
            # A terminated Python Thread cannot be started a second time.
            if self.inference_thread.ident is not None:
                self.inference_thread = threading.Thread(target=self._inference_thread_fun, daemon=True)
            self.is_inference_thread_running = True
            try:
                self.inference_thread.start()
            except Exception:
                self.is_inference_thread_running = False
                raise
        else:
            self.is_inference_thread_running = True
        self.logger.info('VLAClient inference thread started.')
        self.diagnostic('inference_started')

    def stop_inference(self):
        self.is_inference_thread_running = False
        self.realtime_data_manager.interrupt_wait_for_next()
        self.logger.info('VLAClient inference thread stopped.')
        self.diagnostic('inference_stopped')

    def start_control(self):
        self.is_running = True
        with self._control_execution_lock:
            if self.is_control_thread_running:
                return
            prepare_policy_control = getattr(self.robot, 'prepare_policy_control', None)
            if prepare_policy_control is not None:
                try:
                    prepare_policy_control()
                except Exception as exc:
                    self.diagnostic('control_start_error', error=str(exc))
                    raise
            resume_controls = getattr(self.robot, 'resume_controls', None)
            if resume_controls is not None:
                resume_controls()
            if getattr(self, 'live_rtc', None):
                self.live_rtc.plan = None
                self.live_rtc.latency.samples.clear()
                self._rtc_request_ns = None
            self.is_control_thread_running = True
            if getattr(self, 'joint_trace', None):
                self.joint_trace.record('control_start')
        if not self.control_thread_timer.is_alive():
            self.control_thread_timer.start()
        # start new task in task_language manager for auto mode
        self.task_language_manager.new_task()

    def stop_control(self):
        with self._control_execution_lock:
            self.is_control_thread_running = False
            if getattr(self, 'joint_trace', None):
                self.joint_trace.record('control_stop')
            pause_controls = getattr(self.robot, 'pause_controls', None)
            if pause_controls is not None:
                pause_controls()
            else:
                clear_control_actions = getattr(self.robot, 'clear_control_actions', None)
                if clear_control_actions is not None:
                    clear_control_actions()
        self.realtime_data_manager.interrupt_wait_for_next()
    
    def set_control_period(self, period) -> None:
        if hasattr(self.robot, 'set_policy_period_ms'):
            self.robot.set_policy_period_ms(period)
        self.control_thread_timer.set_interval(period)
        if getattr(self, 'joint_trace', None):
            self.joint_trace.record('control_period_applied', period_ms=float(period))
        # self.visualize_thread_timer.set_interval(period)
    
    def set_observe_period(self, speed) -> None:
        self.observe_period = 1.0 / speed / self.config.controller.raw_fps
        if getattr(self, 'joint_trace', None):
            self.joint_trace.record('speed_applied', speed=float(speed), raw_period_s=self.observe_period)
        # print(f"Debug: control speed = {speed}")
    
    def _stop_control_thread_on_error(self):
        self.stop_control()
        if self.control_thread_timer.is_alive():
            self.control_thread_timer.stop(timeout=1.0)

    def start_visualize(self):
        self.visualize_server.start_server()
        # if not self.visualize_thread_timer.is_alive():
        #     self.visualize_thread_timer.start()
    def stop_visualize(self):
        self.visualize_server.stop_server()
        # if self.visualize_thread_timer.is_alive():
        #     self.visualize_thread_timer.stop(timeout=1.0)

    def start(self):
        """Start the VLA client and all associated threads.

        This method initializes and starts the observation, control, and inference
        threads for real-time robot operation. It uses thread locks to ensure
        thread-safe startup and begins the main control loop.
        """
        self.is_running = True

        self.start_observe()
        self.start_inference()
        self.start_control()
        self.start_visualize()

        self.logger.info('VLA client started.')

    def pause(self):
        """Pause observation, inference and control without releasing resources."""
        self.stop_observe()
        self.stop_inference()
        self.stop_control()
        self.stop_visualize()
        self.logger.info('VLA client paused.')

    def resume(self):
        """Resume observation, inference and control."""
        if self.is_observe_thread_running and self.is_inference_thread_running and self.is_control_thread_running:
            return
        # self._inference_first()
        self.start_observe()
        self.start_inference()
        self.start_control()
        self.start_visualize()
        self.logger.info('VLA client resumed.')

    def stop(self):
        self.stop_observe()
        self.stop_inference()
        self.stop_control()
        self.stop_visualize()
        # A stopped inference flag does not interrupt an in-flight request.
        # Drain that step before clearing its timing markers and action data.
        with self._inference_execution_lock:
            self.image_process_time = 0.0
            self.task_language_manager.reset()
            self.realtime_data_manager.clear()
            self._clear_raw_observe_queue()
        with self.show_thread_lock:
            self.current_prob_progress = 0.0
        self.logger.info('VLA client stopped.')
        # TODO: Robot reset

    def start_recording(self) -> str:
        # self._update_camera_shape()
        self.config.record.switch = True
        while self.camera_shape_dict is None:
            time.sleep(0.01)
        task_dir = self.data_record_manager.start_recording(task_id=self.config.language.task_id, 
                                                        sub_task_id=self.config.language.sub_task_id,
                                                        camera_shape=self.camera_shape_dict)
        return task_dir

    def stop_recording(self):
        self.config.record.switch = False
        self.data_record_manager.stop_recording()

    def pause_recording(self):
        if self.config.record.switch:
            self.data_record_manager.pause_recording()

    def resume_recording(self):
        if self.config.record.switch:
            self.data_record_manager.resume_recording()
    
    def reset_sub_task(self):
        self.task_language_manager.reset_sub_task()

    def reset_task(self):
        self.task_language_manager.new_task()

    def delete_recording_item(self, episode_id: Optional[str] = None, record_id: Optional[int] = None):
        if episode_id is not None:
            return self.data_record_manager.lerobot_recorder.delete_episode(episode_id=episode_id)
        if record_id is not None:
            return self.data_record_manager.eval_recorder.delete_record(record_id=record_id)

    def close(self):
        """Close the VLA client and clean up all resources.
        
        This method performs a complete shutdown of the VLA client by:
        - Stopping all running threads with timeouts
        - Closing dataset recording if enabled
        - Closing ZMQ client connections
        - Stopping visualization components
        - Cleaning up all allocated resources
        """
        self.stop_control()
        self.is_observe_thread_running = False
        self.is_inference_thread_running = False
        self.is_control_thread_running = False
        self.is_running = False
        
        if self.observe_thread.is_alive():
            self.observe_thread.join(timeout=1.0)
        if self.process_observe_thread.is_alive():
            self.process_observe_thread.join(timeout=1.0)
        if self.inference_thread.is_alive():
            self.inference_thread.join(timeout=1.0)

        # Stop and join timer threads
        if self.control_thread_timer.is_alive():
            self.control_thread_timer.stop(timeout=1.0)
        # if self.visualize_thread_timer.is_alive():
        #     self.visualize_thread_timer.stop(timeout=1.0)
        
        self._clear_raw_observe_queue()
        SharedMemoryManager.close_reader(self._raw_observe_shm_cache)
        self._img_executor.shutdown(wait=False)

        self.data_record_manager.close()
        self.shared_memory_manager.close()
        self.vla_zmq.close()
        self.robot.close()
        if getattr(self, 'joint_trace', None):
            self.joint_trace.close()
        self.visualize_server.stop_server()

        self.logger.info('VLA client closed.')

    def reset(self):
        # Prevent an in-flight inference from publishing stale actions or timing
        # measurements after Reset clears the data manager.
        with self._inference_execution_lock:
            self.realtime_data_manager.clear()
            self._clear_raw_observe_queue()
            self.image_process_time = 0.0

    @property
    def thread_status(self):
        return {
            "observe_running": self.is_observe_thread_running,
            "inference_running": self.is_inference_thread_running and self.inference_thread.is_alive(),
            "inference_thread_alive": self.inference_thread.is_alive(),
            "control_running": self.is_control_thread_running,
        }

    @property
    def runtime_status(self):
        status = {
            "img_proc_time": self.image_process_time,
            "current_prob_progress": self.current_prob_progress,
            "inference_error": self.inference_error,
            "inference_error_count": self.inference_error_count,
        }
        trace = getattr(self, 'joint_trace', None)
        status['joint_trace'] = trace.status if trace else None
        status['g1_policy'] = self.live_rtc.status if getattr(self, 'live_rtc', None) else {'mode':'a'}
        status.update(self.realtime_data_manager.runtime_status)
        return status

    @property
    def language_status(self):
        return self.task_language_manager.status
    
    @property
    def server_status(self):
        return self.vla_zmq.status

    ####################========== VLA Client Inline functions ==========####################

    # def _update_camera_shape(self) -> dict:
    #     """Pop one observation from RDM and update recorder camera shapes by runtime image size."""
    #     if not hasattr(self, "data_record_manager") or self.data_record_manager is None:
    #         self.logger.warning("data_record_manager is not initialized, skip update_camera_shape.")
    #         return {}

    #     # print(f"Debug: camera_shape_dict: {camera_shape_dict}")
    #     self.data_record_manager.update_camera_shape_dict(self.camera_shape_dict)
    #     self.logger.info(f"Update camera shape from runtime observation: {self.camera_shape_dict}")
    #     return self.camera_shape_dict

    def _clear_raw_observe_queue(self):
        while True:
            try:
                self._raw_observe_queue.get_nowait()
                self._raw_observe_queue.task_done()
            except Empty:
                break

    def _observe_thread_fun(self):
        """Observation producer thread.

        This thread only retrieves observations from robot and enqueues them,
        so retrieval cadence is not blocked by image processing/encoding cost.
        """
        retrieve_try_num = 1.0
        while self.is_running:
            if not self.is_observe_thread_running:
                time.sleep(0.1)
                continue
            else:
                time.sleep(0.01/retrieve_try_num)
                retrieve_try_num = retrieve_try_num + 1.0

            observations = self.robot.retrieve_observation()
            if observations is not None:
                if self.camera_shape_dict is None:
                    cam_items = [(key, value) for key, value in observations.items() if 'cam.' in key]
                    if cam_items:
                        self.camera_shape_dict = {key: img.shape for key, img in cam_items}
                        camera_dtype_dict = {key: img.dtype for key, img in cam_items}
                        self.shared_memory_manager.init_pool(
                            self.camera_shape_dict,
                            camera_dtypes=camera_dtype_dict,
                        )
                encoded_observations = self.shared_memory_manager.encode_observation(observations)
                try:
                    self._raw_observe_queue.put_nowait(encoded_observations)
                except Full:
                    try:
                        self._raw_observe_queue.get_nowait()
                        self._raw_observe_queue.task_done()
                    except Empty:
                        pass
                    self._raw_observe_queue.put_nowait(encoded_observations)
                retrieve_try_num = 1.0

    def _process_observe_thread_fun(self):
        """Observation consumer thread.

        This thread processes raw observations and pushes processed data to RDM/recorder.
        No frame dropping is applied in this queue pipeline.
        """
        while self.is_running:
            if not self.is_observe_thread_running:
                time.sleep(0.001)
                continue
            try:
                observations = self._raw_observe_queue.get(timeout=0.01)
            except Empty:
                continue

            try:
                decoded_observations = SharedMemoryManager.decode_observation(observations, self._raw_observe_shm_cache)
                if decoded_observations is None:
                    continue
                infer_data, encoded_imgs = self._process_data(decoded_observations)
                if not self.realtime_data_manager.add_observe_data(
                    infer_data,
                    source_time=decoded_observations.get('_worker_publish_time'),
                ):
                    continue
                self.visualize_server.update_image_data(self._preview_images(encoded_imgs))
                # record_data = self.shared_memory_manager.encode_observation(record_data)

                if self.config.record.switch:
                    packet_descriptors = observations.to_observation_descriptors()
                    record_data = {
                        **infer_data,
                        'obs': {
                            **{
                                camera_name: payload
                                for camera_name, payload in packet_descriptors.items()
                                if str(camera_name).startswith('cam.')
                            },
                            'state': infer_data['obs']['state'],
                            'language': infer_data['obs']['language'],
                        },
                    }
                    runtime_config = {
                        'mode': self.config.rdm.mode,
                        'wait_time': self.config.controller.wait_time,
                        'control_period': self.config.controller.period,
                        'control_speed': self.config.controller.speed,
                        'inter_chunk_mode': self.config.inter_chunk.inter_chunk_mode,
                        'intra_chunk_mode': self.config.intra_chunk.intra_chunk_mode,
                    }
                    extra_info = {
                        'runtime_status': self.runtime_status,
                        'language_status': self.language_status,
                        'server_status': self.server_status,
                        'runtime_config': runtime_config
                    }
                    self.data_record_manager.add_observation_async(
                        observation=record_data,
                        extra_info=extra_info,
                        timestamp=time.perf_counter())
            finally:
                self._raw_observe_queue.task_done()
    
    def _inference_thread_fun(self):
        consecutive_errors = 0
        while self.is_running:
            if not self.is_inference_thread_running:
                time.sleep(0.001)
                continue

            try:
                with self._inference_execution_lock:
                    if not self.is_inference_thread_running:
                        continue
                    if self.realtime_data_manager.infer_count == 0:
                        self._inference_first()
                    else:
                        self._inference_step()

                consecutive_errors = 0
                self.inference_error = None
                if self.is_inference_thread_running:
                    self.realtime_data_manager.wait_for_next(
                        mode=self.config.rdm.mode if self.is_control_thread_running else 'async',
                        wait_time=self.config.controller.wait_time / 1000,
                    )
            except Exception as exc:
                self.diagnostic('inference_error', error=str(exc))
                consecutive_errors += 1
                self.inference_error_count += 1
                self.inference_error = f'{type(exc).__name__}: {exc}'
                self.logger.exception('Inference step failed; clearing stale actions and retrying')
                self.stop_control()
                with self._inference_execution_lock:
                    self.realtime_data_manager.clear()
                time.sleep(min(0.1 * 2 ** min(consecutive_errors - 1, 4), 1.6))
            # print(f'\rInference count: {self.realtime_data_manager.infer_count}, current infer time: {self.realtime_data_manager.start_intra_traj_marker-self.realtime_data_manager.start_infer_marker:.4f}s, current traj time: {self.realtime_data_manager.start_ctrl_marker-self.realtime_data_manager.start_intra_traj_marker:.4f}s', end='', flush=True)
            # symbol = '=' * 10
    def _control_thread_fun(self):
        if not self.is_control_thread_running:
            if self.visualize_server.vis_global_step % 5 == 0:
                current_state = getattr(self.robot, 'current_state', None) if self.is_observe_thread_running else None
                action_fitted, action_raw, vel_fitted, acc_fitted = self.realtime_data_manager.get_action_fitted(mode='visualize') if self.is_inference_thread_running else (None, None, None, None)
                self.visualize_server.update_chart_data(
                    action_fitted=action_fitted,
                    vel_fitted=vel_fitted,
                    acc_fitted=acc_fitted,
                    action_raw=action_raw,
                    current_state=current_state,
                    observe_period=self.observe_period / 1000,
                    control_period=self.config.controller.period / 1000
                    )
            else:
                self.visualize_server.vis_global_step += 1
        else:
            try:
                # Serialize action retrieval and submission with stop/start.
                # A timer callback from before Pause cannot submit an old action
                # after Reset or after controls are re-enabled on Resume.
                with self._control_execution_lock:
                    if not self.is_control_thread_running:
                        return
                    trace = getattr(self, 'joint_trace', None)
                    trace_context = None
                    if trace or getattr(self.robot, '_robot_type', None) == 'agibot_g1':
                        sample, trace_context = self.realtime_data_manager.get_action_fitted(with_trace=True)
                        action_fitted, action_raw, vel_fitted, acc_fitted = sample
                    else:
                        action_fitted, action_raw, vel_fitted, acc_fitted = self.realtime_data_manager.get_action_fitted()
                    if action_fitted is None and getattr(trace, 'full', False):
                        now = time.monotonic()
                        if now-self._last_empty > 0.5:
                            trace.record('empty_action')
                            self._last_empty = now
                    if action_fitted is not None:
                        delay_steps = int(getattr(self.config.controller, 'gripper_delay_steps', 0))
                        delay_options = {}
                        join = trace_context.get('local_join') if trace_context else None
                        if join is not None:
                            slope = np.zeros(14) if trace_context['held_last'] else vel_fitted[:14].copy()
                            acceleration = np.zeros(14) if trace_context['held_last'] else acc_fitted[:14].copy()
                            delay_options['local_motion'] = (join, slope, acceleration)
                        if delay_steps:
                            delay_options['gripper_delay_s'] = delay_steps * self.observe_period
                        if trace:
                            self._trace_command_id += 1
                            trace_context.update(command_id=self._trace_command_id,
                                                 submit_ns=time.perf_counter_ns())
                            trace.record('command_submit', **trace_context,
                                         **(dict(target=action_fitted.copy(), raw=action_raw.copy(),
                                                 velocity=vel_fitted.copy(), acceleration=acc_fitted.copy())
                                            if getattr(trace, 'full', False) else {}),
                                         q=float(action_fitted[trace.joint]),
                                         planned_velocity=float(vel_fitted[trace.joint]),
                                         planned_acceleration=float(acc_fitted[trace.joint]))
                            self.robot.control_robot(action_fitted, trace_context=trace_context, **delay_options)
                        else:
                            self.robot.control_robot(action_fitted, **delay_options)
            except Exception as exc:
                self._stop_control_thread_on_error()
                self.diagnostic('control_error', error=str(exc))
                self.logger.error("Robot control failed: %s", exc)
                raise

            if action_fitted is not None:
                # with self.show_thread_lock:
                    # self.info_current_action = action_fitted.tolist() if hasattr(action_fitted, 'tolist') else list(action_fitted)
                
                if self.config.record.switch:
                    self.data_record_manager.add_action_async(action_fitted, time.perf_counter())
                
                # with self.show_thread_lock:
                #     self.info_act['action'] = action_fitted.shape

            # Only use alignment processing if prob_progress array length > 1
            prob_progress = self.realtime_data_manager.get_prob_progress()
            if prob_progress is not None:
                with self.show_thread_lock:
                    self.current_prob_progress = prob_progress
                # print(f"current prob_progress: {prob_progress}")
                if self.config.language.auto_mode == True:
                    # Automatically switch language instruction based on prob_progress changes
                    self.task_language_manager.add_task_progress(progress=prob_progress)
                    self.task_language_manager.try_advance_subtask()

            if self.visualize_server.vis_global_step % 5 == 0:
                current_state = getattr(self.robot, 'current_state', None)
                self.visualize_server.update_chart_data(
                    action_fitted=action_fitted,
                    vel_fitted=vel_fitted,
                    acc_fitted=acc_fitted,
                    action_raw=action_raw,
                    current_state=current_state,
                    observe_period=self.observe_period / 1000,
                    control_period=self.config.controller.period / 1000
                    )
            else:
                self.visualize_server.vis_global_step += 1

    # def _visualize_thread_fun(self):
    #     # Send state data to visualization server for live plotting when control thread is not running
    #     if not self.is_control_thread_running:
    #         current_state = getattr(self.robot, 'current_state', None) if self.is_observe_thread_running else None
    #         action_fitted, action_raw, vel_fitted, acc_fitted = self.realtime_data_manager.get_action_fitted(mode='visualize') if self.is_inference_thread_running else (None, None, None, None)
    #         self.visualize_server.update_chart_data(
    #             action_fitted=action_fitted,
    #             vel_fitted=vel_fitted,
    #             acc_fitted=acc_fitted,
    #             action_raw=action_raw,
    #             current_state=current_state,
    #             observe_period=self.observe_period / 1000,
    #             control_period=self.config.controller.period / 1000
    #             )
    def _local_join_options(self):
        if (getattr(self.robot, '_robot_type', None) != 'agibot_g1'
                or self.config.inter_chunk.inter_chunk_mode != 'smooth_velocity'):
            return None
        cfg = self.config.inter_chunk.smooth_velocity
        gains = (float(cfg.k_p), float(cfg.k_d), float(cfg.kf_vel), float(cfg.kf_acc))
        return (float(self.config.controller.period) / 1000.,
                float(cfg.get('max_vel', 3.)), float(cfg.get('max_acc', 10.)),
                float(cfg.get('window_ms', 60.)) / 1000.,
                gains if cfg.get('g1_full_pd', True) else None)

    @run_time_decorator
    def _inference_first(self):
        """First inference step, which initializes the control pipeline.
        
        This method performs the initial inference that sets up the control system:
        - Waits for robot stabilization after reset
        - Retrieves fresh observation data
        - Performs VLA inference to get action predictions
        - Initializes trajectory fitting and control timestamps
        - Sets up the fitted action chunk for control
        """
        # Wait for observation changes after reset, then retrieve fresh obs for inference
        # observations, cnt = None, 0
        # while observations is None or cnt < 3:
        #     # time.sleep(0.2)
        #     self.realtime_data_manager.clear()
        #     observations = self.robot.retrieve_observation()
        #     cnt += 1

        # if observations is not None:
        #     self.realtime_data_manager.clear()
        #     data = self._process_data(observations)
        #     self.realtime_data_manager.add_observe_data(data)
            # Clear action data to ensure fresh action retrieval
        
        # Get observation data (thread-safe function, no lock needed)
        data = self.realtime_data_manager.pop_observe_data(num_samples = 1 if not self.config.vision.history_frame else 2)
        if data is not None:
            # Record inference start timestamp for control timestamp updates
            self.realtime_data_manager.set_infer_time_marker()
            
            # Send data for inference and wait for results
            result = self._request_inference(data, timeout_ms=self.config.vla_zmq.infer_timeout * 4)
            if result is None or 'data' not in result:
                # print("Debug: infer first timeout.")
                return
            # Record trajectory fitting timestamp
            avg_infer_time = result.get('meta', {}).get('avg_infer_time', 0.0)
            self.realtime_data_manager.set_intra_traj_time_marker()
            self.realtime_data_manager.add_infer_count()

            action_data = result['data']
            
            # Get current data timestamp and update timestamps
            action_chunk, timestamp_chunk, loc_timestamp = self._process_action_chunk(action_data)
            self.realtime_data_manager.set_observe_time_marker(loc_timestamp)
            
            # Add action data (thread-safe function, no lock needed)
            self.realtime_data_manager.set_init_observe_timestamp(timestamp=timestamp_chunk[0])
            self.realtime_data_manager.update_action_chunk_raw(action_chunk, timestamp_chunk)

            timestamps, action_chunk = self.realtime_data_manager.pop_action_chunk(time_offset=0.0)
            prob_progress = self._parse_prob_progress(action_data)
            action_chunk_fitted, vel_chunk_fitted, acc_chunk_fitted, timestamps_fitted, task_progress_fitted = self.intra_chunk_smoother.process(
                timestamps,
                action_chunk,
                time_step=self.config.controller.period,
                task_progress=prob_progress,
                joint_indices=self.robot.get_joint_indices(),
                step_indices=self.robot.get_step_indices())

            self.realtime_data_manager.set_inter_traj_time_marker()
            target_chunk_index = self.realtime_data_manager.get_start_chunk_index(timestamps_fitted)
            # currt_action, currt_vel, currt_acc = self.realtime_data_manager.get_current_state()
            if getattr(self.joint_trace, 'full', False):
                self.diagnostic('intra_chunk', **action_data.get('_trace', {}),
                                target_index=int(target_chunk_index), grid_s=timestamps_fitted.copy(),
                                positions=action_chunk_fitted.copy(), velocity=vel_chunk_fitted.copy(),
                                acceleration=acc_chunk_fitted.copy())
            local_join = self._local_join_options()
            action_chunk_smoothed, vel_chunk_smoothed, acc_chunk_smoothed, target_chunk_index = self.inter_chunk_fuser.process(
                defer_to_worker=local_join is not None,
                next_action_chunk=action_chunk_fitted,
                next_vel_chunk=vel_chunk_fitted,
                next_acc_chunk=acc_chunk_fitted,
                next_timestamps=timestamps_fitted,
                target_chunk_index=target_chunk_index,
                currt_action=None,
                currt_vel=None,
                currt_acc=None,
                joint_indices=None,
                step_indices=None,
            )
            if getattr(self.joint_trace, 'full', False):
                self.diagnostic('inter_chunk', **action_data.get('_trace', {}),
                                deferred_to_sdk=local_join is not None,
                                target_index=int(target_chunk_index), control=self.is_control_thread_running,
                                positions=action_chunk_smoothed.copy(), velocity=vel_chunk_smoothed.copy(),
                                acceleration=acc_chunk_smoothed.copy())
            # Record control timestamp
            self.realtime_data_manager.set_control_time_marker()
            self.realtime_data_manager.update_action_chunk_fitted(
                action_chunk_smoothed=action_chunk_smoothed,
                vel_chunk_smoothed=vel_chunk_smoothed,
                acc_chunk_smoothed=acc_chunk_smoothed,
                timestamps_smoothed=timestamps_fitted,
                target_chunk_index=target_chunk_index,
                prob_progress=task_progress_fitted,
                step_indices=self.robot.get_step_indices(),
                gripper_offset=self.config.controller.gripper_offset,
                trace_context=action_data.get('_trace'), local_join=local_join,
            )

            # Compute average inference and trajectory fitting times
            self.realtime_data_manager.compute_avg_comm_infer_time()
            self.realtime_data_manager.compute_avg_intra_traj_time()
            self.realtime_data_manager.compute_avg_inter_traj_time()
            self.realtime_data_manager.compute_avg_comm_time(avg_infer_time=avg_infer_time)
    
    # @run_time_decorator
    def _inference_step(self):
        """Regular inference step for continuous VLA inference.
        
        This method performs regular inference steps after the first inference:
        - Retrieves observation data from the data manager
        - Sends data to VLA server for inference
        - Processes the returned action predictions
        - Updates trajectory fitting with smoothing and search options
        - Computes timing statistics
        """
        if not self.is_inference_thread_running:
            return
        
        # Get observation data (thread-safe function, no lock needed)
        data = self.realtime_data_manager.pop_observe_data(num_samples = 1 if not self.config.vision.history_frame else 2)
        if isinstance(data, dict):
            currt_language_instruction = data.get("obs", {}).get("language")[0]
        elif isinstance(data, list):
            currt_language_instruction = data[1].get("obs", {}).get("language")[0]
        else:
            currt_language_instruction = ''
        # print(f"data keys: {data.keys() if data is not None else None}, infer_count: {self.realtime_data_manager.infer_count}")
        if data is not None:
            # Record inference start timestamp
            self.realtime_data_manager.set_infer_time_marker()
            
            # Send data for inference and wait for results
            result = self._request_inference(data, timeout_ms = self.config.vla_zmq.infer_timeout)
            if result is None:
                self.logger.warning("Inference result is None.")
                return
            if 'data' not in result:
                self.logger.warning("Inference result doesn't have data.")
                return

            avg_infer_time = result.get('meta', {}).get('avg_infer_time', 0.0)
            # Record trajectory fitting timestamp
            self.realtime_data_manager.set_intra_traj_time_marker()
            self.realtime_data_manager.add_infer_count()
            action_data = result['data']
            
            # Get current data timestamp and update timestamps
            action_chunk, timestamp_chunk, loc_timestamp = self._process_action_chunk(action_data)
            self.realtime_data_manager.set_observe_time_marker(loc_timestamp)
            
            # Add action data (thread-safe function, no lock needed)
            self.realtime_data_manager.update_action_chunk_raw(action_chunk, timestamp_chunk)


            timestamps, action_chunk = self.realtime_data_manager.pop_action_chunk(time_offset=0.0)
            if timestamps is None:
                self.logger.warning("Return None when pop action chunk from realtime_data_manager.")
                return
            prob_progress = self._parse_prob_progress(action_data)
            action_chunk_fitted, vel_chunk_fitted, acc_chunk_fitted, timestamps_fitted, task_progress_fitted = self.intra_chunk_smoother.process(
                timestamps,
                action_chunk,
                time_step=self.config.controller.period,
                task_progress=prob_progress,
                joint_indices=self.robot.get_joint_indices(),
                step_indices=self.robot.get_step_indices())

            self.realtime_data_manager.set_inter_traj_time_marker()
            target_chunk_index = self.realtime_data_manager.get_start_chunk_index(timestamps_fitted)
            local_join = self._local_join_options()
            currt_action, currt_vel, currt_acc = ((None, None, None) if local_join is not None
                                                 else self.realtime_data_manager.get_current_state())
            # Use inter chunk fusion when control thread is running, otherwise use intra chunk smoother output directly for visualization and monitoring
            if getattr(self.joint_trace, 'full', False):
                self.diagnostic('intra_chunk', **action_data.get('_trace', {}),
                                target_index=int(target_chunk_index), grid_s=timestamps_fitted.copy(),
                                positions=action_chunk_fitted.copy(), velocity=vel_chunk_fitted.copy(),
                                acceleration=acc_chunk_fitted.copy())
            action_chunk_smoothed, vel_chunk_smoothed, acc_chunk_smoothed, target_chunk_index = self.inter_chunk_fuser.process(
                defer_to_worker=local_join is not None,
                next_action_chunk=action_chunk_fitted,
                next_vel_chunk=vel_chunk_fitted,
                next_acc_chunk=acc_chunk_fitted,
                next_timestamps=timestamps_fitted,
                target_chunk_index=target_chunk_index,
                currt_action=currt_action if self.is_control_thread_running else None,
                currt_vel=currt_vel if self.is_control_thread_running else None,
                currt_acc=currt_acc if self.is_control_thread_running else None,
                joint_indices=self.robot.get_joint_indices() if self.is_control_thread_running else None,
                step_indices=self.robot.get_step_indices() if self.is_control_thread_running else None,
            )
            if getattr(self.joint_trace, 'full', False):
                self.diagnostic('inter_chunk', **action_data.get('_trace', {}),
                                deferred_to_sdk=local_join is not None,
                                target_index=int(target_chunk_index), control=self.is_control_thread_running,
                                positions=action_chunk_smoothed.copy(), velocity=vel_chunk_smoothed.copy(),
                                acceleration=acc_chunk_smoothed.copy())
            # Record control timestamp
            self.realtime_data_manager.set_control_time_marker()
            self.realtime_data_manager.update_action_chunk_fitted(
                action_chunk_smoothed=action_chunk_smoothed,
                vel_chunk_smoothed=vel_chunk_smoothed,
                acc_chunk_smoothed=acc_chunk_smoothed,
                timestamps_smoothed=timestamps_fitted,
                target_chunk_index=target_chunk_index,
                prob_progress=task_progress_fitted,
                step_indices=self.robot.get_step_indices(),
                gripper_offset=self.config.controller.gripper_offset,
                trace_context=action_data.get('_trace'), local_join=local_join,
            )

            # Compute average inference and trajectory fitting times
            self.realtime_data_manager.compute_avg_comm_infer_time()
            self.realtime_data_manager.compute_avg_intra_traj_time()
            self.realtime_data_manager.compute_avg_inter_traj_time()
            self.realtime_data_manager.compute_avg_comm_time(avg_infer_time=avg_infer_time)
            if self.config.language.auto_mode == True:
                self.task_language_manager.confirm_advance_subtask(
                    language_instruction=currt_language_instruction,
                    task_progress_next=task_progress_fitted
                )
        else:
            self.logger.warning("No observe data, skip inference.")

    def set_mask_preview(self, enabled, path):
        # Load first, then atomically swap the display configuration.
        self.head_mask_preview = HeadMaskPreview(enabled, path)

    def _preview_images(self, encoded_imgs):
        """Crop display copies of transported frames; inference retains originals."""
        profile = getattr(self, 'preview_image_profile', None)
        mask = getattr(self, 'head_mask_preview', None)
        masked = mask is not None and mask.enabled
        if (profile is None or profile.name == 'original') and not masked:
            return encoded_imgs
        preview = dict(encoded_imgs)
        for key in ('cam.head', 'cam.hand_left'):
            if key not in encoded_imgs:
                continue
            if key != 'cam.head' and (profile is None or profile.name == 'original'):
                continue
            frame = cv2.imdecode(np.frombuffer(encoded_imgs[key], dtype=np.uint8), cv2.IMREAD_COLOR)
            if frame is None:
                raise ValueError(f'Cannot decode preview image: {key}')
            rgb = cv2.cvtColor(frame, cv2.COLOR_BGR2RGB)
            if masked and key == 'cam.head':
                rgb = mask.apply(rgb)
            if profile is not None:
                rgb = profile.apply(key, rgb)
            ok, encoded = cv2.imencode('.jpg', cv2.cvtColor(rgb, cv2.COLOR_RGB2BGR),
                                       [cv2.IMWRITE_JPEG_QUALITY, 95])
            if not ok:
                raise ValueError(f'Cannot encode preview image: {key}')
            preview[key] = memoryview(encoded)
        return preview

    def _process_image_thread_fun(self, key, value):
        """Process image data for inference transport while preserving raw frame for recorder.

        Args:
            key (str): Image key identifier.
            value (np.ndarray): Raw image data from robot sensors.

        Returns:
            tuple: A tuple containing:
                - key (str): Original image key
                - img_raw (np.ndarray): Unmodified raw image from robot
                - img_encoded (np.ndarray): Encoded image data for network transmission
        """
        ext = '.png' if 'depth.' in key else '.jpg'
        img_for_infer = self._preprocess_func(value) if self._preprocess_func else value
        encode_params = [cv2.IMWRITE_JPEG_QUALITY, 80] if ext == '.jpg' else []
        encode_result, img_encoded = cv2.imencode(ext, img_for_infer, encode_params)
        if not encode_result:
            self.logger.warning(f"Image encoding failed for {key}.")
        return key, memoryview(img_encoded) if encode_result else None

    def _process_image(self, frame):
        """Process multiple images and produce both encoded and raw outputs.

        Args:
            frame (dict): A dictionary containing observation data, including image data, proprioception state data.

        Returns:
            tuple[dict, dict]:
                - encoded images (for inference and visualization)
                - raw images from robot (for recording)
        """
        start_time = time.perf_counter()

        cam_items = [(key, value) for key, value in frame.items() if 'cam.' in key]

        encoded_imgs = {}
        # raw_imgs = {}
        if cam_items:
            results_iter = self._img_executor.map(
                lambda item: self._process_image_thread_fun(*item),
                cam_items
            )
            for key, encoded_img in results_iter:
                # raw_imgs[key] = raw_img
                if encoded_img is not None:
                    encoded_imgs[key] = encoded_img

        # if self.camera_shape_dict is None and raw_imgs:
        #     self.camera_shape_dict = {key: img.shape for key, img in raw_imgs.items()}
        #     self.shared_memory_manager.init_pool(self.camera_shape_dict)

        self.image_process_time = self.image_process_time * 0.8 + (time.perf_counter() - start_time) * 1000 * 0.2
        return encoded_imgs
    def _parse_prob_progress(self, action_data):
        prob_progress = None
        if 'ext' in action_data and 'prob_progress' in action_data['ext']:
            prob_progress = action_data['ext']['prob_progress']
            if np.isnan(prob_progress).any():
                prob_progress = None
                self.logger.warning("prob_progress contains nan values, return None")
        return prob_progress
    # @run_time_decorator
    # TODO: rename to pack_data
    def _process_data(self, frame):
        """Process observation data by adding local timestamp, encoding images and adding task name.

        Args:
            frame (dict): A dictionary containing observation data, including image data, proprioception state data.
            frame keys=dict_keys(['ref_timestamp', 'cam.hand_left', 'cam.hand_right', 'cam.head', 'obs.state', 'action'])

        Returns:
            dict: The processed data by encoding images and adding local timestamp.
        """
        loc_timestamp = time.perf_counter()
        encoded_imgs = self._process_image(frame)

        language = [self.task_language_manager.get_current_language()]
        obs_state = frame['obs.state']
        if getattr(self.robot, '_robot_type', None) == 'agibot_g1':
            obs_state = g1_model_state(obs_state)

        infer_data = {
            'type': 'vla_obs',
            'ref_timestamp': frame['ref_timestamp'],
            'loc_timestamp': loc_timestamp,
            'obs': {
                **encoded_imgs,
                'state': obs_state,
                'language': language,
            },
        }

        # record_data = {
        #     'type': 'vla_obs',
        #     'ref_timestamp': frame['ref_timestamp'],
        #     'loc_timestamp': loc_timestamp,
        #     'obs': {
        #         **raw_imgs,
        #         'state': obs_state,
        #         'language': language,
        #     },
        # }
        return infer_data, encoded_imgs

    # @run_time_decorator
    def _process_action_chunk(self, action_raw:dict):
        """Process an action chunk by generating reference timestamp chunk and passing local timestamp.

        This method processes the inference result from the VLA server by:
        - Extracting predicted actions and timestamps
        - Handling language instruction switching based on progress
        - Generating timestamp chunks for trajectory control
        - Validating action type and format

        Args:
            action (dict): The inference result from vla_server. It is a dictionary with keys, i.e.,  type, pred_action, ref_timestamp, loc_timestamps.

        Returns:
            tuple(list, list, int): A tuple containing:
                - action_chunk (list): The predicted action chunk
                - timestamp_chunk (list): Reference timestamp chunk
                - loc_timestamp (int): Local timestamp
        """
        action_chunk = []
        timestamp_chunk = []
        action_type = action_raw['type']
        
        if action_type == 'vla_action':
            pred_action = action_raw['pred_action']
            ref_timestamp = action_raw['ref_timestamp']
            loc_timestamp = action_raw['loc_timestamp']
            # Generate action and timestamp chunks
            period = self.observe_period
            for index, action in enumerate(pred_action):
                action_chunk.append(action)
                timestamp_chunk.append(period * index)
            trace = getattr(self, 'joint_trace', None)
            if trace:
                context = action_raw.get('_trace', {})
                server_status = getattr(getattr(self, 'vla_zmq', None), 'status', {})
                trace.record('model_chunk', **context,
                             **(dict(actions=np.array(pred_action, copy=True),
                                     bezier_ms=getattr(getattr(self.config.inter_chunk, 'bezier', None), 'duration_ms', None))
                                if getattr(trace, 'full', False) else {}),
                             model_path=server_status.get('model_path'),
                             rtc_release=(action_raw.get('ext') or {}).get('rtc_release'),
                             rtc_steps=(action_raw.get('ext') or {}).get('rtc_steps'),
                             rtc_arm_only=(action_raw.get('ext') or {}).get('rtc_arm_only'),
                             rtc_reversals=(action_raw.get('ext') or {}).get('rtc_reversals'),
                             observation_pc_s=float(loc_timestamp),
                             device_observation_stamp=int(ref_timestamp),
                             observation_joint_rad=(action_raw.get('_trace_observation_q') if trace.joint < 14 else None),
                             observation_value=action_raw.get('_trace_observation_q'),
                             gripper_offset=int(getattr(self.config.controller, "gripper_offset", 0)),
                             gripper_delay_steps=int(getattr(self.config.controller, "gripper_delay_steps", 0)),
                             gripper_zero_order_hold=bool(self.config.intra_chunk.get('gripper_zero_order_hold', False)),
                             raw_period_s=period, speed=float(self.config.controller.speed),
                             control_period_ms=float(self.config.controller.period),
                             rdm_mode=self.config.rdm.mode,
                             intra_chunk_mode=self.config.intra_chunk.intra_chunk_mode,
                             inter_chunk_mode=self.config.inter_chunk.inter_chunk_mode,
                             q=[float(point[trace.joint]) for point in pred_action])
            
            if getattr(self.robot, '_robot_type', None) == 'agibot_g1':
                action_chunk = list(limit_predictions(action_chunk))
            # Set first frame timestamp to observation reference timestamp
            timestamp_chunk[0] = ref_timestamp
            return action_chunk, timestamp_chunk, loc_timestamp
        else:
            self.logger.error(f'wrong action type: {action_type}')
            return None, None, None

    def _next_request_id(self):
        self._request_id += 1
        return f"{time.time_ns()}-{self._request_id}"

    def _request_inference(self, data, timeout_ms=500):
        # Observations may have been queued before a manual language switch.
        # Apply the current instruction when the inference request is sent.
        if not self.config.language.auto_mode:
            language = self.task_language_manager.get_current_language()
            frames = data if isinstance(data, list) else [data]
            for frame in frames:
                if isinstance(frame, dict) and isinstance(frame.get('obs'), dict):
                    frame['obs']['language'] = [language]
        request_id = self._next_request_id()
        timing_enabled = os.environ.get('OPEN_RAIL_INFER_TRACE', '').lower() in ('1', 'true', 'yes', 'on')
        frame = data[-1] if isinstance(data, list) else data
        rtc = getattr(self, 'live_rtc', None)
        prefix = None
        if rtc and self.is_control_thread_running:
            prefix = rtc.prefix(frame['loc_timestamp'], self._local_join_options(), self.observe_period)
            if prefix is None:
                rtc.fallback += 1
                if rtc.fallback == 1 or rtc.fallback % 50 == 0:
                    self.logger.info('RTC using A for this request (%s), fallback=%d', rtc.reason, rtc.fallback)
        request_ns = time.perf_counter_ns()
        if prefix is not None:
            previous = getattr(self, '_rtc_request_ns', None)
            obs = dict(frame['obs'], rtc_known_actions=prefix, rtc_soft=True,
                       rtc_release='balanced', rtc_frame_s=self.observe_period,
                       rtc_cycle_s=None if previous is None else (request_ns-previous)*1e-9)
            frame = dict(frame, obs=obs)
            data = [*data[:-1], frame] if isinstance(data, list) else frame
        request_started = time.perf_counter() if timing_enabled else None
        # start_time = time.time()
        if getattr(getattr(self, 'joint_trace', None), 'full', False):
            frame = data[-1] if isinstance(data, list) else data
            obs = frame['obs']
            images = None
            if getattr(getattr(self.joint_trace, 'archive', None), 'enabled', False):
                # Already encoded for ZMQ. No new capture, resizing or JPEG compression.
                images = {key: bytes(obs[key]) for key in CAMERAS if key in obs}
            self.diagnostic('request', chunk_id=request_id, timeout_ms=timeout_ms,
                            _rtc_cameras=images, language=list(obs.get('language', [])),
                            rtc_known_actions=prefix, rtc_cycle_s=obs.get('rtc_cycle_s'),
                            rtc_status=rtc.status if rtc else None,
                            observation_pc_s=frame.get('loc_timestamp'), request_ns=request_ns,
                            controlling=getattr(self, 'is_control_thread_running', False),
                            state=np.array(frame['obs']['state'], copy=True),
                            ref_timestamp=frame.get('ref_timestamp'))
        if not self.vla_zmq.sendMessage(data, meta={'request_id': request_id}):
            self.diagnostic('send_failed', chunk_id=request_id)
            if timing_enabled:
                self.logger.warning('infer_trace request_id=%s send_failed=true', request_id)
            return None
        # end_time = time.time()
        # print(f"Debug: Net Time = {(end_time - start_time) * 1000} ms")

        self._rtc_request_ns = request_ns
        deadline = time.perf_counter() + timeout_ms / 1000.0
        while True:
            remain_s = deadline - time.perf_counter()
            if remain_s <= 0:
                self.diagnostic('request_timeout', chunk_id=request_id,
                                elapsed_ms=(time.perf_counter_ns()-request_ns)/1e6,
                                connected=getattr(self.vla_zmq, 'is_connected', None))
                if timing_enabled:
                    self.logger.warning('infer_trace request_id=%s client_wait_ms=%.1f outcome=timeout',
                                        request_id, (time.perf_counter() - request_started) * 1000)
                return None
            
            # start_time = time.time()
            msg = self.vla_zmq.recvMessage(timeout_ms=max(1, int(remain_s * 1000)))
            # end_time = time.time()
            # print(f"Debug: Infer Time = {(end_time - start_time) * 1000} ms")

            if msg is None:
                self.diagnostic('request_timeout', chunk_id=request_id,
                                elapsed_ms=(time.perf_counter_ns()-request_ns)/1e6,
                                connected=getattr(self.vla_zmq, 'is_connected', None))
                self.logger.error(f"Received None from server.")
                return None
            meta = msg.get('meta') or {}
            self.diagnostic('response', chunk_id=request_id, received_id=meta.get('request_id'),
                            accepted=meta.get('request_id') == request_id,
                            elapsed_ms=(time.perf_counter_ns()-request_ns)/1e6,
                            server=meta.get('diagnostics'))
            if meta.get('request_id') == request_id:
                if timing_enabled:
                    self.logger.info('infer_trace request_id=%s client_roundtrip_ms=%.1f server_reported_ms=%s',
                                     request_id, (time.perf_counter() - request_started) * 1000,
                                     meta.get('avg_infer_time'))
                if rtc and isinstance(msg.get('data'), dict):
                    reply = msg['data']
                    if prefix is not None:
                        info = reply.get('ext') or {}
                        actions = np.asarray(reply['pred_action'])
                        if (info.get('rtc_release') != 'balanced' or info.get('rtc_prefix') != len(prefix)
                                or not info.get('rtc_arm_only') or 'rtc_reversals' not in info
                                or not np.array_equal(actions[:len(prefix),:14], prefix[:,:14])):
                            raise RuntimeError('RTC response mismatch. Check that the updated G1 server is running.')
                        if (abs(self.observe_period - 1 / 39) < 1e-8
                                and not getattr(self.config.controller, 'gripper_delay_steps', 0)
                                and not getattr(self.config.controller, 'gripper_offset', 0)):
                            reply['pred_action'] = rtc.filter_gripper(actions, len(prefix))
                        rtc.applied += 1
                        if rtc.applied == 1 or rtc.applied % 100 == 0:
                            self.logger.info('RTC balanced active: prefix=%d applied=%d fallback=%d',
                                             len(prefix), rtc.applied, rtc.fallback)
                    rtc.remember(reply['pred_action'], frame['loc_timestamp'], self.observe_period)
                    reply['_trace'] = dict(chunk_id=request_id, request_ns=request_ns,
                                           response_ns=time.perf_counter_ns())
                if getattr(self, 'joint_trace', None) and isinstance(msg.get('data'), dict):
                    msg['data']['_trace'] = dict(chunk_id=request_id,
                                                 request_ns=request_ns,
                                                 response_ns=time.perf_counter_ns())
                    observation = data[-1] if isinstance(data, list) else data
                    msg['data']['_trace_observation_q'] = float(
                        observation['obs']['state'][self.joint_trace.joint])
                return msg
            self.logger.warning(f"Drop stale response with unmatched request_id: {meta.get('request_id')}")
    def update_preprocess_func(self):
        """Update the preprocess function when vision.preprocess parameters change."""
        # print(f"Debug: vision.preprocess = {self.config.vision.preprocess}")
        if self.config.vision.preprocess.method != 'none':
            preprocess_func = getattr(misc, self.config.vision.preprocess.method)
            self._preprocess_func = lambda img: preprocess_func(
                img,
                target_height=self.config.vision.preprocess.height,
                target_width=self.config.vision.preprocess.width,
                keep_ratio=self.config.vision.preprocess.keep_ratio)
        else:
            self._preprocess_func = None

if __name__ == "__main__":
    pass
