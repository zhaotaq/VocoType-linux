"""Audio capture utilities built on sounddevice."""

from __future__ import annotations

import logging
import queue
import threading
from typing import Optional

import numpy as np
import sounddevice as sd

from app.audio_utils import (
    InputDeviceDecision,
    resolve_input_device,
    resolve_system_input_device,
)


logger = logging.getLogger(__name__)


class AudioCaptureError(RuntimeError):
    """Raised when the audio capture stream cannot be started."""


class AudioCapture:
    """Capture audio frames from the default (or configured) microphone."""

    def __init__(
        self,
        sample_rate: int,
        block_ms: int,
        device: int | str | None = None,
        queue_size: int = 200,
    ) -> None:
        self.sample_rate = sample_rate
        self.block_ms = block_ms
        self.device = device
        self._queue: "queue.Queue[np.ndarray]" = queue.Queue(maxsize=queue_size)
        self._stream: Optional[sd.RawInputStream] = None
        self._lock = threading.Lock()
        self._running = False
        self._callback_status_count = 0
        self._input_overflow_count = 0
        self._queue_dropped_frames = 0
        self.device_decision: InputDeviceDecision | None = None

        self._block_size = int(self.sample_rate * self.block_ms / 1000)
        if self._block_size <= 0:
            raise ValueError("block_ms too small for selected sample rate")

    @property
    def queue(self) -> "queue.Queue[np.ndarray]":
        return self._queue

    def start(self) -> None:
        with self._lock:
            if self._running:
                return

            self.flush()
            self._callback_status_count = 0
            self._input_overflow_count = 0
            self._queue_dropped_frames = 0
            decision = resolve_input_device(sd, self.device)
            self.device_decision = decision
            if not decision.available:
                raise AudioCaptureError(decision.message)
            try:
                self._stream = self._create_stream(decision.device)
                self._stream.start()
            except Exception as primary_error:
                if self._stream is not None:
                    self._stream.close()
                    self._stream = None
                fallback = self._fallback_device(exclude=decision.device)
                if fallback is None:
                    raise AudioCaptureError(
                        "所选麦克风无法启动，且没有其他可用输入设备"
                    ) from primary_error
                logger.warning("首选麦克风无法启动，临时尝试其他输入设备")
                try:
                    self._stream = self._create_stream(fallback)
                    self._stream.start()
                except Exception:
                    if self._stream is not None:
                        self._stream.close()
                        self._stream = None
                    raise

            self._running = True
            logger.info(
                "音频采集已启动，采样率=%sHz，块大小=%s样本，设备=%s",
                self.sample_rate,
                self._block_size,
                self._stream.device,
            )

    def stop(self) -> None:
        with self._lock:
            if not self._running:
                return

            assert self._stream is not None
            self._stream.stop()
            self._stream.close()
            self._stream = None
            self._running = False
            if self._callback_status_count or self._queue_dropped_frames:
                logger.warning(
                    "录音期间音频缓冲异常: callback_status=%d input_overflow=%d queue_dropped=%d",
                    self._callback_status_count,
                    self._input_overflow_count,
                    self._queue_dropped_frames,
                )
            logger.info("音频采集已停止")

    def flush(self) -> None:
        while not self._queue.empty():
            try:
                self._queue.get_nowait()
            except queue.Empty:
                break

    def _create_stream(self, device: int | str | None) -> sd.RawInputStream:
        try:
            return sd.RawInputStream(
                samplerate=self.sample_rate,
                blocksize=self._block_size,
                dtype="int16",
                channels=1,
                callback=self._callback,
                device=device,
            )
        except Exception as exc:
            msg = f"无法创建音频输入流: {exc}"
            logger.error(msg)
            raise AudioCaptureError(msg) from exc

    def _fallback_device(
        self,
        *,
        exclude: int | str | None = None,
    ) -> int | str | None:
        try:
            default_device = resolve_system_input_device(sd)
            if default_device is not None and default_device != exclude:
                info = sd.query_devices(default_device)
                if info.get("max_input_channels", 0) > 0:
                    logger.info(
                        "回退至系统默认输入设备 #%s (%s)",
                        default_device,
                        info.get("name", "unknown"),
                    )
                    return default_device

            devices = sd.query_devices()
            for idx, info in enumerate(devices):
                if idx != exclude and info.get("max_input_channels", 0) > 0:
                    logger.warning(
                        "回退至输入设备 #%s (%s)", idx, info.get("name", "unknown")
                    )
                    return idx
        except Exception as exc:
            logger.error("查询音频设备失败: %s", exc)
        return None

    def _callback(self, in_data, frames, time, status):  # type: ignore[override]
        if status:
            # PortAudio callbacks are real-time sensitive. Do not perform I/O
            # or format log strings here; summarize after the stream stops.
            self._callback_status_count += 1
            if bool(getattr(status, "input_overflow", False)):
                self._input_overflow_count += 1

        frame = np.frombuffer(in_data, dtype=np.int16)
        try:
            self._queue.put_nowait(frame.copy())
        except queue.Full:
            self._queue_dropped_frames += 1
