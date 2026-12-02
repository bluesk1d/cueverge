"""Single-point LIFX LAN output with bounded latest-frame delivery."""

import colorsys
import logging
import secrets
import socket
import struct
import threading
import time
from concurrent.futures import Future
from typing import NamedTuple

from cueverge.lighting.sink import RenderedFrame

logger = logging.getLogger(__name__)


class _LightState(NamedTuple):
    hue: int
    saturation: int
    brightness: int
    kelvin: int
    power: int


def encode_lifx_packet(
    target: bytes,
    source: int,
    sequence: int,
    kind: int,
    payload: bytes,
    *,
    tagged: bool = False,
    ack_required: bool = True,
) -> bytes:
    if len(target) != 6:
        raise ValueError("LIFX target must contain six bytes")
    return (
        struct.pack(
            "<HHI8s6sBB8sHH",
            36 + len(payload),
            0x3400 if tagged else 0x1400,
            source,
            target + bytes(2),
            bytes(6),
            2 if ack_required else 0,
            sequence,
            bytes(8),
            kind,
            0,
        )
        + payload
    )


def _query_lifx(
    host: str, port: int, target: bytes, request: int, response: int, size: int
) -> bytes:
    tagged = not any(target)
    source = 2 + secrets.randbelow(2**32 - 2)
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
        sock.connect((host, port))
        for sequence in range(2):
            sock.send(
                encode_lifx_packet(
                    target, source, sequence, request, b"", tagged=tagged, ack_required=False
                )
            )
            deadline = time.monotonic() + 1
            while (remaining := deadline - time.monotonic()) > 0:
                sock.settimeout(remaining)
                try:
                    data = sock.recv(2048)
                except TimeoutError:
                    break
                if (
                    len(data) == size
                    and struct.unpack_from("<H", data)[0] == len(data)
                    and struct.unpack_from("<I", data, 4)[0] == source
                    and data[23] == sequence
                    and struct.unpack_from("<H", data, 32)[0] == response
                    and (data[36] == 1 and any(data[8:14]) if tagged else data[8:14] == target)
                ):
                    return data
    raise TimeoutError("No LIFX reply")


def probe_lifx_target(host: str, port: int) -> str:
    """Return the target ID in a read-only GetService reply from this address."""
    return _query_lifx(host, port, bytes(6), 2, 3, 41)[8:14].hex()


