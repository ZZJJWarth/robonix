# SPDX-License-Identifier: MulanPSL-2.0
"""Shared RGB subscriptions resolved through exact Atlas camera providers."""
import asyncio
from dataclasses import dataclass
import logging
import os
from pathlib import Path
import re
import threading
import time
from typing import Any, Callable

from robonix_api._reference_time import _ReferenceClock

from .core import check_reference

RGB_CONTRACT = "robonix/primitive/camera/rgb"
_CAPTURE_TIMEOUT = 5.0
log = logging.getLogger(__name__)


def save_verification_frame(call_id, jpeg, log_dir=None):
    """Persist the exact JPEG sent to the VLM and return its private file path.

    The deployment's Scribe directory keeps the diagnostic beside component
    logs. The sanitized call id cannot escape the frame directory, while a
    nanosecond timestamp prevents calls from overwriting frames across boots.
    """
    root = Path(log_dir or os.environ.get("SCRIBE_LOG_DIR", "rbnx-build/data"))
    frame_dir = root / "vlm_verifier-frames"
    frame_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
    safe_call_id = re.sub(r"[^A-Za-z0-9._-]+", "_", call_id.strip())[:80] or "call"
    path = frame_dir / f"{time.time_ns()}_{safe_call_id}.jpg"
    with path.open("xb") as output:
        os.chmod(path, 0o600)
        output.write(jpeg)
    return path


def resolve_camera(atlas, consumer_id, provider_id):
    """Require exactly one matching ROS RGB capability, with no topic fallback."""
    caps = atlas.find_capability(
        contract_id=RGB_CONTRACT, transport="ros2", provider_id=provider_id,
    )
    caps = [cap for cap in caps if cap.provider_id == provider_id and cap.contract_id == RGB_CONTRACT]
    if len(caps) != 1:
        raise RuntimeError("configured camera RGB capability missing or ambiguous")
    return atlas.connect_channel(
        consumer_id=consumer_id, provider_id=provider_id,
        contract_id=RGB_CONTRACT, transport="ros2",
    )


def encode_jpeg(message):
    """Validate dimensions/stride and encode standard 8-bit ROS images as JPEG."""
    import io
    from PIL import Image
    modes = {"rgb8": ("RGB", "RGB", 3), "bgr8": ("RGB", "BGR", 3),
             "rgba8": ("RGBA", "RGBA", 4), "bgra8": ("RGBA", "BGRA", 4),
             "mono8": ("L", "L", 1)}
    if message.encoding not in modes:
        raise ValueError("unsupported camera image encoding")
    mode, raw_mode, channels = modes[message.encoding]
    if message.width <= 0 or message.height <= 0 or message.step < message.width * channels:
        raise ValueError("camera returned invalid image dimensions or stride")
    if len(message.data) != message.height * message.step:
        raise ValueError("camera returned invalid image data length")
    frame = Image.frombytes(mode, (message.width, message.height), bytes(message.data),
                            "raw", raw_mode, message.step, 1).convert("RGB")
    output = io.BytesIO()
    frame.save(output, format="JPEG", quality=90)
    return output.getvalue()


@dataclass
class _CameraEntry:
    """Resources and latest frame retained for one exact camera provider."""

    channel: Any
    """Owns the subscription for as long as this camera is cached."""
    message: Any = None
    """Latest frame received from this provider."""
    receipt: tuple[int, int, int] | None = None
    """Reference timestamp, generation and subscription identity of the frame."""


