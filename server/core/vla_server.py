import os
import time
import numpy as np
import threading
import cv2
import queue
import logging
from ml_collections import ConfigDict
from concurrent.futures import ThreadPoolExecutor
from collections import deque
from .zmq_server import ZMQServer
from server.utils.image_mask import CameraMask

_TIMING_LOG = logging.getLogger('server.inference_timing')

class VLAServer:
    """VLA (Vision-Language-Action) Server for handling inference requests
    
    This server manages the inference pipeline for VLA models, including:
    - Receiving data from ZMQ clients
    - Decoding image data in parallel
    - Running model inference
    - Sending results back to clients
    """
    
    def __init__(self, config: ConfigDict, zmq_server: ZMQServer,  model= None):
        """Initialize VLA Server
        
        Args:
            config: Configuration dictionary containing server settings
            zmq_server: ZMQ server instance for communication
            model: VLA model instance for inference
        """
        self.config = config
        self.zmq_server = zmq_server
        self.model = model
        mask_settings = dict(getattr(model, 'image_mask_defaults', {}))
        for key in ('image_mask_enabled', 'image_mask_path', 'image_mask_camera'):
            if config.get(key) is not None:
                mask_settings[key] = config[key]
        self.image_mask = None
        if mask_settings.get('image_mask_enabled'):
            self.image_mask = CameraMask(mask_settings.get('image_mask_path'),
                                         mask_settings.get('image_mask_camera') or 'observation.images.cam_high_rgb')
        self.zmq_server.set_heartbeat_info(model_type=str(config.models.type), model_path=model.cfg['model_path'], lang_cmd='No language command received.')

        self.running = False
        
        # Statistics for Live display
        self.request_count = 0
        # self.total_inference_time = 0.0
        self.avg_inference_time = 0.0
        # self.inference_times = deque(maxlen=100)  # Keep last 100 inference times
        self.obs_info, self.act_info = {}, {}
        self.debug_info = "The debug information or trace information will be displayed here."
        
        # Create thread pool for handling inference tasks
        self.executor = ThreadPoolExecutor(max_workers=config.max_infer_workers)
        # Create thread pool for parallel image decoding
        self.image_decode_executor = ThreadPoolExecutor(max_workers=config.max_decode_workers)
        # Create lock to protect shared variables
        self.thread_lock = threading.Lock()
        
        self.receive_thread = threading.Thread(target=self.recvThreadFun, daemon=True)
        self.diagnostics = None
        if os.environ.get('G1_DIAGNOSTICS') == '1':
            try:
                from pathlib import Path
                from client.core.g1_recorder import Recorder
                root = Path(os.environ.get('G1_LOG_DIR', 'logs/g1_diagnostics'))
                self.diagnostics = Recorder(root / f'run-{time.time_ns()}', 'server')
                self.diagnostics.record('model_ready', model_path=model.cfg.get('model_path'),
                                        use_compile=model.cfg.get('use_compile'),
                                        workers=config.max_infer_workers)
            except Exception:
                _TIMING_LOG.exception('Server diagnostics unavailable')

    def run(self):
        """Start the VLA server and begin processing requests"""
        # Start receiving thread
        self.running = True
        self.receive_thread.start()
        # Wait for thread to finish
        self.receive_thread.join()
    
    def _pad_and_resize(self, img, target_height=640, target_width=640, pad_color=(0, 0, 0)):
        """Pad and resize image to target dimensions while maintaining aspect ratio.
        
        Args:
            img: Input image array
            target_height (int): Target height in pixels
            target_width (int): Target width in pixels
            pad_color (tuple): RGB color for padding (default: black)
            
        Returns:
            numpy.ndarray: Padded and resized image
        """
        if target_height <= 0 or target_width <= 0:
            raise ValueError('Target image height and width must be positive')
        height, width = img.shape[:2]
        # print(f"Debug: raw shape={height}x{width}, target shape={target_width}x{target_height}")
        target_ratio = target_width / target_height
        current_ratio = width / height

        # Calculate edges to pad
        if current_ratio > target_ratio:
            # Pad height (width is the longer side)
            new_height = int(width / target_ratio)  # Calculate new height based on target ratio
            delta = new_height - height
            top = delta // 2
            bottom = delta - top
            padded = cv2.copyMakeBorder(img, top, bottom, 0, 0, cv2.BORDER_CONSTANT, value=pad_color)  # Keep width unchanged, pad top and bottom
        elif current_ratio < target_ratio:
            # Pad width (height is the longer side)
            new_width = int(height * target_ratio)  # Calculate new width based on target ratio
            delta = new_width - width
            left = delta // 2
            right = delta - left
            padded = cv2.copyMakeBorder(img, 0, 0, left, right, cv2.BORDER_CONSTANT, value=pad_color)  # Keep height unchanged, pad left and right
        else:
            padded = img

        # Resize to target dimensions (using INTER_AREA interpolation suitable for downscaling)
        if padded.shape[:2] != (target_height, target_width):
            resized = cv2.resize(padded, (target_width, target_height), interpolation=cv2.INTER_AREA)
            # print(f"Debug: resized shape={resized.shape}")
            return resized
        else:
            # print(f"Debug: resized shape={padded.shape}")
            return padded

    def _image_decode_thread_func(self, key, encoded_img):
        """Decode image data for a specific observation key
        
        Args:
            key: The observation key (e.g., 'cam.head')
            data: np.array, the encoded image
        """
        if isinstance(encoded_img, (bytes, bytearray, memoryview)):
            encoded_img = np.frombuffer(encoded_img, dtype=np.uint8)
        elif not isinstance(encoded_img, np.ndarray):
            encoded_img = np.asarray(encoded_img, dtype=np.uint8)
        if encoded_img.dtype != np.uint8 or not encoded_img.flags.c_contiguous:
            encoded_img = np.ascontiguousarray(encoded_img, dtype=np.uint8)
        decoded_img = cv2.imdecode(encoded_img, cv2.IMREAD_ANYDEPTH if 'depth.' in key else cv2.IMREAD_COLOR)
        decoded_img = decoded_img[:, :, ::-1]  # OpenCV BGR to model RGB
        if self.image_mask is not None:
            decoded_img = self.image_mask.apply(key, decoded_img)
        if self.config.get('image_pad_and_resize', False):
            decoded_img = self._pad_and_resize(
                decoded_img,
                target_height=self.config.get('image_target_height', 640),
                target_width=self.config.get('image_target_width', 640),
            )
        return key, decoded_img
    
    def _process_image(self, frame):
        # futures = [self.image_decode_executor.submit(self._image_decode_thread_func, key, value) for key, value in frame if 'cam.' in key]
        futures = [self.image_decode_executor.submit(self._image_decode_thread_func, key, value) for key, value in frame.items() if 'cam.' in key]
        results = [future.result() for future in futures]  # Wait for all tasks to complete
        # encoded_imgs = {}
        # for key, encoded_img in results:
        #     encoded_imgs[key] = encoded_img

        return results
    
    def inference(self, client_id, data, meta=None):
        """Process inference request with image decoding and model inference
        
        Args:
            data: Input data containing observations and other information
            meta: Optional metadata dict from client request.
        """
        timing_enabled = os.environ.get('OPEN_RAIL_INFER_TRACE', '').lower() in ('1', 'true', 'yes', 'on')
        trace = getattr(self, 'diagnostics', None)
        timing_enabled = timing_enabled or trace is not None
        request_id = (meta or {}).get('request_id')
        if trace:
            trace.record('server_received', chunk_id=request_id)
        request_received = time.perf_counter() if timing_enabled else None
        try:
            # Decode image data with parallel processing
            infer_start_time = time.perf_counter() if timing_enabled else time.time()
            if isinstance(data, list):
                # Process multiple data items
                for data_item in data:
                    # cam_keys = [key for key in data_item['obs'] if 'cam.' in key]
                    # images_data = [(key, data_item['obs'][key]) for key in cam_keys]
                    # with ThreadPoolExecutor() as executor:
                    #     decoded_images = list(executor.map(lambda d: cv2.imdecode(d[1], cv2.IMREAD_ANYDEPTH if 'depth.' in d[0] else cv2.IMREAD_COLOR), images_data))
                    processed_imgs = self._process_image(data_item['obs'])
                    for key, img in processed_imgs:
                        data_item['obs'][key] = img
            else:
                # Use thread pool for parallel image decoding
                # print(f"Debug: type(data['obs']) = {type(data['obs'])}")
                # cam_keys = [key for key in data['obs'] if 'cam.' in key]
                # images_data = [(key, data['obs'][key]) for key in cam_keys]
                # with ThreadPoolExecutor() as executor:
                #     decoded_images = list(executor.map(lambda d: cv2.imdecode(d[1], cv2.IMREAD_ANYDEPTH if 'depth.' in d[0] else cv2.IMREAD_COLOR), images_data))
                processed_imgs = self._process_image(data['obs'])
                for key, img in processed_imgs:
                    # print(f"Debug: image shape before process: {data['obs'][key].shape}")
                    data['obs'][key] = img
                    # print(f"Debug: image shape after process: {data['obs'][key].shape}")
            
            image_decode_time = time.perf_counter() if timing_enabled else time.time()
            # Calculate and print execution time
            elapsed_time = image_decode_time - infer_start_time
            self.obs_info['img_decode_time'] = round(elapsed_time, 4)

            # Update request count
            with self.thread_lock:
                self.request_count += 1
            
            # Submit inference task to thread pool with timing
            # inference_start_time = time.time()
            model_data = data if isinstance(data, list) else [data]
            # for idx, item in enumerate(model_data):
            #     for k, v in item.get('obs', {}).items():
            #         print(f"Debug: model_data[{idx}]['obs']['{k}'] dtype: {getattr(v, 'dtype', type(v))}")
            model_submit_time = time.perf_counter() if timing_enabled else image_decode_time
            model_start = [None]
            def run_model():
                if timing_enabled:
                    model_start[0] = time.perf_counter()
                if trace:
                    trace.record('model_start', chunk_id=request_id, queue_ms=(model_start[0]-model_submit_time)*1000)
                return self.model.infer(model_data)
            future = self.executor.submit(run_model)
            future.add_done_callback(lambda f: self.inference_callback(
                f, client_id=client_id, start_time=image_decode_time, meta=meta,
                request_id=request_id, request_received=request_received,
                decode_start=infer_start_time, model_submit_time=model_submit_time,
                model_start=model_start,
                timing_enabled=timing_enabled))
            for key, value in model_data[0]['obs'].items():
                if 'cam.' in key:
                    self.obs_info[key] = value.shape
                elif 'state' in key:
                    self.obs_info[key] = value.shape
                elif 'language' in key:
                    self.obs_info[key] = value
                    self.zmq_server.set_heartbeat_info(lang_cmd=value)
            self.obs_info['obs_comm_delay'] = time.perf_counter() - model_data[0]['loc_timestamp']
        except Exception as e:
            if trace:
                trace.record('model_error', chunk_id=request_id, stage='decode_or_submit', error=str(e))
            print(f"Error processing inference queue: {e}")
            import traceback
            traceback.print_exc()
    
    def inference_callback(self, future, client_id, start_time, meta=None,
                           request_id=None, request_received=None, decode_start=None,
                           model_submit_time=None, model_start=None, timing_enabled=False):
        """Callback function for handling inference results
        
        Args:
            future: Future object containing inference results
            start_time: Inference start time for timing calculation
            meta: Optional metadata dict from request.
        """
        trace = getattr(self, 'diagnostics', None)
        try:
            result = future.result()  # Get thread result
            
            # Calculate inference time and update statistics
            model_done = time.perf_counter() if timing_enabled else None
            inference_time = (model_done - start_time) if timing_enabled else (time.time() - start_time)
            with self.thread_lock:
                # self.inference_times.append(inference_time)
                self.avg_inference_time = self.avg_inference_time * 0.8 + inference_time * 0.2 if self.avg_inference_time > 0 else inference_time
                if meta is not None:
                    meta["avg_infer_time"] = self.avg_inference_time
                else:
                    meta = {"avg_infer_time": self.avg_inference_time}
                # print(f"DEBUG: Inference time: {inference_time:.4f} seconds")
                # self.total_inference_time += inference_time
                # Calculate rolling average from recent inference times
                # if self.inference_times:
            if trace and timing_enabled and model_start and model_start[0] is not None:
                meta['diagnostics'] = dict(decode_ms=(start_time-decode_start)*1000,
                                           queue_ms=(model_start[0]-model_submit_time)*1000,
                                           model_ms=(model_done-model_start[0])*1000,
                                           total_ms=(model_done-request_received)*1000)
                trace.record('model_done', chunk_id=request_id, **meta['diagnostics'],
                             actions=result.get('pred_action'))
            queued = self.zmq_server.sendMessage(client_id=client_id, data=result, meta=meta)
            if trace:
                trace.record('server_reply', chunk_id=request_id, queued=queued)
            if timing_enabled:
                now = time.perf_counter()
                _TIMING_LOG.info(
                    'request_id=%s decode_ms=%.1f queue_ms=%.1f model_ms=%.1f '
                    'server_total_ms=%.1f response_enqueue_ms=%.1f response_queued=%s',
                    request_id,
                    (start_time - decode_start) * 1000 if decode_start is not None else 0.0,
                    (model_start[0] - model_submit_time) * 1000 if model_start and model_start[0] is not None and model_submit_time is not None else 0.0,
                    (model_done - model_start[0]) * 1000 if model_done is not None and model_start and model_start[0] is not None else inference_time * 1000,
                    (model_done - request_received) * 1000 if model_done is not None and request_received is not None else inference_time * 1000,
                    (now - model_done) * 1000 if model_done is not None else 0.0,
                    queued)
            self.act_info['pred_action'] = result['pred_action']
        except Exception as e:
            if timing_enabled:
                _TIMING_LOG.exception('request_id=%s inference_failed_after_ms=%.1f',
                                      request_id,
                                      (time.perf_counter() - request_received) * 1000
                                      if request_received is not None else 0.0)
            if trace:
                trace.record('model_error', chunk_id=request_id, stage='model_or_reply', error=str(e))
            print(f"Error in inference callback: {e}")
            import traceback
            traceback.print_exc()
    
    def recvThreadFun(self):
        """Main receiving thread function for processing incoming messages"""
        print('Start to receive data and infer...')
        while self.running:
            message = self.zmq_server.recvMessage()
            if message is None or 'data' not in message:
                continue
            self.inference(client_id=message['client_id'], data=message['data'], meta=message.get('meta', {}))
        print('Stop to receive data...')
    
    def close(self):
        """Close the VLA server and cleanup resources"""
        # Stop threads
        with self.thread_lock:
            self.running = False
        self.executor.shutdown(wait=False)
        self.zmq_server.close()
        if self.diagnostics:
            self.diagnostics.close()
