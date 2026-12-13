"""Two 0.96" SSD1306 OLEDs (128x64, I2C) as the duck's eyes, one per screen.

Hardware (bdxv2, 2026-12): "Hoembpn" 0.96" OLED modules, sold in packs of 3
as "Module d'écran OLED 0,96 pouces, interface I2C, 128x64, 4 broches,
blanc": SSD1306 controller, board marked JMD0.96D-1 on the back, with its
own 3.3 V regulator (U2) and pull-ups on SDA/SCL. Header order,
screen facing you, pins on top: GND - VCC - SCL - SDA (GND first, unlike
many modules: swapping it with VCC kills the screen).

Wiring, both screens in parallel on the same four wires (I2C is a bus; their
pull-ups end up in parallel, which is fine):

    screen   Pi Zero 2 W header
    VCC      pin 1   3.3 V   (not 5 V: the module's pull-ups go to VCC
                              and the Pi's GPIOs only take 3.3 V)
    GND      pin 9   GND     (or 6, 14, 20, 25...)
    SCL      pin 28  GPIO1   (physical pin 28, BSC0 SCL)
    SDA      pin 27  GPIO0   (physical pin 27, BSC0 SDA; not GPIO27,
                              which is pin 13, the right foot sensor)

Addresses: both modules ship at 0x3C (0x78 in the board's 8-bit notation).
On the right eye's module, the resistor marked 472 by the "0x78 [] [] 0x7A"
label (back, top left) was desoldered from its 0x78 pads and soldered on
the 0x7A pads: that screen answers at 0x3D. A solder bridge across the 0x7A
pads does the same if the resistor is lost. Check with
`i2cdetect -y 0` (or open-duck-oled-eyes-test --scan): 3c and 3d.

They sit on their own bus, BSC0 on GPIO 0/1 (enabled by `dtparam=i2c_vc=on`,
see ducks/bdxv2/default.nix; /dev/i2c-0 is "i2c-11-mux (chan_id 0)"), never
on the IMU's: that one is bit-banged (see nix/rpi-image.nix) and a 1 KB
frame on it would hold the IMU reads for 50-100 ms, two and a half control
steps.

The driver talks to /dev/i2c-N directly (an ioctl and write()s), so the eyes
need nothing beyond the standard library and numpy. Frames are drawn and sent
from a background thread at low priority, only when they change: the walk
loop just hands over its state with update() and never waits on the bus. A
screen that is missing or stops answering is retried every few seconds and
never stops the walk.

Four styles (STYLES), switched with the D-pad's left/right during the walk
and remembered in ~/.oled_eyes_style: "robot", a filled rounded block that
moves as a whole; "cartoon", "realistic" and "anime", whole eyes whose
iris/pupil looks around inside the eye and whose upper lid comes down to
blink and when paused.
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


def disk(cx: float, cy: float, r: float) -> np.ndarray:
    return (_XS - cx) ** 2 + (_YS - cy) ** 2 <= r * r


@dataclass
class EyeState:
    gaze_x: float = 0.0  # -1..1, +1 toward the viewer's right
    gaze_y: float = 0.0  # -1..1, +1 up
    openness: float = 1.0  # 0 closed .. 1 open
    fallen: bool = False


# ---- "robot": a filled rounded rectangle that moves as a whole ----


def draw_robot(state: EyeState) -> np.ndarray:
    if state.fallen:
        return cross(WIDTH / 2, HEIGHT / 2, 44, 9)
    cx = WIDTH / 2 + state.gaze_x * GAZE_X_PX
    cy = HEIGHT / 2 - state.gaze_y * GAZE_Y_PX
    h = max(4.0, EYE_H * state.openness)
    # Closing from the top: the lid comes down, the bottom edge stays.
    cy += (EYE_H - h) / 2
    return rounded_rect(cx, cy, EYE_W, h, min(EYE_R, h / 2))


# ---- whole eyes: the white, an iris/pupil that looks around inside it, lids ----

CX, CY = WIDTH / 2, HEIGHT / 2
# Half the width of a lowered lid's rim line, px.
LID_HALF_WIDTH = 54


def ellipse(a: float, b: float) -> np.ndarray:
    return ((_XS - CX) / a) ** 2 + ((_YS - CY) / b) ** 2 <= 1


def almond(a: float, top: float, bottom: float) -> np.ndarray:
    """An eye shape with pointed corners: a high upper arc, a flatter lower one."""
    u = np.clip(1 - ((_XS - CX) / a) ** 2, 0, None)
    y = _YS - CY
    return (np.abs(_XS - CX) <= a) & (y >= -top * u**0.6) & (y <= bottom * u**0.9)


def upper_lid(
    openness: float, top: float, height: float, curve: float
) -> tuple[np.ndarray, np.ndarray]:
    """(covered, edge): the upper lid down to `openness` of the eye's height,
    its edge bowed down by `curve` px at the middle; edge is a 2 px line."""
    x = (_XS - CX) / (WIDTH / 2)
    edge_y = CY - top + (1 - openness) * height + curve * (1 - x * x)
    covered = edge_y > _YS
    edge = (edge_y <= _YS) & (edge_y + 2 > _YS)
    return covered, edge


def look(state: EyeState, max_x: float, max_y: float) -> tuple[float, float]:
    return CX + state.gaze_x * max_x, CY - state.gaze_y * max_y


def finish(
    white: np.ndarray, state: EyeState, top: float, height: float, curve: float, lid_line: bool
) -> np.ndarray:
    """Lower the upper lid over `white` (the eye drawn open)."""
    if state.openness >= 1.0:
        return white
    covered, edge = upper_lid(state.openness, top, height, curve)
    out = white & ~covered
    if lid_line:
        # The lid's rim, drawn across the eye's width so a closed eye reads
        # as a line rather than nothing.
        out |= edge & (np.abs(_XS - CX) <= LID_HALF_WIDTH)
    return out


def draw_cartoon(state: EyeState) -> np.ndarray:
    """A big white oval, a big black pupil with two highlights."""
    a, b, r = 58.0, 30.0, 15.0
    white = ellipse(a, b)
    if state.fallen:
        return white & ~cross(CX, CY, 34, 7)
    px, py = look(state, a - r - 10, b - r - 3)
    white &= ~disk(px, py, r)
    white |= disk(px - 6, py - 6, 4.5) | disk(px + 5, py + 6, 2)
    return finish(white, state, b, 2 * b, 4, lid_line=True)


def draw_realistic(state: EyeState) -> np.ndarray:
    """An almond eye: the white, a striated iris, the pupil, a highlight."""
    a, top, bottom, r_iris, r_pupil = 60.0, 30.0, 24.0, 18.0, 8.0
    white = almond(a, top, bottom)
    if state.fallen:
        return white & ~cross(CX, CY - 2, 30, 6)
    px, py = look(state, a - r_iris - 14, 7)
    dx, dy = _XS - px, _YS - py
    rr = np.hypot(dx, dy)
    theta = np.arctan2(dy, dx)
    iris = rr <= r_iris
    # Radial streaks between the pupil and the iris' rim, and the rim itself.
    streaks = (rr > r_pupil + 2) & (rr < r_iris - 3) & (np.sin(16 * theta) > 0.6)
    rim = (rr > r_iris - 2) & (rr <= r_iris)
    white &= ~iris
    white |= streaks & ~rim & almond(a, top, bottom)
    white |= disk(px - 5, py - 5, 3)
    return finish(white, state, top, top + bottom, 5, lid_line=True)


def draw_anime(state: EyeState) -> np.ndarray:
    """A tall rounded iris filling most of the eye, two big highlights, a
    thick upper lash line; no white of the eye, as in anime."""
    if state.fallen:
        return cross(CX, CY + 2, 40, 7) | lash_line(CY - 26)
    px, py = look(state, 22, 4)
    iris = (((_XS - px) / 22) ** 2 + ((_YS - py - 2) / 26) ** 2) <= 1
    inner = (((_XS - px) / 16) ** 2 + ((_YS - py) / 20) ** 2) <= 1
    eye = iris & ~inner
    # A lighter lower half of the iris, dithered.
    eye |= inner & (py + 4 < _YS) & (((_XS + _YS) % 3) == 0)
    eye |= disk(px - 7, py - 9, 6) | disk(px + 8, py + 8, 3)
    eye |= lash_line(CY - 26)
    eye &= _YS >= CY - 27
    if state.openness < 1.0:
        lid_y = CY - 26 + (1 - state.openness) * 52
        eye = (eye & (lid_y + 3 < _YS)) | lash_line(lid_y)
    return eye


def lash_line(y0: float) -> np.ndarray:
    x = (_XS - CX) / 34
    curve = y0 + 4 * x * x
    return (np.abs(_XS - CX) <= 36) & (curve - 2 <= _YS) & (curve + 2 >= _YS) | (
        # The flick at the outer corner.
        (_XS - CX > 28)
        & (_XS - CX < 44)
        & (np.abs(_YS - (curve - (_XS - CX - 28) * 0.5)) <= 1.5)
    )


# In the order the D-pad cycles through them.
STYLES = {
    "robot": draw_robot,
    "cartoon": draw_cartoon,
    "realistic": draw_realistic,
    "anime": draw_anime,
}
DEFAULT_STYLE = "robot"
# The last style chosen with the D-pad, kept across walk restarts and reboots
# (the walk's HOME is /var/lib/open-duck, which persists).
STYLE_FILE = os.path.expanduser("~/.oled_eyes_style")


def draw_eye(state: EyeState, style: str = DEFAULT_STYLE, mirrored: bool = False) -> np.ndarray:
    """The eye as drawn for the duck's left eye (on the viewer's right, its
    outer corner to the right); mirrored for the right eye, the gaze kept
    pointing the same way."""
    if not mirrored:
        return STYLES[style](state)
    flipped = EyeState(-state.gaze_x, state.gaze_y, state.openness, state.fallen)
    return STYLES[style](flipped)[:, ::-1]


class OledEyes:
    def __init__(
        self,
        bus: int = DEFAULT_BUS,
        left_address: int = DEFAULT_LEFT_ADDRESS,
        right_address: int = DEFAULT_RIGHT_ADDRESS,
        rotate_180: bool = False,
        fps: float = DEFAULT_FPS,
        contrast: int = DEFAULT_CONTRAST,
        style: str = DEFAULT_STYLE,
    ) -> None:
        self.bus = bus
        self.style = load_style(style)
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

    def next_style(self, step: int = 1) -> str:
        """Switch to the next (or, step=-1, previous) style and remember it."""
        names = list(STYLES)
        with self._lock:
            self.style = names[(names.index(self.style) + step) % len(names)]
            style = self.style
        print(f"[eyes] style {style}")
        try:
            with open(STYLE_FILE, "w") as f:
                f.write(style + "\n")
        except OSError as err:
            print(f"[eyes] couldn't save the style to {STYLE_FILE}: {err}")
        return style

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
            state = self._state(start)
            with self._lock:
                style = self.style
            # The gaze moves both eyes the same way, as eyes do; the right one
            # is the left one's mirror image (lashes, corners).
            for side in ("left", "right"):
                screen = self._screen(side, start)
                if screen is None:
                    continue
                frame = pack(draw_eye(state, style, mirrored=side == "right"))
                if frame == self.last_frame[side]:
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


def load_style(default: str) -> str:
    """The style saved by the D-pad if any, else `default` (from the config)."""
    try:
        with open(STYLE_FILE) as f:
            saved = f.read().strip()
        if saved in STYLES:
            return saved
    except OSError:
        pass
    if default not in STYLES:
        print(f"[eyes] unknown style {default!r}, using {DEFAULT_STYLE} ({', '.join(STYLES)})")
        return DEFAULT_STYLE
    return default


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
        style=str(cfg.get("style", DEFAULT_STYLE)),
    )
