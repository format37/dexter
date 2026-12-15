"""Holds one Dexter-1 session on this desktop and plays the commands a local socket brings."""

import io
import json
import logging
import socketserver
import threading
import time
from collections.abc import Callable
from pathlib import Path

from PIL import Image

from vla_client.linux import LinuxDesktop, UserTookMouse, X11FrameSource
from vla_client.screen import MouseCommand, ScreenPoint
from vla_client.session import ENDED_PHASES, EndRule, FixedEndpoint, Phase, ThinSession
from vla_protocol import Platform, Rect

log = logging.getLogger("dexter_linux")

PACKAGE_VERSION = "0.1.0"
READY_POLL_S = 0.2
CLICK_GAP_S = 0.06
ACTIVATE_SETTLE_S = 0.4
BUTTONS = {"left": (True, False), "right": (False, True)}
UNLOCKED = frozenset({"state", "stop"})


def as_rect(raw: list[int] | None) -> Rect | None:
    return None if raw is None else Rect(*(int(value) for value in raw))


def as_list(rect: Rect) -> list[int]:
    return [rect.x, rect.y, rect.w, rect.h]


class Driver:
    def __init__(self, url: str, key: str | None, actions_log: Path) -> None:
        self.desktop = LinuxDesktop()
        self.session = ThinSession(
            FixedEndpoint(url, key), self.desktop, X11FrameSource(), Platform.LINUX, PACKAGE_VERSION
        )
        self.actions_log = actions_log
        self.busy = threading.Lock()
        self.stopped = threading.Event()
        self.view: Rect | None = None
        self.capture: Rect | None = None
        self.focus: int | None = None
        self.quit = threading.Event()
        self.commands: dict[str, Callable[[dict], dict]] = {
            "state": self.state,
            "view": self.set_view,
            "pointer": self.pointer,
            "type": self.type_text,
            "key": self.key,
            "click": self.click,
            "move": self.move,
            "wheel": self.wheel,
            "frame": self.frame,
            "windows": self.windows,
            "activate": self.activate,
            "place": self.place,
            "maximize": self.maximize,
            "stop": self.stop,
            "quit": self.end,
        }

    def open(self) -> None:
        self.session.open()

    def call(self, request: dict) -> dict:
        name = request.get("cmd")
        if name not in self.commands:
            return {"ok": False, "error": f"unknown command {name!r}; have {', '.join(self.commands)}"}
        began = time.monotonic()
        try:
            if name in UNLOCKED:
                answer = self.commands[name](request)
            elif not self.busy.acquire(blocking=False):
                return {"ok": False, "error": "another command plays; send stop first"}
            else:
                try:
                    answer = self.commands[name](request)
                finally:
                    self.busy.release()
            answer = {"ok": True, **answer}
        except UserTookMouse as took:
            answer = {"ok": False, "error": str(took), "took_control": True}
        except Exception as failed:
            log.exception("the command %s failed", name)
            answer = {"ok": False, "error": f"{type(failed).__name__}: {failed}"}
        self.record(request, answer, time.monotonic() - began)
        return answer

    def record(self, request: dict, answer: dict, seconds: float) -> None:
        if request.get("cmd") in ("state", "frame", "windows"):
            return
        line = {"at": time.strftime("%H:%M:%S"), "took_s": round(seconds, 2), "request": request, "answer": answer}
        with self.actions_log.open("a") as out:
            out.write(json.dumps(line, ensure_ascii=False) + "\n")

    def state(self, request: dict) -> dict:
        state = self.session.state()
        pointer = self.desktop.position()
        return {
            "phase": state.phase.value,
            "detail": state.detail,
            "model": state.model,
            "view": None if self.view is None else as_list(self.view),
            "capture": None if self.capture is None else as_list(self.capture),
            "pointer": [pointer.x, pointer.y],
            "focus": self.focus,
            "in_front": self.desktop.active_window(),
        }

    def await_ready(self, timeout_s: float) -> None:
        deadline = time.monotonic() + timeout_s
        while time.monotonic() < deadline:
            state = self.session.state()
            if state.phase is Phase.READY:
                return
            if state.phase in ENDED_PHASES:
                raise RuntimeError(state.shown())
            time.sleep(READY_POLL_S)
        raise TimeoutError(f"the session was not ready within {timeout_s:g} s: {self.session.state().shown()}")

    def set_view(self, request: dict) -> dict:
        wanted = as_rect(request["rect"])
        link = self.session.require_ready("the view")
        self.capture = self.session.fit_pointer_view(link, wanted)
        self.view = wanted
        return {"view": as_list(wanted), "capture": as_list(self.capture)}

    def pointer(self, request: dict) -> dict:
        view = as_rect(request.get("view")) or self.view
        self.stopped.clear()
        self.desktop.begin_action()
        end = self.session.play_pointer(
            request["instruction"],
            view,
            float(request.get("timeout_s", 15.0)),
            self.stopped,
            EndRule(request.get("end", "release")),
        )
        at = self.desktop.position()
        return {"how": end.how.value, "seconds": end.seconds, "pointer": [at.x, at.y]}

    def require_focus(self) -> None:
        active = self.desktop.active_window()
        if self.focus is not None and active != self.focus:
            raise RuntimeError(
                f"window {active} is in front, not the guarded window {self.focus}, so no keys were sent"
            )

    def type_text(self, request: dict) -> dict:
        self.require_focus()
        pasted = bool(self.desktop.untypeable(request["text"]))
        self.session.type_text(request["text"])
        return {"typed": len(request["text"]), "method": "paste" if pasted else "keys"}

    def key(self, request: dict) -> dict:
        self.require_focus()
        self.session.send_keys(list(request["keys"]))
        return {"pressed": request["keys"]}

    def click(self, request: dict) -> dict:
        at = ScreenPoint(int(request["x"]), int(request["y"]))
        left, right = BUTTONS[request.get("button", "left")]
        self.desktop.begin_action()
        self.desktop.apply(MouseCommand(at, False, False, 0))
        for _ in range(int(request.get("count", 1))):
            time.sleep(CLICK_GAP_S)
            self.desktop.apply(MouseCommand(at, left, right, 0))
            time.sleep(CLICK_GAP_S)
            self.desktop.apply(MouseCommand(at, False, False, 0))
        return {"clicked": [at.x, at.y]}

    def move(self, request: dict) -> dict:
        at = ScreenPoint(int(request["x"]), int(request["y"]))
        self.desktop.begin_action()
        self.desktop.apply(MouseCommand(at, False, False, 0))
        return {"moved": [at.x, at.y]}

    def wheel(self, request: dict) -> dict:
        at = ScreenPoint(int(request["x"]), int(request["y"]))
        self.desktop.begin_action()
        self.desktop.wheel(at, int(request["notches"]))
        return {"wheel": int(request["notches"])}

    def frame(self, request: dict) -> dict:
        rect = as_rect(request.get("view")) or self.capture or self.view
        jpeg = self.session.frame(rect)
        image = Image.open(io.BytesIO(jpeg))
        shown = rect or self.session.require_display()
        max_side = request.get("max_side")
        if max_side and max(image.size) > max_side:
            image.thumbnail((max_side, max_side), Image.LANCZOS)
        image.save(request["path"], quality=85)
        return {"path": request["path"], "rect": as_list(shown), "size": list(image.size)}

    def windows(self, request: dict) -> dict:
        return {
            "displays": [as_list(rect) for rect in self.desktop.display_rects()],
            "windows": [
                {"id": window.id, "label": window.label, "rect": as_list(window.rect)}
                for window in self.desktop.list_windows()
            ],
        }

    def activate(self, request: dict) -> dict:
        self.desktop.activate(int(request["id"]))
        self.focus = int(request["id"])
        time.sleep(ACTIVATE_SETTLE_S)
        return {"activated": self.focus, "in_front": self.desktop.active_window() == self.focus}

    def place(self, request: dict) -> dict:
        self.desktop.place(int(request["id"]), as_rect(request["rect"]))
        return {"placed": int(request["id"])}

    def maximize(self, request: dict) -> dict:
        self.desktop.set_maximized(int(request["id"]), bool(request.get("on", True)))
        return {"maximized": bool(request.get("on", True))}

    def stop(self, request: dict) -> dict:
        self.stopped.set()
        return {"stopping": True}

    def end(self, request: dict) -> dict:
        self.stopped.set()
        self.quit.set()
        return {"closing": True}


