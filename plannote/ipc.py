"""Loopback transport shared by the launcher, button and Tk manager."""
import hashlib
import json
import os
import queue
import socket
import threading
import time

from plannote import paths


def instance_id():
    directory = os.path.normcase(str(paths.DATA.resolve()))
    return "PlanNote/2/" + hashlib.sha256(directory.encode()).hexdigest()[:24]


def mutex_name():
    return "Local\\CrossPlanNoteWindow-" + instance_id().split("/")[-1]


def _write(conn, payload):
    conn.sendall((json.dumps(payload, ensure_ascii=False) + "\n").encode())


def _read(stream):
    line = stream.readline(65537)
    if len(line) > 65536 or not line.endswith(b"\n"):
        raise ValueError("请求过长或不完整")
    payload = json.loads(line)
    if not isinstance(payload, dict):
        raise ValueError("请求必须是对象")
    return payload


def request(payload, *, port=None, timeout=0.8):
    identity = instance_id()
    try:
        with socket.create_connection(("127.0.0.1", paths.PORT if port is None else port), timeout) as conn:
            with conn.makefile("rb") as stream:
                _write(conn, {"action": "hello"})
                if _read(stream).get("instance") != identity:
                    return {}
                _write(conn, dict(payload, instance=identity))
                return _read(stream)
    except (OSError, ValueError):
        return {}


class Listener:
    def __init__(self, port, validate, *, processed=True, reply_timeout=1.0):
        self.queue = queue.Queue()
        self.closed = threading.Event()
        self.validate = validate
        self.processed = processed
        self.reply_timeout = reply_timeout
        self.socket = socket.socket()
        try:
            self.socket.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
            self.socket.bind(("127.0.0.1", port))
            self.socket.listen(8)
        except BaseException:
            self.socket.close()
            raise
        self.thread = threading.Thread(target=self._serve, daemon=True)
        self.thread.start()

    def _serve(self):
        while not self.closed.is_set():
            try:
                conn, _ = self.socket.accept()
            except OSError:
                return
            with conn:
                try:
                    conn.settimeout(1)
                    with conn.makefile("rb") as stream:
                        payload = _read(stream)
                        if payload.get("action") == "hello":
                            _write(conn, {"instance": instance_id()})
                            payload = _read(stream)
                            if payload.get("instance") != instance_id():
                                raise ValueError("实例不匹配")
                        elif paths.PREVIEW:
                            raise ValueError("需要预览实例握手")
                        error = self.validate(payload)
                        if error:
                            raise ValueError(error)
                        reply = queue.Queue(maxsize=1)
                        self.queue.put((payload, reply, time.monotonic() + self.reply_timeout))
                        result = (
                            reply.get(timeout=self.reply_timeout)
                            if self.processed
                            else {"ok": True, "state": "queued"}
                        )
                        _write(conn, result)
                except (ValueError, OSError, queue.Empty):
                    try:
                        _write(conn, {"ok": False})
                    except OSError:
                        pass

    def drain(self, handler):
        while not self.closed.is_set():
            try:
                payload, reply, deadline = self.queue.get_nowait()
            except queue.Empty:
                break
            if self.processed and time.monotonic() > deadline:
                reply.put({"ok": False})
                continue
            try:
                result = handler(payload) or {}
                reply.put(dict(ok=True, state="queued" if result.get("deferred") else "processed", **result))
            except Exception:
                reply.put({"ok": False})

    def close(self):
        self.closed.set()
        self.socket.close()
        self.thread.join(timeout=1.2)
