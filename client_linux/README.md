# Dexter-1 on Linux (X11)

The client and MCP in this repository are for macOS. This folder and
`interfaces/src/vla_client/linux/` are a Linux port of the client side: the same session
layer (`vla_client.session.ThinSession`) plays through an X11 desktop and screen stream.

- `vla_client.linux.LinuxDesktop`: the mouse and keys, sent through XTEST.
- `vla_client.linux.X11Stream`: the screen at 30 fps with the cursor drawn in, through `mss`.
- `dexter_linux`: a daemon that holds one session, and a command line that sends it one command.

X11 only. Wayland does not let a client read the screen or send input this way.

## Run

The server, on a 4090-class GPU (about 2.3 GB of VRAM, about 110 ms a model call):

```
cd server && uv sync
uv run --no-sync dexter-server serve --host 127.0.0.1 --port 8765 --device cuda:0
```

The daemon, then commands:

```
cd client_linux && uv sync
.venv/bin/dexter-linux daemon                      # waits for "session ready"
.venv/bin/dexter-linux windows                     # window ids and rects
.venv/bin/dexter-linux activate <window id>        # bring it to the front and guard the keys
.venv/bin/dexter-linux view 0,27,1280,983          # what the model sees: x,y,w,h in screen points
.venv/bin/dexter-linux pointer 'Click the "Post" button'
.venv/bin/dexter-linux type 'some text'
.venv/bin/dexter-linux key ctrl a
.venv/bin/dexter-linux frame /tmp/frame.jpg        # what the model sees, to check the result
.venv/bin/dexter-linux quit
```

`pointer` takes `--view x,y,w,h` to zoom the model onto a small target, `--end status` to play
until the model reports complete (use it for scrolling) and `--timeout-s`.

## What to know

- The model reads at most about 518 000 pixels. A larger view reaches it scaled down; a view of
  about 785x593 reaches it one to one. Zoom onto rows of small icons.
- A pointer action ends at the first button release. That is not proof the target was hit:
  check a frame after every action that matters.
- Moving the real mouse more than 25 px while the model plays stops the action.
- `type` and `key` refuse to send unless the window given to `activate` is in front.
- Text is typed with the keys of the first keyboard layout, and pasted from the clipboard when
  it holds a character that layout cannot make. The keyboard map is never changed: on GNOME a
  few hundred `XChangeKeyboardMapping` calls (what `xdotool type` does) freeze the shell for
  minutes.