class LifxUdpSink:
    expected_pixel_count = 1

    def __init__(
        self,
        host: str,
        target: str,
        *,
        port: int = 56700,
        kelvin: int = 3500,
        brightness_limit: float = 1.0,
        max_hz: float = 18,
        duration_ms: int = 0,
        restore_previous_state: bool = False,
    ) -> None:
        self.host = host
        self.port = port
        self.target = bytes.fromhex(target)
        if len(self.target) != 6 or not any(self.target):
            raise ValueError("LIFX requires an individual six-byte target ID")
        if not 1 <= max_hz <= 20 or not 0 < brightness_limit <= 1:
            raise ValueError("Invalid LIFX cadence or brightness limit")
        if not 1500 <= kelvin <= 9000 or not 0 <= duration_ms <= 1000:
            raise ValueError("Invalid LIFX temperature or transition")
        self.kelvin = kelvin
        self.brightness_limit = brightness_limit
        self.max_hz = max_hz
        self.duration_ms = duration_ms
        self.restore_previous_state = restore_previous_state
        self.frames_sent = 0
        self.frames_coalesced = 0
        self.acknowledgments = 0
        self.last_ack_at: float | None = None
        self.last_ack_rtt_ms: float | None = None
        self.last_sent_at: float | None = None
        self._outstanding: dict[int, float] = {}
        self._source = secrets.randbits(32) or 1
        self._sequence = 0
        self._condition = threading.Condition()
        self._pending: bytes | None = None
        self._release: Future[None] | None = None
        self._state_error: str | None = None
        self._closed = False
        self._error: OSError | None = None
        self._socket = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        self._socket.setblocking(False)
        self._thread = threading.Thread(target=self._run, name="lifx-output", daemon=True)
        self._thread.start()

    def send(self, frame: RenderedFrame) -> None:
        if len(frame.pixels) != 1:
            raise ValueError("Stationary point lights require exactly one RGB sample")
        rgb = frame.pixels[0]
        if any(not 0 <= channel <= 255 for channel in rgb):
            raise ValueError("RGB channels must be between 0 and 255")
        hue, saturation, value = colorsys.rgb_to_hsv(*(channel / 255 for channel in rgb))
        payload = struct.pack(
            "<B4HI",
            0,
            round(hue * 65535),
            round(saturation * 65535),
            round(value * self.brightness_limit * 65535),
            self.kelvin,
            0 if frame.scene_instance_id.startswith("timing-calibration:") else self.duration_ms,
        )
        with self._condition:
            if self._closed:
                raise OSError("LIFX output is closed")
            if self._error is not None:
                raise OSError(f"LIFX output failed: {self._error}") from self._error
            if self._pending is not None:
                self.frames_coalesced += 1
            self._pending = payload
            self._condition.notify()

    def release(self) -> Future[None]:
        """Discard queued frames and restore the captured state on the output worker."""
        with self._condition:
            self._pending = None
            if self._release is not None:
                return self._release
            released: Future[None] = Future()
            if not self.restore_previous_state or self._closed or self._error is not None:
                released.set_result(None)
            else:
                self._release = released
                self._condition.notify()
            return released

    def _query_state(self) -> _LightState:
        response = _query_lifx(self.host, self.port, self.target, 101, 107, 88)
        return _LightState(*struct.unpack_from("<4H2xH", response, 36))

    def _restore_state(self, state: _LightState) -> None:
        color = (102, struct.pack("<B4HI", 0, *state[:4], 0))
        power = (117, struct.pack("<HI", 65535 if state.power else 0, 0))
        first, second = (color, power) if state.power else (power, color)
        for _ in range(2):
            self._transmit(*first)
            time.sleep(1 / self.max_hz)
            self._transmit(*second)
            time.sleep(1 / self.max_hz)
            try:
                observed = self._query_state()
            except TimeoutError:
                continue
            if observed[:4] == state[:4] and bool(observed.power) == bool(state.power):
                return
        raise OSError("Bulb did not report the saved color and power")

    def _transmit(self, kind: int, payload: bytes) -> None:
        packet = encode_lifx_packet(self.target, self._source, self._sequence, kind, payload)
        if self._socket.sendto(packet, (self.host, self.port)) != len(packet):
            raise OSError("Partial LIFX datagram send")
        self.last_sent_at = time.perf_counter()
        self._outstanding[self._sequence] = self.last_sent_at
        self._sequence = (self._sequence + 1) % 256

    def _receive(self) -> None:
        for _ in range(64):
            try:
                data, address = self._socket.recvfrom(2048)
            except BlockingIOError:
                return
            if (
                address[0] != self.host
                or len(data) != 36
                or struct.unpack_from("<H", data)[0] != 36
                or struct.unpack_from("<I", data, 4)[0] != self._source
                or data[8:14] != self.target
                or struct.unpack_from("<H", data, 32)[0] != 45
            ):
                continue
            sent = self._outstanding.pop(data[23], None)
            if sent is not None and time.perf_counter() - sent < 3:
                self.last_ack_at = time.perf_counter()
                self.last_ack_rtt_ms = (self.last_ack_at - sent) * 1000
                self.acknowledgments += 1

    def diagnostics(self) -> dict[str, object]:
        age = None if self.last_ack_at is None else time.perf_counter() - self.last_ack_at
        return {
            "driver": "lifx",
            "frames_sent": self.frames_sent,
            "frames_coalesced": self.frames_coalesced,
            "acknowledgments": self.acknowledgments,
            "last_ack_age_ms": None if age is None else round(age * 1000),
            "last_ack_rtt_ms": self.last_ack_rtt_ms,
            "ack_timing_note": "Includes worker polling delay; not optical latency",
            "last_sent_at": self.last_sent_at,
            "reply_recent": age is not None and age < 3,
            "error": self._state_error if self._error is None else str(self._error),
            "visible_output_verified": False,
        }

    def _run(self) -> None:
        deadline = 0.0
        powered = False
        primed = False
        changed = False
        snapshot: _LightState | None = None
        capture_failed = False
        try:
            while True:
                self._receive()
                with self._condition:
                    while self._pending is None and self._release is None and not self._closed:
                        self._condition.wait(0.05)
                        self._receive()
                    release = self._release
                    if release is None and self._closed and self._pending is None:
                        return
                    delay = deadline - time.monotonic()
                    if delay > 0:
                        self._condition.wait(delay)
                        continue
                    payload = self._pending
                    if release is None and (powered or capture_failed):
                        self._pending = None
                if release is not None:
                    if snapshot is not None and changed:
                        try:
                            self._restore_state(snapshot)
                        except OSError as error:
                            self._state_error = f"Could not restore previous LIFX state: {error}"
                            logger.warning("%s (%s)", self._state_error, self.host)
                    snapshot = None
                    capture_failed = False
                    powered = False
                    primed = False
                    changed = False
                    with self._condition:
                        self._release = None
                        release.set_result(None)
                elif capture_failed:
                    continue
                elif self.restore_previous_state and snapshot is None:
                    try:
                        snapshot = self._query_state()
                    except OSError as error:
                        capture_failed = True
                        self._state_error = f"Could not capture previous LIFX state: {error}"
                        logger.warning("%s (%s)", self._state_error, self.host)
                    else:
                        self._state_error = None
                        powered = bool(snapshot.power)
                    continue
                elif not powered and snapshot is not None and not primed and payload is not None:
                    # Set the first show color while the bulb is still off.
                    self._transmit(102, payload)
                    primed = True
                elif not powered:
                    self._transmit(117, struct.pack("<HI", 65535, 0))
                    powered = True
                elif payload is not None:
                    self._transmit(102, payload)
                    self.frames_sent += 1
                if release is None:
                    changed = True
                deadline = time.monotonic() + 1 / self.max_hz
        except OSError as error:
            with self._condition:
                self._error = error
                if self._release is not None:
                    self._release.set_result(None)
                    self._release = None

    def close(self) -> None:
        if self.restore_previous_state:
            self.release()
        with self._condition:
            self._closed = True
            self._condition.notify()
        self._thread.join()
        self._socket.close()
