# Local API

Lets another program on the same computer use Parakeet Dictate: it says when to listen and gets
the words back. Nothing is pasted, and the clipboard and "last dictation" are left alone.

## Find it

While the app runs, this file holds the port and token of the current run:

| Windows | macOS |
|---|---|
| `%LOCALAPPDATA%\ParakeetDictate\api.json` | `~/Library/Application Support/ParakeetDictate/api.json` |

```json
{"protocol": 1, "port": 52113, "token": "…", "pid": 4242}
```

The file can be left over from a run that was killed. What tells you the app is there is a
connection that answers `hello`. Read the file again before each new connection.

## Talk to it

Connect to `127.0.0.1:port` over TCP. Each message, in both directions, is one line of JSON in
UTF-8. Send `hello` first, within 5 seconds.

| Send | |
|---|---|
| `{"op": "hello", "token": "…", "client": "My App"}` | `client` is a name for the log |
| `{"op": "start", "id": 1, "overlay": false}` | Listen. `id` is yours and comes back on every event about this recording. `overlay: false` hides the app's own waveform pill, if you draw your own (default `true`) |
| `{"op": "stop"}` | The key was let go: transcribe |
| `{"op": "cancel"}` | Throw the recording away |

| Receive | |
|---|---|
| `{"event": "hello", "protocol": 1, "ready": true}` | `ready: false` while the model loads |
| `{"event": "ready"}` | The model has loaded |
| `{"event": "recording", "id": 1}` | The recording was accepted; the microphone is opening |
| `{"event": "level", "id": 1, "rms": 0.021}` | Loudness, about 30 times a second |
| `{"event": "transcribing", "id": 1}` | |
| `{"event": "text", "id": 1, "text": "Hello there."}` | Empty if no speech was recognised |
| `{"event": "cancelled", "id": 1}` | You cancelled, or it was shorter than 0.25 s |
| `{"event": "error", "id": 1, "message": "busy"}` | See below |

Errors: `loading` (no model yet), `busy` (something else is recording), `microphone unavailable`,
`microphone stuck`, `transcription failed`.

- **If your connection closes, your recording is thrown away** and the microphone closes.
- Send `start` on key down, before you know whether it's a tap or a hold. Short ones come back as
  `cancelled`, and waiting would clip the first word.
- If your window loses focus you may never see the key go up. Cancel then.
- The tray icon turns red whenever the microphone is open, whoever asked for it.
- Ignore events you don't know; new ones may be added without changing `protocol`.

To turn the API off, set `"api": false` in `settings.json` and restart the app.

## Example

```python
import json, os, socket, time
from pathlib import Path

at = json.loads((Path(os.environ["LOCALAPPDATA"]) / "ParakeetDictate/api.json").read_text())
s = socket.create_connection(("127.0.0.1", at["port"]))
send = lambda **m: s.sendall(json.dumps(m).encode() + b"\n")

send(op="hello", token=at["token"], client="Example")
send(op="start", id=1)
time.sleep(4)          # say something
send(op="stop")
for line in s.makefile(encoding="utf-8"):
    m = json.loads(line)
    if m["event"] == "text":
        print(m["text"])
        break
```

## Why it's safe to leave on

It listens on this computer only, and needs a token from a file in your own user folder. A web
page can reach a local port, but can't read the file. A program running as you can, and could
open the microphone by itself anyway.
