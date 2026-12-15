"""The Linux X11 desktop and screen stream the session plays through.

It mirrors vla_client.mac: LinuxDesktop is the Desktop of the session, X11Stream is its
ScreenStream. Mouse and keyboard input goes through XTEST, so an application cannot tell
it from a real device. Wayland is not served.

Text is typed with the keys the first keyboard layout already has, and pasted from the
clipboard when it holds a character that layout cannot make. The keyboard map is never
changed: on GNOME each change makes the shell load the map and bind its shortcuts again,
and a few hundred of them freeze the desktop for minutes.
"""

import ctypes
import ctypes.util

import logging
import math
import threading
import time
from collections.abc import Iterator, Sequence
from contextlib import contextmanager

import mss
import numpy as np
from Xlib import XK, X, Xatom, error
from Xlib import display as xdisplay
from Xlib.ext import xtest
from Xlib.protocol import event as xevent

from vla_client.config import STREAM_FPS
from vla_client.screen import (
    JPEG_QUALITY,
    FrameSlot,
    MouseCommand,
    NotStarted,
    PixelFrameSource,
    ScreenPoint,
    ScreenStream,
    StreamFrame,
    WindowInfo,
    sizeable,
)
from vla_protocol import Rect

log = logging.getLogger(__name__)

LEFT_BUTTON = 1
RIGHT_BUTTON = 3
WHEEL_UP = 4
WHEEL_DOWN = 5
LINES_PER_NOTCH = 3.0
TAKEOVER_PX = 25
FIRST_FRAME_TIMEOUT_S = 5.0
STALE_FRAME_S = 2.0
ALL_DESKTOPS = 0xFFFFFFFF
SKIPPED_TYPES = ("_NET_WM_WINDOW_TYPE_DOCK", "_NET_WM_WINDOW_TYPE_DESKTOP")
SETTLE_S = 0.25
KEY_GAP_S = 0.012
GROUP_SETTLE_S = 0.08
PASTE_SETTLE_S = 0.3
UNICODE_KEYSYM = 0x01000000
FIRST_LAYOUT = 0
PLAIN_COLUMN = 0
SHIFT_COLUMN = 1
XKB_USE_CORE_KBD = 0x0100
TEXT_TARGETS = ("UTF8_STRING", "text/plain;charset=utf-8", "text/plain", "STRING", "TEXT")
LATIN1_RANGES = (range(0x20, 0x7F), range(0xA0, 0x100))
CONTROL_KEYSYMS = {"\n": XK.XK_Return, "\t": XK.XK_Tab}
PAGER_SOURCE = 2
MOVE_RESIZE_FLAGS = (0b1111 << 8) | (PAGER_SOURCE << 12)
STATE_REMOVE = 0
STATE_ADD = 1
KEY_NAMES = {
    "ctrl": XK.XK_Control_L,
    "shift": XK.XK_Shift_L,
    "alt": XK.XK_Alt_L,
    "cmd": XK.XK_Super_L,
    "super": XK.XK_Super_L,
    "enter": XK.XK_Return,
    "esc": XK.XK_Escape,
    "tab": XK.XK_Tab,
    "space": XK.XK_space,
    "backspace": XK.XK_BackSpace,
    "delete": XK.XK_Delete,
    "up": XK.XK_Up,
    "down": XK.XK_Down,
    "left": XK.XK_Left,
    "right": XK.XK_Right,
    "home": XK.XK_Home,
    "end": XK.XK_End,
    "page_up": XK.XK_Page_Up,
    "page_down": XK.XK_Page_Down,
    **{f"f{number}": getattr(XK, f"XK_F{number}") for number in range(1, 13)},
}


class UserTookMouse(RuntimeError):
    pass


def keysym_of(character: str) -> int:
    if character in CONTROL_KEYSYMS:
        return CONTROL_KEYSYMS[character]
    code = ord(character)
    if any(code in latin for latin in LATIN1_RANGES):
        return code
    return UNICODE_KEYSYM | code