class Handler(socketserver.StreamRequestHandler):
    def handle(self) -> None:
        line = self.rfile.readline()
        if not line.strip():
            return
        try:
            answer = self.server.driver.call(json.loads(line))
        except json.JSONDecodeError as bad:
            answer = {"ok": False, "error": f"the request is not JSON: {bad}"}
        self.wfile.write(json.dumps(answer, ensure_ascii=False).encode() + b"\n")


class CommandServer(socketserver.ThreadingMixIn, socketserver.UnixStreamServer):
    daemon_threads = True

    def __init__(self, path: str, driver: Driver) -> None:
        super().__init__(path, Handler)
        self.driver = driver


def serve(url: str, key: str | None, socket_path: Path, actions_log: Path, ready_s: float) -> None:
    socket_path.unlink(missing_ok=True)
    driver = Driver(url, key, actions_log)
    server = CommandServer(str(socket_path), driver)
    threading.Thread(target=server.serve_forever, name="commands", daemon=True).start()
    try:
        driver.open()
        log.info("the session opens against %s", url)
        driver.await_ready(ready_s)
        log.info("session ready, model %s", driver.session.state().model)
        driver.quit.wait()
    finally:
        log.info("closing: %s", driver.session.state().shown())
        try:
            driver.session.close()
        finally:
            server.shutdown()
            socket_path.unlink(missing_ok=True)
