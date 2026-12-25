"""Local API: another program holds its own key and gets the words, instead of a paste.

JSON lines over TCP on 127.0.0.1. The port is a free one, and changes: it is in
config.API_PATH together with a token only this user's programs can read. A web page can
reach a local port but can't read that file, so it can't open the microphone.
docs/API.md is the protocol.
"""

import hmac
import json
import logging
import os
import queue
import secrets
import socket
import threading

from . import config

log = logging.getLogger("dictate")

PROTOCOL = 1
HELLO_SEC = 5.0       # a connection that hasn't shown the token by then is closed
MAX_LINE = 64 * 1024


class Client:
    """One connected program. send() never blocks: the audio and UI threads call it."""

    def __init__(self, conn: socket.socket, api: "Api"):
        self.conn, self.api = conn, api
        self.name = "?"
        self._out: queue.SimpleQueue = queue.SimpleQueue()

    def send(self, event: str, **more):
        self._out.put({"event": event, **more})

    def write(self):  # writer thread
        try:
            while (message := self._out.get()) is not None:
                self.conn.sendall(json.dumps(message, ensure_ascii=False).encode() + b"\n")
        except OSError:
            pass
        finally:
            try:
                self.conn.shutdown(socket.SHUT_RDWR)  # wakes read(), if that is still waiting
            except OSError:
                pass

    def read(self):  # reader thread
        writer = threading.Thread(target=self.write, name="api-write", daemon=True)
        writer.start()
        try:
            with self.conn.makefile("rb") as lines:
                self.conn.settimeout(HELLO_SEC)
                if not self._hello(lines.readline(MAX_LINE)):
                    return
                self.conn.settimeout(None)
                self.api.joined(self)
                while line := lines.readline(MAX_LINE):
                    self._heard(line)
        except (OSError, ValueError) as e:
            log.info("API: connection to %s ended: %s", self.name, e)
        finally:
            self.api.left(self)
            self._out.put(None)
            writer.join(2.0)
            self.conn.close()

    def _hello(self, line: bytes) -> bool:
        try:
            m = json.loads(line)
            ok = m["op"] == "hello" and hmac.compare_digest(str(m["token"]).encode(), self.api.token.encode())
        except (ValueError, KeyError, TypeError):
            ok = False
        if ok:
            self.name = str(m.get("client") or "?")[:60]
        else:
            self.send("error", message="say hello with the token first")
        return ok

    def _heard(self, line: bytes):
        m = json.loads(line)
        op, tag, ctl = m.get("op"), m.get("id"), self.api.ctl
        if op == "start":
            ctl.call_main(ctl.remote_start, self, tag, bool(m.get("overlay", True)))
        elif op == "stop":
            ctl.call_main(ctl.remote_stop, self)
        elif op == "cancel":
            ctl.call_main(ctl.remote_cancel, self)
        else:
            self.send("error", id=tag, message=f"no such op: {op}")


class Api:
    def __init__(self, ctl):
        self.ctl = ctl
        self.token = secrets.token_urlsafe(24)
        self.clients: set[Client] = set()
        self._lock = threading.Lock()
        self._server: socket.socket | None = None

    def start(self):
        self._server = socket.create_server(("127.0.0.1", 0))
        port = self._server.getsockname()[1]
        found = {"protocol": PROTOCOL, "port": port, "token": self.token, "pid": os.getpid()}
        config.API_PATH.parent.mkdir(parents=True, exist_ok=True)
        tmp = config.API_PATH.with_suffix(".tmp")
        tmp.unlink(missing_ok=True)
        with open(os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w", encoding="utf-8") as f:
            json.dump(found, f)
        os.replace(tmp, config.API_PATH)
        threading.Thread(target=self._accept, name="api", daemon=True).start()
        log.info("API on 127.0.0.1:%d", port)

    def _accept(self):
        while True:
            try:
                conn, _ = self._server.accept()
            except OSError:
                return
            conn.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
            threading.Thread(target=Client(conn, self).read, name="api-read", daemon=True).start()

    def joined(self, client: Client):
        with self._lock:
            self.clients.add(client)
        log.info("API: %s connected", client.name)
        client.send("hello", protocol=PROTOCOL, ready=self.ctl.ready)

    def left(self, client: Client):
        with self._lock:
            known = client in self.clients
            self.clients.discard(client)
        if known:
            # Nobody is left to say stop: the microphone must not stay open.
            self.ctl.call_main(self.ctl.remote_cancel, client)

    def ready(self):
        """The model is loaded: tell everyone who connected before it was."""
        with self._lock:
            for client in self.clients:
                client.send("ready")