class XkbState(ctypes.Structure):
    _fields_ = [
        ("group", ctypes.c_ubyte),
        ("locked_group", ctypes.c_ubyte),
        ("base_group", ctypes.c_ushort),
        ("latched_group", ctypes.c_ushort),
        ("mods", ctypes.c_ubyte),
        ("base_mods", ctypes.c_ubyte),
        ("latched_mods", ctypes.c_ubyte),
        ("locked_mods", ctypes.c_ubyte),
        ("compat_state", ctypes.c_ubyte),
        ("grab_mods", ctypes.c_ubyte),
        ("compat_grab_mods", ctypes.c_ubyte),
        ("lookup_mods", ctypes.c_ubyte),
        ("compat_lookup_mods", ctypes.c_ubyte),
        ("ptr_buttons", ctypes.c_ushort),
    ]


class LayoutGroup:
    """Reads and locks the keyboard layout in force, which XKB calls the group."""

    def __init__(self) -> None:
        self.x11 = ctypes.CDLL(ctypes.util.find_library("X11") or "libX11.so.6")
        self.x11.XOpenDisplay.restype = ctypes.c_void_p
        self.x11.XOpenDisplay.argtypes = [ctypes.c_char_p]
        self.x11.XkbGetState.argtypes = [ctypes.c_void_p, ctypes.c_uint, ctypes.POINTER(XkbState)]
        self.x11.XkbLockGroup.argtypes = [ctypes.c_void_p, ctypes.c_uint, ctypes.c_uint]
        self.x11.XSync.argtypes = [ctypes.c_void_p, ctypes.c_int]
        self.connection = self.x11.XOpenDisplay(None)
        if not self.connection:
            raise RuntimeError("cannot open the X display to read the keyboard layout")

    def current(self) -> int:
        state = XkbState()
        self.x11.XkbGetState(self.connection, XKB_USE_CORE_KBD, ctypes.byref(state))
        return int(state.group)

    def lock(self, group: int) -> None:
        self.x11.XkbLockGroup(self.connection, XKB_USE_CORE_KBD, group)
        self.x11.XSync(self.connection, 0)


class Clipboard:
    """Owns the CLIPBOARD selection and hands its text to whoever pastes."""

    def __init__(self) -> None:
        self.display = xdisplay.Display()
        self.window = self.display.screen().root.create_window(0, 0, 1, 1, 0, X.CopyFromParent)
        self.text = b""
        self.targets = self.display.intern_atom("TARGETS")
        self.kinds = [self.display.intern_atom(name) for name in TEXT_TARGETS]
        threading.Thread(target=self.serve, name="clipboard", daemon=True).start()

    def offer(self, text: str) -> None:
        self.text = text.encode()
        self.window.set_selection_owner(self.display.intern_atom("CLIPBOARD"), X.CurrentTime)
        self.display.flush()

    def serve(self) -> None:
        while True:
            asked = self.display.next_event()
            if asked.type == X.SelectionRequest:
                self.answer(asked)

    def answer(self, asked) -> None:
        holder = asked.property or asked.target
        try:
            if asked.target == self.targets:
                asked.requestor.change_property(holder, Xatom.ATOM, 32, [self.targets, *self.kinds])
            elif asked.target in self.kinds:
                asked.requestor.change_property(holder, asked.target, 8, self.text)
            else:
                holder = X.NONE
            reply = xevent.SelectionNotify(
                time=asked.time,
                requestor=asked.requestor,
                selection=asked.selection,
                target=asked.target,
                property=holder,
            )
            asked.requestor.send_event(reply)
            self.display.flush()
        except error.XError:
            log.warning("a paste request could not be answered")


def monitor_rect(monitor: dict) -> Rect:
    return Rect(monitor["left"], monitor["top"], monitor["width"], monitor["height"])


