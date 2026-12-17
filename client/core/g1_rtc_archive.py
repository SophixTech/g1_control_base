"""Local A/RTC replay inputs. Called only by the diagnostic writer."""
import logging
import os
import shutil
import time

CAMERAS = ('cam.head', 'cam.hand_left', 'cam.hand_right')


class ReplayArchive:
    def __init__(self, folder, stream):
        self.folder, self.stream = folder / 'rtc', stream
        self.file = None
        self.error = None
        self.flush_at = 0
        self.enabled = stream in ('client', 'robot') and os.getenv('G1_RTC_RECORD', '1') == '1'

    def close(self):
        if self.file:
            self.file.close()
            self.file = None

    def _rotate(self):
        self.close()
        # Independent budget, never remove other diagnostics or open segments.
        files = sorted(self.folder.parent.parent.glob('run-*/rtc/rtc-*.rtc'), key=lambda p: p.stem.split('-')[-1])
        sizes = []
        for path in files:
            try:
                sizes.append((path, path.stat().st_size))
            except FileNotFoundError:
                pass
        budget = int(os.getenv('G1_RTC_MB', '4096')) * 1024**2
        total = sum(size for _, size in sizes)
        for path, size in sizes:
            if total <= budget:
                break
            path.unlink(missing_ok=True)
            total -= size
        if shutil.disk_usage(self.folder.parent).free < 2 * 1024**3:
            raise OSError('Insufficient disk space for RTC archive')
        self.folder.mkdir(mode=0o700, exist_ok=True)
        self.path = self.folder / f'rtc-{self.stream}-{time.time_ns()}.part'
        self.file = self.path.open('xb')

    def finish(self):
        if self.file:
            self.close()
            self.path.rename(self.path.with_suffix('.rtc'))

    def write(self, row, payload, images, encode):
        if not self.enabled or self.error:
            return
        kind = row['event']
        if kind == 'sdk_command':
            if row.get('source') != 'policy':
                return
        elif kind not in ('request', 'response', 'model_chunk', 'session_config', 'arm_check'):
            return
        try:
            if images:
                payload = encode(dict(row, cameras=images))
            if not self.file or self.file.tell() >= 64 * 1024**2:
                self.finish()
                self._rotate()
            self.file.write(payload)
            now = time.monotonic()
            if now >= self.flush_at:
                self.file.flush()
                self.flush_at = now + .25
        except Exception as exc:
            self.error = str(exc)
            logging.exception('RTC archive disabled; normal diagnostics continue')
