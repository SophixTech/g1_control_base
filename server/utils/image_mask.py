"""Binary camera masks applied to decoded RGB frames before model preprocessing."""
import json
from pathlib import Path

import numpy as np
from PIL import Image


CAMERAS = {
    'observation.images.cam_high_rgb': 'cam.head',
    'observation.images.cam_left_wrist_rgb': 'cam.hand_left',
    'observation.images.cam_right_wrist_rgb': 'cam.hand_right',
}


class CameraMask:
    def __init__(self, path, camera):
        if camera not in CAMERAS:
            raise ValueError(f'Unknown mask camera: {camera}')
        self.camera = CAMERAS[camera]
        if not path:
            raise ValueError('An enabled camera mask requires an image mask path')
        path = Path(path).expanduser()
        if path.suffix.lower() == '.json':
            data = json.loads(path.read_text())
            height, width = data['height'], data['width']
            rows = data['rows']
            if height <= 0 or width <= 0 or len(rows) != height:
                raise ValueError('Mask dimensions must match the number of rows')
            self.keep = np.zeros((height, width), dtype=bool)
            for y, intervals in enumerate(rows):
                for start, stop in intervals:
                    if not 0 <= start < stop <= width:
                        raise ValueError(f'Invalid mask interval on row {y}')
                    self.keep[y, start:stop] = True
        else:
            with Image.open(path) as image:
                self.keep = np.asarray(image.convert('L')) > 0

    def apply(self, camera, rgb):
        if camera != self.camera:
            return rgb
        if camera == 'cam.head' and rgb.shape[:2] == (800, 1280) and self.keep.shape == (480, 768):
            rgb = np.asarray(Image.fromarray(rgb).resize((768, 480), Image.Resampling.LANCZOS))
        if rgb.shape[:2] != self.keep.shape:
            raise ValueError(f'Camera frame {rgb.shape[:2]} does not match mask {self.keep.shape}')
        return np.where(self.keep[..., None], rgb, np.uint8(0))
