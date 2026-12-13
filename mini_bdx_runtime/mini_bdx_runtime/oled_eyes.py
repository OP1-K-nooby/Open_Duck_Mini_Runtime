"""Two 0.96" SSD1306 OLEDs (128x64, I2C) as the duck's eyes, one per screen.

They sit on their own bus, BSC0 on GPIO 0/1 (header pins 27/28, enabled by
`dtparam=i2c_vc=on`, see ducks/bdxv2/default.nix), never on the IMU's: that
one is bit-banged (see nix/rpi-image.nix) and a 1 KB frame on it would hold
the IMU reads for 50-100 ms, two and a half control steps. Both screens share
the bus, the right one strapped to 0x3D (its "0x78/0x7A" resistor moved to
0x7A).

The driver talks to /dev/i2c-N directly (an ioctl and write()s), so the eyes
need nothing beyond the standard library and numpy. Frames are drawn and sent
from a background thread at low priority, only when they change: the walk
loop just hands over its state with update() and never waits on the bus. A
screen that is missing or stops answering is retried every few seconds and
never stops the walk.
"""

from __future__ import annotations

import contextlib
import fcntl
import math
import os
import random
import time
from dataclasses import dataclass
from threading import Event, Lock, Thread, get_native_id

import numpy as np

WIDTH = 128
HEIGHT = 64
PAGES = HEIGHT // 8

I2C_SLAVE = 0x0703  # linux/i2c-dev.h
CONTROL_COMMAND = 0x00
CONTROL_DATA = 0x40
# Data bytes per write(): one page row. Some I2C drivers balk at long
# transfers; 128 bytes is one row of the display, a natural cut.
DATA_CHUNK = 128

DEFAULT_BUS = 0
DEFAULT_LEFT_ADDRESS = 0x3C
DEFAULT_RIGHT_ADDRESS = 0x3D
# Frames per second at most. A full frame is ~1 KB, ~23 ms per screen at
# 400 kHz: 15 fps for two screens keeps the bus ~70% busy at worst, and the
# eyes are static most of the time (nothing is sent when a frame is unchanged).
DEFAULT_FPS = 15.0
# The display thread's nice value: the control loop comes first on a 4-core
# Pi Zero 2 W that already overruns its 20 ms now and then.
THREAD_NICE = 10
# Seconds between attempts to reopen a screen that failed.
RETRY_S = 5.0
# 0-255. The SSD1306's own default is 0x7F; 0xCF is the usual module setting.
DEFAULT_CONTRAST = 0xCF

# The eye: a filled rounded rectangle, the robot-eye look (EMO, Vector).
EYE_W = 56
EYE_H = 48
EYE_R = 14
# How far the eye travels at full gaze, px.
GAZE_X_PX = 30
GAZE_Y_PX = 8
# Blinks: random gaps, a short close.
BLINK_MIN_S = 2.0
BLINK_MAX_S = 6.0
BLINK_S = 0.15
# Paused: the lids down to this share of the eye.
SLEEPY_OPEN = 0.35

# Fall detection from the accelerometer's z in the robot frame (up positive,
# m/s^2): standing it reads 9-10, lying on a side or the back ~0 or below
# (2026-12-13 fall: 10 -> -4 within 0.3 s). Hysteresis so a stumble isn't a
# fall and a fall doesn't flicker.
FALLEN_Z = 3.0
FALLEN_AFTER_S = 0.3
UPRIGHT_Z = 7.0
UPRIGHT_AFTER_S = 1.0

# The policy's head command ranges, rad (xbox_controller.py): the gaze is
# neck_pitch + head_pitch, up positive, +/-60 degrees; yaw +/-1.5, left
# positive.
GAZE_PITCH_RANGE = math.pi / 3
GAZE_YAW_RANGE = 1.5

# SSD1306 128x64 power-up, internal charge pump, horizontal addressing.
INIT_SEQUENCE = (
    0xAE,  # display off
    0xD5, 0x80,  # clock divide / oscillator
    0xA8, HEIGHT - 1,  # multiplex ratio
    0xD3, 0x00,  # display offset
    0x40,  # start line 0
    0x8D, 0x14,  # charge pump on
    0x20, 0x00,  # horizontal addressing
    0xDA, 0x12,  # COM pins: alternative, no remap (64-row panels)
    0xD9, 0xF1,  # pre-charge
    0xDB, 0x40,  # VCOMH deselect
    0xA4,  # display follows RAM
    0xA6,  # normal (not inverted)
)