class LinuxDesktop:
    def __init__(self, takeover_px: int = TAKEOVER_PX, lines_per_notch: float = LINES_PER_NOTCH) -> None:
        self.display = xdisplay.Display()
        if not self.display.has_extension("XTEST"):
            raise RuntimeError("the X server has no XTEST extension, so no input can be sent")
        self.root = self.display.screen().root
        self.lock = threading.RLock()
        self.takeover_px = takeover_px
        self.lines_per_notch = lines_per_notch
        self.left_down = False
        self.right_down = False
        self.scroll_lines = 0.0
        self.last_commanded: ScreenPoint | None = None
        self.layout = LayoutGroup()
        self.clipboard = Clipboard()
        self.shift = self.display.keysym_to_keycode(XK.XK_Shift_L)

    def display_rects(self) -> tuple[Rect, ...]:
        with mss.MSS() as source:
            return tuple(monitor_rect(monitor) for monitor in source.monitors[1:])

    def position(self) -> ScreenPoint:
        with self.lock:
            pointer = self.root.query_pointer()
        return ScreenPoint(pointer.root_x, pointer.root_y)

    def begin_action(self) -> None:
        with self.lock:
            self.last_commanded = None
            self.scroll_lines = 0.0

    def require_untouched(self) -> None:
        if self.last_commanded is None:
            return
        now = self.position()
        moved = math.hypot(now.x - self.last_commanded.x, now.y - self.last_commanded.y)
        if moved > self.takeover_px:
            raise UserTookMouse(
                f"the pointer moved {moved:.0f} px between two commands of the model, so the user took the mouse"
            )

    def apply(self, command: MouseCommand) -> None:
        with self.lock:
            self.require_untouched()
            self.move_pointer(command.position)
            if command.left_down != self.left_down:
                self.post_button(LEFT_BUTTON, command.left_down)
                self.left_down = command.left_down
            if command.right_down != self.right_down:
                self.post_button(RIGHT_BUTTON, command.right_down)
                self.right_down = command.right_down
            if command.scroll_ticks:
                self.scroll_lines += command.scroll_ticks
                notches = math.trunc(self.scroll_lines / self.lines_per_notch)
                self.scroll_lines -= notches * self.lines_per_notch
                self.post_wheel(notches)
            self.display.sync()

    def move_pointer(self, point: ScreenPoint) -> None:
        xtest.fake_input(self.display, X.MotionNotify, x=point.x, y=point.y)
        self.last_commanded = point

    def post_button(self, button: int, down: bool) -> None:
        xtest.fake_input(self.display, X.ButtonPress if down else X.ButtonRelease, button)

    def post_wheel(self, notches: int) -> None:
        button = WHEEL_UP if notches > 0 else WHEEL_DOWN
        for _ in range(abs(notches)):
            self.post_button(button, True)
            self.post_button(button, False)

    def wheel(self, at: ScreenPoint, notches: int) -> None:
        with self.lock:
            self.move_pointer(at)
            self.post_wheel(notches)
            self.display.sync()

    def release_all(self) -> None:
        with self.lock:
            if self.left_down:
                self.post_button(LEFT_BUTTON, False)
                self.left_down = False
            if self.right_down:
                self.post_button(RIGHT_BUTTON, False)
                self.right_down = False
            self.display.sync()

    def key_for(self, character: str) -> tuple[int, bool] | None:
        """The key of the first layout that makes the character, and whether it takes shift."""
        columns = {column: keycode for keycode, column in self.display.keysym_to_keycodes(keysym_of(character))}
        if PLAIN_COLUMN in columns:
            return columns[PLAIN_COLUMN], False
        if SHIFT_COLUMN in columns:
            return columns[SHIFT_COLUMN], True
        return None

    def untypeable(self, text: str) -> list[str]:
        with self.lock:
            return [character for character in dict.fromkeys(text) if self.key_for(character) is None]

    def type_text(self, text: str) -> None:
        with self.lock:
            if self.untypeable(text):
                self.paste(text)
            else:
                self.type_keys(text)

    def type_keys(self, text: str) -> None:
        keys = [self.key_for(character) for character in text]
        with self.first_layout():
            for keycode, shifted in keys:
                if shifted:
                    xtest.fake_input(self.display, X.KeyPress, self.shift)
                self.tap(keycode)
                if shifted:
                    xtest.fake_input(self.display, X.KeyRelease, self.shift)
                    self.display.sync()
                time.sleep(KEY_GAP_S)

    def paste(self, text: str) -> None:
        self.clipboard.offer(text)
        time.sleep(PASTE_SETTLE_S)
        self.press_keys(["ctrl", "v"])
        time.sleep(PASTE_SETTLE_S)

    @contextmanager
    def first_layout(self) -> Iterator[None]:
        before = self.layout.current()
        if before != FIRST_LAYOUT:
            self.layout.lock(FIRST_LAYOUT)
            time.sleep(GROUP_SETTLE_S)
        try:
            yield
        finally:
            if before != FIRST_LAYOUT:
                time.sleep(GROUP_SETTLE_S)
                self.layout.lock(before)

    def tap(self, keycode: int) -> None:
        xtest.fake_input(self.display, X.KeyPress, keycode)
        xtest.fake_input(self.display, X.KeyRelease, keycode)
        self.display.sync()

    def press_keys(self, keys: Sequence[str]) -> None:
        if not keys:
            raise ValueError("no keys given")
        with self.lock, self.first_layout():
            keycodes = [self.resolve_key(name) for name in keys]
            try:
                for keycode in keycodes:
                    xtest.fake_input(self.display, X.KeyPress, keycode)
                self.display.sync()
            finally:
                for keycode in reversed(keycodes):
                    xtest.fake_input(self.display, X.KeyRelease, keycode)
                self.display.sync()

    def resolve_key(self, name: str) -> int:
        if name in KEY_NAMES:
            keysym = KEY_NAMES[name]
        elif len(name) == 1:
            keysym = keysym_of(name)
        else:
            raise ValueError(f"unknown key {name!r}; use one of {', '.join(sorted(KEY_NAMES))} or one character")
        keycode = self.display.keysym_to_keycode(keysym)
        if not keycode:
            raise ValueError(f"no key of this keyboard makes {name!r}")
        return keycode

    def atom(self, name: str) -> int:
        return self.display.intern_atom(name)

    def read_property(self, window, name: str) -> list | bytes | None:
        reply = window.get_full_property(self.atom(name), X.AnyPropertyType)
        return None if reply is None else reply.value

    def window(self, window_id: int):
        return self.display.create_resource_object("window", window_id)

    def list_windows(self) -> tuple[WindowInfo, ...]:
        with self.lock:
            ids = self.read_property(self.root, "_NET_CLIENT_LIST_STACKING") or []
            current = self.read_property(self.root, "_NET_CURRENT_DESKTOP")
            desktop = None if current is None else current[0]
            infos = [self.window_info(window_id, desktop) for window_id in ids]
        return sizeable([info for info in infos if info is not None])

    def window_info(self, window_id: int, desktop: int | None) -> WindowInfo | None:
        window = self.window(window_id)
        try:
            if not self.is_shown(window, desktop):
                return None
            geometry = window.get_geometry()
            origin = self.root.translate_coords(window, 0, 0)
            left, right, top, bottom = self.frame_extents(window)
            rect = Rect(
                origin.x + left, origin.y + top, geometry.width - left - right, geometry.height - top - bottom
            )
            title = self.read_property(window, "_NET_WM_NAME") or window.get_wm_name() or ""
            owner = (window.get_wm_class() or ("", ""))[1]
        except (error.BadWindow, error.BadMatch, error.BadDrawable):
            return None
        if rect.w < 1 or rect.h < 1:
            return None
        return WindowInfo(window_id, owner, title.decode(errors="replace") if isinstance(title, bytes) else title, rect)

    def is_shown(self, window, desktop: int | None) -> bool:
        states = self.read_property(window, "_NET_WM_STATE") or []
        if self.atom("_NET_WM_STATE_HIDDEN") in states:
            return False
        kinds = self.read_property(window, "_NET_WM_WINDOW_TYPE") or []
        if any(self.atom(name) in kinds for name in SKIPPED_TYPES):
            return False
        on = self.read_property(window, "_NET_WM_DESKTOP")
        return desktop is None or on is None or on[0] in (desktop, ALL_DESKTOPS)

    def frame_extents(self, window) -> tuple[int, int, int, int]:
        extents = self.read_property(window, "_GTK_FRAME_EXTENTS")
        return tuple(extents[:4]) if extents is not None and len(extents) >= 4 else (0, 0, 0, 0)

    def active_window(self) -> int | None:
        with self.lock:
            active = self.read_property(self.root, "_NET_ACTIVE_WINDOW")
        return None if active is None or not active[0] else int(active[0])

    def window_title(self, window_id: int) -> str:
        with self.lock:
            window = self.window(window_id)
            title = self.read_property(window, "_NET_WM_NAME") or window.get_wm_name() or ""
        return title.decode(errors="replace") if isinstance(title, bytes) else title

    def send_to_root(self, window, message: str, data: list[int]) -> None:
        request = xevent.ClientMessage(window=window, client_type=self.atom(message), data=(32, data))
        self.root.send_event(request, event_mask=X.SubstructureRedirectMask | X.SubstructureNotifyMask)

    def activate(self, window_id: int) -> None:
        with self.lock:
            self.send_to_root(self.window(window_id), "_NET_ACTIVE_WINDOW", [PAGER_SOURCE, X.CurrentTime, 0, 0, 0])
            self.display.sync()

    def set_maximized(self, window_id: int, maximized: bool) -> None:
        with self.lock:
            action = STATE_ADD if maximized else STATE_REMOVE
            sides = [self.atom("_NET_WM_STATE_MAXIMIZED_VERT"), self.atom("_NET_WM_STATE_MAXIMIZED_HORZ")]
            self.send_to_root(self.window(window_id), "_NET_WM_STATE", [action, *sides, PAGER_SOURCE, 0])
            self.display.sync()

    def place(self, window_id: int, rect: Rect) -> None:
        self.set_maximized(window_id, False)
        time.sleep(SETTLE_S)
        with self.lock:
            window = self.window(window_id)
            left, right, top, bottom = self.frame_extents(window)
            data = [MOVE_RESIZE_FLAGS, rect.x - left, rect.y - top, rect.w + left + right, rect.h + top + bottom]
            self.send_to_root(window, "_NET_MOVERESIZE_WINDOW", data)
            self.display.sync()