class CameraPool:
    """Keep one long-lived subscription per camera provider."""

    def __init__(self, atlas: Callable[[], Any], consumer_id: str, reference=None):
        self._atlas = atlas
        self._consumer_id = consumer_id
        self._condition = threading.Condition()
        self._entries: dict[str, _CameraEntry] = {}
        self._connecting: set[str] = set()
        self._closed = False
        self._reference = _ReferenceClock(reference, consumer_id + "/reference")

    def _remaining(self, deadline, stop):
        if self._closed:
            raise RuntimeError("camera pool is closed")
        remaining = deadline - time.monotonic()
        if stop.is_set() or remaining <= 0:
            raise TimeoutError("camera observation timed out")
        return remaining

    def _ensure_camera(self, provider_id, deadline, stop):
        """Resolve and subscribe once, closing partial resources on failure."""
        from rclpy.qos import QoSProfile, ReliabilityPolicy, DurabilityPolicy

        with self._condition:
            while provider_id in self._connecting:
                self._condition.wait(timeout=self._remaining(deadline, stop))
            self._remaining(deadline, stop)
            entry = self._entries.get(provider_id)
            if entry is not None:
                return entry
            self._connecting.add(provider_id)

        channel = None
        try:
            channel = resolve_camera(self._atlas(), self._consumer_id, provider_id)
            entry = _CameraEntry(channel=channel)

            def receive(message):
                with self._condition:
                    reading = self._reference.read()
                    if reading is None:
                        return
                    entry.message = message
                    entry.receipt = reading

            with self._condition:
                self._remaining(deadline, stop)
            channel.subscribe(
                receive, qos=QoSProfile(depth=1, reliability=ReliabilityPolicy.BEST_EFFORT,
                                        durability=DurabilityPolicy.VOLATILE),
            )
            with self._condition:
                self._remaining(deadline, stop)
                self._entries[provider_id] = entry
                return entry
        except Exception:
            if channel is not None:
                try:
                    channel.close()
                except Exception:
                    log.exception("Could not close camera Channel for %s", provider_id)
            raise
        finally:
            with self._condition:
                self._connecting.remove(provider_id)
                self._condition.notify_all()

    async def capture(self, provider_id, on_wait=None):
        """Bound discovery in real time and frame freshness in reference time."""
        stop = threading.Event()
        deadline = time.monotonic() + _CAPTURE_TIMEOUT
        try:
            entry = await asyncio.wait_for(
                asyncio.to_thread(self._ensure_camera, provider_id, deadline, stop), _CAPTURE_TIMEOUT,
            )
        finally:
            with self._condition:
                stop.set()
                self._condition.notify_all()

        start = self._reference.read()
        if start is None:
            raise OSError("Chronos reference unavailable")
        last_publisher = time.monotonic()
        next_check = last_publisher
        while True:
            with self._condition:
                if self._closed:
                    raise RuntimeError("camera pool is closed")
                current = self._reference.read()
                check_reference(start, current)
                receipt = entry.receipt
                if current[0] - start[0] >= 5_000_000_000:
                    raise TimeoutError("camera observation timed out")
                if (receipt is not None and receipt[1:] == current[1:]
                        and 0 <= current[0] - receipt[0] <= 5_000_000_000):
                    message = entry.message
                    break
            now = time.monotonic()
            if self._reference.kind == "ros_time" and now >= next_check:
                from robonix_api.ros import RosBackend
                node = RosBackend.get().node
                if await asyncio.wait_for(asyncio.to_thread(node.count_publishers, entry.channel.endpoint), 2):
                    last_publisher = now
                elif now - last_publisher >= _CAPTURE_TIMEOUT:
                    raise OSError("camera ROS publisher unavailable")
                if on_wait is not None:
                    await asyncio.wait_for(on_wait(current), 2)
                next_check = now + 1
            await asyncio.sleep(0.05)
        return await asyncio.wait_for(asyncio.to_thread(encode_jpeg, message), _CAPTURE_TIMEOUT)

    def close(self):
        """Stop ROS work and release all retained channels at service shutdown."""
        with self._condition:
            if self._closed:
                return
            self._closed = True
            entries = list(self._entries.values())
            self._entries.clear()
            self._condition.notify_all()
        for entry in entries:
            entry.channel.close()
        self._reference.close()