class Ssd1306:
    """One SSD1306 on /dev/i2c-<bus> at <address>."""

    def __init__(
        self, bus: int, address: int, rotate_180: bool = False, contrast: int = DEFAULT_CONTRAST
    ) -> None:
        self.fd = os.open(f"/dev/i2c-{bus}", os.O_RDWR)
        try:
            fcntl.ioctl(self.fd, I2C_SLAVE, address)
            # Segment remap and COM scan direction set which way up the
            # picture is: A1/C8 for a module read with its pins on top.
            orientation = (0xA0, 0xC0) if rotate_180 else (0xA1, 0xC8)
            self.command(*INIT_SEQUENCE, *orientation, 0x81, contrast & 0xFF)
            self.show(bytes(WIDTH * PAGES))
            self.command(0xAF)  # display on
        except OSError:
            os.close(self.fd)
            raise

    def command(self, *cmds: int) -> None:
        os.write(self.fd, bytes((CONTROL_COMMAND, *cmds)))

    def show(self, frame: bytes) -> None:
        """A full frame, PAGES x WIDTH bytes (see pack)."""
        self.command(0x21, 0, WIDTH - 1, 0x22, 0, PAGES - 1)
        for i in range(0, len(frame), DATA_CHUNK):
            os.write(self.fd, bytes((CONTROL_DATA,)) + frame[i : i + DATA_CHUNK])

    def off(self) -> None:
        self.show(bytes(WIDTH * PAGES))
        self.command(0xAE)

    def close(self) -> None:
        os.close(self.fd)


def pack(img: np.ndarray) -> bytes:
    """(HEIGHT, WIDTH) bool image to SSD1306 pages: one byte per column per
    8-row page, the top row in the least significant bit."""
    bits = img.reshape(PAGES, 8, WIDTH).astype(np.uint8)
    weights = (1 << np.arange(8, dtype=np.uint8)).reshape(1, 8, 1)
    return (bits * weights).sum(axis=1).astype(np.uint8).tobytes()


_YS, _XS = np.mgrid[0:HEIGHT, 0:WIDTH]


def rounded_rect(cx: float, cy: float, w: float, h: float, r: float) -> np.ndarray:
    r = max(0.0, min(r, w / 2, h / 2))
    dx = np.maximum(np.abs(_XS - cx) - (w / 2 - r), 0)
    dy = np.maximum(np.abs(_YS - cy) - (h / 2 - r), 0)
    inside = (np.abs(_XS - cx) <= w / 2) & (np.abs(_YS - cy) <= h / 2)
    return inside & (dx * dx + dy * dy <= r * r)


def cross(cx: float, cy: float, size: float, thickness: float) -> np.ndarray:
    x, y = _XS - cx, _YS - cy
    box = (np.abs(x) <= size / 2) & (np.abs(y) <= size / 2)
    half = thickness / math.sqrt(2)
    return box & ((np.abs(x - y) <= half) | (np.abs(x + y) <= half))


@dataclass
class EyeState:
    gaze_x: float = 0.0  # -1..1, +1 toward the viewer's right
    gaze_y: float = 0.0  # -1..1, +1 up
    openness: float = 1.0  # 0 closed .. 1 open
    fallen: bool = False


def draw_eye(state: EyeState) -> np.ndarray:
    if state.fallen:
        return cross(WIDTH / 2, HEIGHT / 2, 44, 9)
    cx = WIDTH / 2 + state.gaze_x * GAZE_X_PX
    cy = HEIGHT / 2 - state.gaze_y * GAZE_Y_PX
    h = max(4.0, EYE_H * state.openness)
    # Closing from the top: the lid comes down, the bottom edge stays.
    cy += (EYE_H - h) / 2
    return rounded_rect(cx, cy, EYE_W, h, min(EYE_R, h / 2))