class X11Stream(ScreenStream):
    def __init__(self, fps: float = STREAM_FPS, *, with_cursor: bool = True) -> None:
        if fps <= 0:
            raise ValueError(f"fps must be positive, got {fps}")
        self.fps = fps
        self.with_cursor = with_cursor
        self.slot: FrameSlot | NotStarted = NotStarted()
        self.thread: threading.Thread | None = None
        self.stopping = threading.Event()

    def start(self, display: Rect) -> None:
        if self.thread is not None:
            raise RuntimeError("screen stream is already started")
        slot = self.slot = FrameSlot(display)
        self.stopping = threading.Event()
        self.thread = threading.Thread(
            target=self.run, args=(slot, display, self.stopping), name="x11-capture", daemon=True
        )
        self.thread.start()
        try:
            slot.wait_for_first(FIRST_FRAME_TIMEOUT_S)
        except BaseException:
            self.stop()
            raise

    def run(self, slot: FrameSlot, display: Rect, stopping: threading.Event) -> None:
        region = {"left": display.x, "top": display.y, "width": display.w, "height": display.h}
        try:
            with mss.MSS(with_cursor=self.with_cursor) as source:
                while not stopping.is_set():
                    began = time.monotonic()
                    shot = source.grab(region)
                    pixels = np.frombuffer(shot.bgra, dtype=np.uint8).reshape(shot.height, shot.width, 4)
                    slot.put(pixels, began)
                    stopping.wait(max(0.0, 1.0 / self.fps - (time.monotonic() - began)))
        except Exception as failed:  # noqa: BLE001
            slot.fail(failed)

    def latest(self) -> StreamFrame:
        frame = self.slot.get()
        silent_s = time.monotonic() - frame.captured_at
        if silent_s > STALE_FRAME_S:
            raise RuntimeError(f"the screen stream sent no frame for {silent_s:.1f} s")
        return frame

    def stop(self) -> None:
        thread, self.thread = self.thread, None
        self.slot = NotStarted()
        self.stopping.set()
        if thread is not None:
            thread.join(FIRST_FRAME_TIMEOUT_S)


class X11FrameSource(PixelFrameSource):
    def __init__(self, fps: float = STREAM_FPS, quality: int = JPEG_QUALITY) -> None:
        super().__init__(X11Stream(fps), quality)
