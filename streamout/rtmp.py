###############################################################################
#  Output — RTMP Streaming Output (PyAV / FFmpeg)
###############################################################################

from fractions import Fraction
import queue
import threading
import time
from typing import TYPE_CHECKING, Optional

import av
import numpy as np

from registry import register
from streamout.base_output import BaseOutput
from utils.logger import logger

if TYPE_CHECKING:
    from avatars.base_avatar import BaseAvatar


@register("streamout", "rtmp")
class RTMPOutput(BaseOutput):
    """RTMP streaming output mode — encodes H.264 + AAC and pushes FLV over RTMP via PyAV."""

    def __init__(self, opt=None, parent: Optional['BaseAvatar'] = None, **kwargs):
        super().__init__(opt, parent)
        self.push_url = getattr(opt, 'push_url', 'rtmp://localhost:1935/live/livestream') or 'rtmp://localhost:1935/live/livestream'
        self.width = getattr(opt, 'W', 450)
        self.height = getattr(opt, 'H', 450)
        self.fps = int(getattr(opt, 'fps', 25))
        self.bitrate = int(getattr(opt, 'bitrate', 1500000))
        self.src_sample_rate = int(getattr(parent, 'sample_rate', getattr(opt, 'sample_rate', 16000)))
        self.out_sample_rate = 44100  # Standard AAC sample rate for FLV/RTMP/HLS compatibility

        self._container = None
        self._video_stream = None
        self._audio_stream = None
        self._resampler = None
        self._lock = threading.Lock()
        self._audio_queue = queue.Queue()
        self._quit_event = False
        self._init_failed = False

        self._video_pts = 0
        self._audio_pts = 0
        self._starttime = 0.0
        self._totalframe = 0

        # For video FPS statistics
        self.framecount = 0
        self.lasttime = time.perf_counter()
        self.totaltime = 0.0

    def start(self) -> None:
        """Defer RTMP muxer initialization until the first video frame arrives with actual dimensions."""
        self._audio_queue = queue.Queue()
        self._quit_event = False
        self._init_failed = False

    def _init_streamer(self, frame_height: int, frame_width: int) -> None:
        # H.264 yuv420p requires even dimensions
        enc_w = frame_width & ~1
        enc_h = frame_height & ~1
        self.width, self.height = enc_w, enc_h

        try:
            self._container = av.open(self.push_url, mode='w', format='flv')

            self._video_stream = self._container.add_stream('libx264', rate=self.fps)
            self._video_stream.width = enc_w
            self._video_stream.height = enc_h
            self._video_stream.pix_fmt = 'yuv420p'
            self._video_stream.bit_rate = self.bitrate
            self._video_stream.time_base = Fraction(1, self.fps)
            self._video_stream.options = {
                'preset': 'ultrafast',
                'tune': 'zerolatency',
                'g': str(self.fps * 2),
                'keyint_min': str(self.fps),
            }

            self._audio_stream = self._container.add_stream('aac', rate=self.out_sample_rate)
            self._audio_stream.layout = 'mono'
            self._audio_stream.bit_rate = 96000
            self._audio_stream.time_base = Fraction(1, self.out_sample_rate)

            self._resampler = av.audio.resampler.AudioResampler(
                format='fltp',
                layout='mono',
                rate=self.out_sample_rate,
            )

            self._video_pts = 0
            self._audio_pts = 0
            self._starttime = time.perf_counter()
            self._totalframe = 0
            logger.info(
                f"RTMP output started via PyAV: {self.push_url} "
                f"({enc_w}x{enc_h} @{self.fps}fps, audio {self.src_sample_rate}Hz->{self.out_sample_rate}Hz AAC)"
            )
        except Exception as e:
            self._init_failed = True
            self._container = None
            logger.error(
                f"Failed to connect RTMP server at '{self.push_url}': {e}. "
                "Make sure your RTMP server (e.g. MediaMTX / SRS) is running."
            )

    def _encode_audio_array(self, frame: np.ndarray) -> None:
        if self._container is None or self._audio_stream is None:
            return
        if frame.dtype == np.int16:
            audio_f32 = (frame.astype(np.float32) / 32767.0).reshape(1, -1)
        else:
            audio_f32 = np.asarray(frame, dtype=np.float32).reshape(1, -1)

        in_frame = av.AudioFrame.from_ndarray(audio_f32, format='fltp', layout='mono')
        in_frame.sample_rate = self.src_sample_rate

        for resampled in self._resampler.resample(in_frame):
            resampled.pts = self._audio_pts
            resampled.time_base = Fraction(1, self.out_sample_rate)
            self._audio_pts += resampled.samples
            for packet in self._audio_stream.encode(resampled):
                self._container.mux(packet)

    def push_video_frame(self, frame) -> None:
        if self._quit_event or not isinstance(frame, np.ndarray):
            return

        with self._lock:
            if self._container is None:
                if self._init_failed:
                    time.sleep(1.0 / self.fps)
                    return
                h, w = frame.shape[:2]
                self._init_streamer(h, w)
                if self._container is None:
                    return
                while not self._audio_queue.empty():
                    try:
                        self._encode_audio_array(self._audio_queue.get_nowait())
                    except Exception:
                        break

            img = frame[:self.height, :self.width]
            v_frame = av.VideoFrame.from_ndarray(img, format='bgr24')
            v_frame.pts = self._video_pts
            v_frame.time_base = Fraction(1, self.fps)
            self._video_pts += 1

            try:
                for packet in self._video_stream.encode(v_frame):
                    self._container.mux(packet)
            except Exception as e:
                logger.error(f"RTMP video mux error: {e}")
                self._close_container_locked()
                self._init_failed = True
                return

        now = time.perf_counter()
        delay = self._starttime + self._totalframe * (1.0 / self.fps) - now
        if delay > 0:
            time.sleep(delay)
        elif delay < -0.2:
            # Avoid catch-up burst after temporary stalls
            self._starttime = now - self._totalframe * (1.0 / self.fps)
        self._totalframe += 1

        self.totaltime += (time.perf_counter() - self.lasttime)
        self.framecount += 1
        self.lasttime = time.perf_counter()
        if self.framecount == 100:
            logger.info(f"------actual avg final fps:{self.framecount / self.totaltime:.4f}")
            self.framecount = 0
            self.totaltime = 0.0

    def push_audio_frame(self, frame, eventpoint=None) -> None:
        if self._quit_event or not isinstance(frame, np.ndarray):
            return

        with self._lock:
            if self._container is not None:
                try:
                    self._encode_audio_array(frame)
                except Exception as e:
                    logger.error(f"RTMP audio mux error: {e}")
                    self._close_container_locked()
                    self._init_failed = True
                if self.parent:
                    self.parent.notify(eventpoint)
            elif not self._init_failed:
                self._audio_queue.put(frame)

    def _close_container_locked(self) -> None:
        if self._container is not None:
            try:
                if self._video_stream is not None:
                    for packet in self._video_stream.encode():
                        self._container.mux(packet)
                if self._audio_stream is not None:
                    for packet in self._audio_stream.encode():
                        self._container.mux(packet)
                self._container.close()
            except Exception:
                pass
            self._container = None
            self._video_stream = None
            self._audio_stream = None

    def stop(self) -> None:
        self._quit_event = True
        with self._lock:
            self._close_container_locked()
        logger.info("RTMP output stopped")
