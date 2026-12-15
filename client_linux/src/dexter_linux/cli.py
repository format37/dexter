"""dexter-linux: run the session daemon, or send it one command."""

import argparse
import json
import logging
import os
import socket
import sys
from pathlib import Path

DEFAULT_URL = "ws://127.0.0.1:8765/ws"
LOG_FORMAT = "%(asctime)s %(levelname)s %(name)s: %(message)s"
KEY_VARIABLE = "DEXTER_API_KEY"
REPLY_BYTES = 65536


def default_socket() -> Path:
    return Path(os.environ.get("XDG_RUNTIME_DIR", "/tmp")) / "dexter-linux.sock"


def rect(text: str) -> list[int]:
    values = [int(part) for part in text.split(",")]
    if len(values) != 4:  # noqa: PLR2004
        raise argparse.ArgumentTypeError("a rect is x,y,w,h")
    return values


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="dexter-linux", description=__doc__)
    parser.add_argument("--socket", type=Path, default=default_socket())
    commands = parser.add_subparsers(dest="cmd", required=True)

    daemon = commands.add_parser("daemon", help="open the session and serve commands until quit")
    daemon.add_argument("--url", default=os.environ.get("DEXTER_SERVER_URL", DEFAULT_URL))
    daemon.add_argument("--actions-log", type=Path, default=Path("dexter-actions.jsonl"))
    daemon.add_argument("--ready-s", type=float, default=600.0)

    for name in ("state", "windows", "stop", "quit"):
        commands.add_parser(name)

    view = commands.add_parser("view", help="set what the model sees; answers the capture the server fits")
    view.add_argument("rect", type=rect)

    pointer = commands.add_parser("pointer", help="let Dexter-1 play one instruction")
    pointer.add_argument("instruction")
    pointer.add_argument("--view", type=rect)
    pointer.add_argument("--timeout-s", type=float, default=15.0)
    pointer.add_argument("--end", choices=("release", "status"), default="release")

    typed = commands.add_parser("type", help="type text into the app in front")
    typed.add_argument("text")

    key = commands.add_parser("key", help="press keys together, such as: ctrl a")
    key.add_argument("keys", nargs="+")

    click = commands.add_parser("click", help="a raw click at a screen point")
    click.add_argument("x", type=int)
    click.add_argument("y", type=int)
    click.add_argument("--button", choices=("left", "right"), default="left")
    click.add_argument("--count", type=int, default=1)

    move = commands.add_parser("move", help="move the pointer to a screen point")
    move.add_argument("x", type=int)
    move.add_argument("y", type=int)

    wheel = commands.add_parser("wheel", help="turn the wheel at a screen point; negative scrolls down")
    wheel.add_argument("x", type=int)
    wheel.add_argument("y", type=int)
    wheel.add_argument("notches", type=int)

    frame = commands.add_parser("frame", help="save what the model sees as a JPEG")
    frame.add_argument("path")
    frame.add_argument("--view", type=rect)
    frame.add_argument("--max-side", type=int)

    activate = commands.add_parser("activate", help="bring a window to the front")
    activate.add_argument("id", type=int)

    place = commands.add_parser("place", help="move and size a window")
    place.add_argument("id", type=int)
    place.add_argument("rect", type=rect)

    maximize = commands.add_parser("maximize")
    maximize.add_argument("id", type=int)
    maximize.add_argument("--off", dest="on", action="store_false")
    return parser


def send(socket_path: Path, request: dict) -> dict:
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as client:
        client.connect(str(socket_path))
        client.sendall(json.dumps(request).encode() + b"\n")
        reply = b""
        while not reply.endswith(b"\n"):
            chunk = client.recv(REPLY_BYTES)
            if not chunk:
                break
            reply += chunk
    return json.loads(reply)


def main() -> None:
    args = build_parser().parse_args()
    request = {name: value for name, value in vars(args).items() if name != "socket" and value is not None}
    if args.cmd == "daemon":
        from dexter_linux.daemon import serve  # noqa: PLC0415

        logging.basicConfig(level=logging.INFO, stream=sys.stderr, format=LOG_FORMAT)
        logging.getLogger("websockets").setLevel(logging.WARNING)
        serve(args.url, os.environ.get(KEY_VARIABLE) or None, args.socket, args.actions_log, args.ready_s)
        return
    try:
        answer = send(args.socket, request)
    except (FileNotFoundError, ConnectionRefusedError):
        sys.exit(f"no daemon listens on {args.socket}; start one with: dexter-linux daemon")
    sys.stdout.write(json.dumps(answer, ensure_ascii=False) + "\n")
    sys.exit(0 if answer.get("ok") else 1)


if __name__ == "__main__":
    main()