class OledEyes:
    def __init__(
        self,
        bus: int = DEFAULT_BUS,
        left_address: int = DEFAULT_LEFT_ADDRESS,
        right_address: int = DEFAULT_RIGHT_ADDRESS,
        rotate_180: bool = False,
        fps: float = DEFAULT_FPS,
        contrast: int = DEFAULT_CONTRAST,
    ) -> None:
        self.bus = bus
        self.addresses = {"left": left_address, "right": right_address}
        self.rotate_180 = rotate_180
        self.contrast = contrast
        self.period = 1.0 / fps
        self.screens: dict[str, Ssd1306 | None] = {"left": None, "right": None}
        self.next_retry = {"left": 0.0, "right": 0.0}
        self.last_frame: dict[str, bytes | None] = {"left": None, "right": None}
        self.reported: set[str] = set()

        self._lock = Lock()
        self._paused = False
        self._gaze = (0.0, 0.0)
        self._fallen = False
        self._low_since: float | None = None
        self._high_since: float | None = None
        self._forced: EyeState | None = None

        self._next_blink = time.time() + random.uniform(BLINK_MIN_S, BLINK_MAX_S)
        self._stop_event = Event()
        self._thread = Thread(target=self.run, name="oled-eyes", daemon=True)
        self._thread.start()

    # ---- state from the walk loop (cheap, never blocks on I2C) ----

    def update(
        self,
        paused: bool,
        head_commands: list[float] | tuple[float, ...] | None = None,
        accel_z: float | None = None,
    ) -> None:
        """head_commands: the walk's (neck_pitch, head_pitch, head_yaw,
        head_roll) rad; accel_z: the IMU's z in the robot frame, m/s^2."""
        now = time.time()
        with self._lock:
            self._paused = paused
            if head_commands is not None:
                neck, pitch, yaw, _ = head_commands
                gx = max(-1.0, min(1.0, yaw / GAZE_YAW_RANGE))
                gy = max(-1.0, min(1.0, (neck + pitch) / GAZE_PITCH_RANGE))
                # Yaw is positive to the duck's left, the viewer's right.
                self._gaze = (gx, gy)
            if accel_z is not None:
                self._update_fallen(accel_z, now)

    def _update_fallen(self, z: float, now: float) -> None:
        if z < FALLEN_Z:
            self._high_since = None
            if self._low_since is None:
                self._low_since = now
            if now - self._low_since >= FALLEN_AFTER_S:
                self._fallen = True
        elif z > UPRIGHT_Z:
            self._low_since = None
            if self._high_since is None:
                self._high_since = now
            if now - self._high_since >= UPRIGHT_AFTER_S:
                self._fallen = False
        else:
            self._low_since = None
            self._high_since = None

    @property
    def fallen(self) -> bool:
        with self._lock:
            return self._fallen

    def force(self, state: EyeState | None) -> None:
        """Show this state instead of the walk's (bring-up tests); None to
        give the eyes back to update()."""
        with self._lock:
            self._forced = state

    # ---- display thread ----

    def _state(self, now: float) -> EyeState:
        with self._lock:
            if self._forced is not None:
                return self._forced
            paused, (gx, gy), fallen = self._paused, self._gaze, self._fallen
        if fallen:
            return EyeState(fallen=True)
        if now >= self._next_blink + BLINK_S:
            self._next_blink = now + random.uniform(BLINK_MIN_S, BLINK_MAX_S)
        openness = SLEEPY_OPEN if paused else 1.0
        if self._next_blink <= now < self._next_blink + BLINK_S:
            # Down and back up over the blink.
            k = (now - self._next_blink) / BLINK_S
            openness *= abs(1 - 2 * k)
        return EyeState(gaze_x=gx, gaze_y=gy, openness=openness)

    def _screen(self, side: str, now: float) -> Ssd1306 | None:
        screen = self.screens[side]
        if screen is not None or now < self.next_retry[side]:
            return screen
        try:
            screen = Ssd1306(self.bus, self.addresses[side], self.rotate_180, self.contrast)
        except OSError as err:
            self.next_retry[side] = now + RETRY_S
            if side not in self.reported:
                print(
                    f"[eyes] {side} OLED (i2c-{self.bus} 0x{self.addresses[side]:02x}) "
                    f"unavailable: {err}; retrying every {RETRY_S:.0f}s"
                )
                self.reported.add(side)
            return None
        print(f"[eyes] {side} OLED up (i2c-{self.bus} 0x{self.addresses[side]:02x})")
        self.reported.discard(side)
        self.screens[side] = screen
        self.last_frame[side] = None
        return screen

    def _drop(self, side: str, err: OSError, now: float) -> None:
        print(f"[eyes] {side} OLED lost: {err}")
        screen = self.screens[side]
        if screen is not None:
            with contextlib.suppress(OSError):
                screen.close()
        self.screens[side] = None
        self.next_retry[side] = now + RETRY_S

    def run(self) -> None:
        # Linux priorities are per thread: this lowers only the display's.
        with contextlib.suppress(OSError):
            os.setpriority(os.PRIO_PROCESS, get_native_id(), THREAD_NICE)
        while not self._stop_event.is_set():
            start = time.time()
            frame = pack(draw_eye(self._state(start)))
            # Both eyes alike: a symmetric shape, and the gaze moves both the
            # same way, as eyes do.
            for side in ("left", "right"):
                screen = self._screen(side, start)
                if screen is None or frame == self.last_frame[side]:
                    continue
                try:
                    screen.show(frame)
                    self.last_frame[side] = frame
                except OSError as err:
                    self._drop(side, err, start)
            self._stop_event.wait(max(0.0, self.period - (time.time() - start)))

    def stop(self) -> None:
        self._stop_event.set()
        self._thread.join(timeout=2)
        for side, screen in self.screens.items():
            if screen is None:
                continue
            try:
                screen.off()
                screen.close()
            except OSError:
                pass
            self.screens[side] = None


def parse_address(value: int | str) -> int:
    return value if isinstance(value, int) else int(value, 0)


def from_config(cfg: dict) -> OledEyes:
    """duck_config.json's "oled_eyes" section (all keys optional)."""
    return OledEyes(
        bus=int(cfg.get("bus", DEFAULT_BUS)),
        left_address=parse_address(cfg.get("left_address", DEFAULT_LEFT_ADDRESS)),
        right_address=parse_address(cfg.get("right_address", DEFAULT_RIGHT_ADDRESS)),
        rotate_180=bool(cfg.get("rotate_180", False)),
        fps=float(cfg.get("fps", DEFAULT_FPS)),
        contrast=int(cfg.get("contrast", DEFAULT_CONTRAST)),
    )
