"""The local API and the hotkey sharing one microphone, with a stand-in for the microphone and
the model. Run: uv run python -m unittest discover tests"""

import json
import queue
import socket
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from parakeet_dictate import config, controller  # noqa: E402


class Rec:
    def __init__(self):
        self.discarded = False
        self.path = "rec.wav"

    def blocks(self):
        return []

    def audio(self):
        return np.full(config.SAMPLE_RATE, 0.1, dtype=np.float32)

    def discard(self):
        self.discarded = True


class Mic:
    def __init__(self, on_level):
        self.on_level, self.rec, self.recs, self.device = on_level, None, [], None

    def start(self, on_error):
        if self.rec:
            return None
        self.on_error = on_error
        self.rec = Rec()
        self.recs.append(self.rec)
        return self.rec

    def stop(self):
        rec, self.rec = self.rec, None
        return rec


class Asr:
    can_cancel = False
    text = "Open the terrain panel."

    def warm(self, idle_sec):
        pass

    def transcribe(self, audio):
        if self.text is None:
            raise RuntimeError("no model")
        return self.text


class Seen:
    """Notes every call made to it: the ui and the overlay."""

    def __init__(self):
        self.calls = []

    def __getattr__(self, name):
        return lambda *a, **k: self.calls.append((name, *a))


class ApiTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        config.API_PATH = Path(tmp.name) / "api.json"
        config.LOG_PATH = Path(tmp.name) / "log"
        self.jobs = queue.Queue()
        threading.Thread(target=self.ui_thread, daemon=True).start()
        self.addCleanup(self.jobs.put, None)
        self.ui, self.overlay, self.pasted = Seen(), Seen(), []
        real, controller.Recorder = controller.Recorder, Mic
        try:
            self.ctl = controller.Controller(self.ui, self.overlay, self.pasted.append, self.call_main, "Fn")
        finally:
            controller.Recorder = real
        self.ctl.asr = Asr()
        self.ctl.ready = True
        self.ctl.api.start()
        self.addCleanup(self.ctl.api._server.close)

    def ui_thread(self):
        while job := self.jobs.get():
            job()

    def call_main(self, fn, *args):
        self.jobs.put(lambda: fn(*args))

    def ui_do(self, fn, *args):
        done = threading.Event()
        self.call_main(lambda: (fn(*args), done.set()))
        self.assertTrue(done.wait(5))

    def connect(self, token=None):
        at = json.loads(config.API_PATH.read_text())
        s = socket.create_connection(("127.0.0.1", at["port"]), timeout=5)
        self.addCleanup(s.close)
        lines = s.makefile("rb")
        self.addCleanup(lines.close)
        send = lambda **m: s.sendall(json.dumps(m).encode() + b"\n")  # noqa: E731
        hear = lambda: json.loads(lines.readline() or "null")  # noqa: E731
        send(op="hello", token=token or at["token"], client="test")
        return send, hear, s, lines

    def hold(self, send, seconds=config.MIN_HOLD_SEC + 0.05):
        time.sleep(seconds)
        send(op="stop")

    def test_the_words_go_to_the_program_and_nowhere_else(self):
        send, hear, *_ = self.connect()
        self.assertEqual((hear()["ready"]), True)
        send(op="start", id=7, overlay=False)
        self.assertEqual(hear(), {"event": "recording", "id": 7})
        self.ctl._on_level(0.25)
        self.assertEqual(hear(), {"event": "level", "id": 7, "rms": 0.25})
        self.hold(send)
        self.assertEqual(hear(), {"event": "transcribing", "id": 7})
        self.assertEqual(hear(), {"event": "text", "id": 7, "text": Asr.text})
        self.ui_do(lambda: None)
        self.assertEqual((self.pasted, self.ctl.last_text, self.overlay.calls), ([], "", []))
        self.assertTrue(self.ctl.recorder.recs[0].discarded)

    def test_the_overlay_shows_unless_told_not_to(self):
        send, hear, *_ = self.connect()
        hear()
        send(op="start")
        hear()
        self.ctl._on_level(0.1)
        send(op="cancel")
        while hear()["event"] != "cancelled":
            pass
        self.assertEqual([c[0] for c in self.overlay.calls], ["show_recording", "set_level", "hide"])

    def test_a_wrong_token_gets_nothing(self):
        for first in ("wrong", "é"):
            send, hear, *_ = self.connect(first)
            self.assertEqual(hear()["event"], "error")
            self.assertIsNone(hear())
        self.assertEqual(self.ctl.recorder.recs, [])

    def test_a_web_page_gets_nothing(self):
        port = json.loads(config.API_PATH.read_text())["port"]
        with socket.create_connection(("127.0.0.1", port), timeout=5) as s:
            s.sendall(b'POST / HTTP/1.1\r\nHost: 127.0.0.1\r\n\r\n{"op": "start"}\n')
            with s.makefile("rb") as f:
                self.assertEqual(json.loads(f.readline())["event"], "error")
        self.assertEqual(self.ctl.recorder.recs, [])

    def test_a_tap_is_not_transcribed(self):
        send, hear, *_ = self.connect()
        hear()
        send(op="start", id=1)
        hear()
        send(op="stop")
        self.assertEqual(hear(), {"event": "cancelled", "id": 1})
        self.assertIsNone(self.ctl.recorder.rec)
        self.assertTrue(self.ctl.recorder.recs[0].discarded)

    def test_a_lost_program_closes_the_microphone(self):
        send, hear, s, lines = self.connect()
        hear()
        send(op="start")
        hear()
        self.assertIsNotNone(self.ctl.recorder.rec)
        lines.close()
        s.close()
        end = time.time() + 5
        while self.ctl.recorder.rec and time.time() < end:
            time.sleep(0.01)
        self.assertIsNone(self.ctl.recorder.rec)

    def test_a_failure_is_told(self):
        send, hear, *_ = self.connect()
        hear()
        self.ctl.asr.text = None
        send(op="start", id=1)
        hear()
        self.hold(send)
        hear()
        self.assertEqual(hear(), {"event": "error", "id": 1, "message": "transcription failed"})
        send(op="start", id=2)
        hear()
        self.ctl.recorder.on_error(self.ctl.recorder.rec, OSError("gone"))
        self.assertEqual(hear(), {"event": "error", "id": 2, "message": "microphone unavailable"})
        self.assertIsNone(self.ctl.recorder.rec)

    def test_it_is_refused_until_the_model_is_loaded(self):
        self.ctl.ready = False
        send, hear, *_ = self.connect()
        self.assertFalse(hear()["ready"])
        send(op="start", id=1)
        self.assertEqual(hear()["message"], "loading")
        self.ctl.ready = True
        self.ctl.api.ready()
        self.assertEqual(hear(), {"event": "ready"})

    def test_the_hotkey_still_pastes(self):
        self.ui_do(self.ctl.press)
        time.sleep(config.MIN_HOLD_SEC + 0.05)
        self.ui_do(self.ctl.release)
        end = time.time() + 5
        while not self.pasted and time.time() < end:
            time.sleep(0.01)
        self.assertEqual((self.pasted, self.ctl.last_text), ([Asr.text + " "], Asr.text))

    def test_one_recording_at_a_time(self):
        send, hear, *_ = self.connect()
        hear()
        self.ui_do(self.ctl.press)
        send(op="start", id=1)
        self.assertEqual(hear()["message"], "busy")
        # Another key makes the held hotkey a shortcut: its recording ends and the API's can start.
        self.ui_do(self.ctl.other_key)
        send(op="start", id=2)
        self.assertEqual(hear(), {"event": "recording", "id": 2})
        # What the keyboard does meanwhile is no business of the program's recording.
        self.ui_do(self.ctl.release)
        self.ui_do(self.ctl.press)
        self.ui_do(self.ctl.other_key)
        self.ui_do(self.ctl.modifier_down)
        self.ui_do(self.ctl.release)
        self.assertIsNotNone(self.ctl.recorder.rec)
        self.hold(send)
        hear()
        self.assertEqual(hear()["text"], Asr.text)
        self.assertEqual(self.pasted, [])


if __name__ == "__main__":
    unittest.main()
