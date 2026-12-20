"""Optional JSON-RPC adapter for a local Linux agent, read-only by default.

The worker binds a dedicated Unix socket only. No HTTP forwarding, command
execution or token exchange. The same Coach API handles all calculations and writes.
"""

import logging
import os
import re
import socket
import socketserver
import stat
import struct
import threading
import time
from pathlib import Path

from .engine import strict_json
from .store import compact

LOG = logging.getLogger(__name__)
SOCKET = Path("/run/chronicle-coach/coach.sock")
# A client may add JSON whitespace and \u escapes. The engine independently
# enforces its own, smaller limit on the canonical parameter object.
MAX_FRAME = 16384
CLIENT_TIMEOUT = 2.0


def _error(rid, code, message):
    return {"jsonrpc": "2.0", "id": rid, "error": {"code": code, "message": message}}


def _dispatch(settings, frame, *, writes=False):
    from .api import invoke

    try:
        msg = strict_json(frame, limit=MAX_FRAME)
    except (ValueError, RecursionError, OverflowError):
        return _error(None, -32700, "Invalid JSON")
    rid = msg.get("id")
    if (
        not isinstance(rid, str)
        or not re.fullmatch(r"[a-zA-Z0-9._:-]{1,80}", rid)
        or set(msg) != {"id", "jsonrpc", "method", "params"}
        or msg["jsonrpc"] != "2.0"
    ):
        return _error(None, -32600, "Expected one request with string id")
    methods = {"chronicle.query": "query"}
    if writes:
        methods.update({f"chronicle.{k}": k for k in ("preview", "status", "apply", "garmin")})
    if not isinstance(msg["method"], str) or msg["method"] not in methods:
        return _error(rid, -32601, "Unknown or disabled Coach action")
    if not isinstance(msg["params"], dict):
        return _error(rid, -32602, "Expected named query parameters")
    action = methods[msg["method"]]
    result, status = invoke(settings, action, msg["params"], "sentinelx")
    if status >= 400:
        reason = result.get("data", result).get("error", "Request rejected")
        if action == "query" and status == 400:
            reason += ". Use op=capabilities with topic=op name."
        return _error(rid, -32602 if status == 400 else -32000, reason)
    if action == "query" and msg["params"].get("op") == "capabilities" and "topic" not in msg["params"]:
        result["data"]["actions"] = [
            v
            for v in methods.values()
            if v != "garmin" or (settings.enable_garmin and settings.enable_coach_garmin_sync)
        ]
    return {"jsonrpc": "2.0", "id": rid, "result": result}


def _receive(client):
    # A per-recv timeout alone would let a slow writer occupy a slot indefinitely.
    until = time.monotonic() + CLIENT_TIMEOUT
    data = bytearray()
    while len(data) < MAX_FRAME:
        left = until - time.monotonic()
        if left <= 0:
            break
        client.settimeout(left)
        part = client.recv(min(4096, MAX_FRAME - len(data)))
        if not part:
            break
        data.extend(part)
        if b"\n" in part:
            if data.count(b"\n") == 1 and data.endswith(b"\n"):
                return bytes(data)
            break
    raise ValueError("Invalid frame")


class _Handler(socketserver.BaseRequestHandler):
    def handle(self):
        try:
            try:
                frame = _receive(self.request)
            except (ValueError, TimeoutError):
                answer = _error(None, -32600, "Send one bounded newline-delimited request")
            else:
                answer = _dispatch(self.server.settings, frame, writes=self.server.writes)
            self.request.settimeout(CLIENT_TIMEOUT)
            self.request.sendall(compact(answer).encode() + b"\n")
        except OSError:
            pass  # The client disconnected or timed out.


class LocalServer(socketserver.ThreadingMixIn, socketserver.TCPServer):
    # TCPServer provides portable bind/serve_forever lifecycle. Its TCP bind
    # logic is replaced below and the address family is exclusively AF_UNIX.
    address_family = getattr(socket, "AF_UNIX", None)
    daemon_threads = True
    request_queue_size = 4

    def __init__(self, settings, uid, path=SOCKET, *, writes=False):
        if not self.address_family or not hasattr(socket, "SO_PEERCRED"):
            raise RuntimeError("Linux peer credentials required")
        if type(uid) is not int or not 0 < uid < 2**32 - 1:
            raise ValueError("Use a dedicated non-root agent uid")
        self.settings = settings
        self.writes = writes is True
        self.uid = uid
        self.path = Path(path)
        self.slots = threading.BoundedSemaphore(2)
        self.directory = None
        self.bound = None
        super().__init__(str(self.path), _Handler)

    def server_bind(self):
        import fcntl

        self.directory = os.open(self.path.parent, os.O_DIRECTORY | os.O_NOFOLLOW | os.O_RDONLY)
        parent = os.fstat(self.directory)
        if parent.st_uid not in (0, os.geteuid()) or parent.st_mode & 0o022:
            raise PermissionError("Untrusted Coach socket directory")
        # Only the worker can modify this directory. Hold the lock across
        # crash recovery, bind and shutdown, including a second worker start.
        fcntl.flock(self.directory, fcntl.LOCK_EX | fcntl.LOCK_NB)
        try:
            old = self.path.lstat()
        except FileNotFoundError:
            pass
        else:
            if not stat.S_ISSOCK(old.st_mode) or old.st_uid != os.geteuid():
                raise FileExistsError("Refusing to replace unrelated path")
            with socket.socket(socket.AF_UNIX) as probe:
                probe.settimeout(0.5)
                try:
                    probe.connect(str(self.path))
                except ConnectionRefusedError:
                    self.path.unlink()
                else:
                    raise OSError("Socket already in use")
        self.socket.bind(str(self.path))
        self.bound = self.path.lstat().st_ino
        self.path.chmod(0o660)

    def server_close(self):
        super().server_close()
        try:
            if self.bound is not None and self.path.lstat().st_ino == self.bound:
                self.path.unlink()
        except FileNotFoundError:
            pass
        finally:
            self.bound = None
            if self.directory is not None:
                os.close(self.directory)
                self.directory = None

    def verify_request(self, request, client_address):
        creds = struct.Struct("iII")  # pid_t, uid_t, gid_t
        try:
            _, uid, _ = creds.unpack(
                request.getsockopt(socket.SOL_SOCKET, socket.SO_PEERCRED, creds.size)
            )
        except OSError:
            return False
        return uid == self.uid

    def process_request(self, request, client_address):
        if not self.slots.acquire(blocking=False):
            try:
                request.settimeout(0.1)
                request.sendall(compact(_error(None, -32001, "Busy, retry later")).encode() + b"\n")
            except OSError:
                pass
            finally:
                self.shutdown_request(request)
            return
        try:
            super().process_request(request, client_address)
        except Exception:
            self.slots.release()
            raise

    def process_request_thread(self, request, client_address):
        try:
            super().process_request_thread(request, client_address)
        finally:
            self.slots.release()

    def handle_error(self, request, client_address):
        LOG.warning("Coach local request failed")


def start_local_api(settings):
    raw = os.getenv("COACH_SENTINEL_UID", "").strip()
    if not settings.enable_coach or not raw:
        return None
    if not re.fullmatch(r"[1-9][0-9]{0,9}", raw):
        raise ValueError("Set COACH_SENTINEL_UID to a non-root uid")
    writes = os.getenv("COACH_SENTINEL_WRITES", "").strip().lower() == "true"
    server = LocalServer(settings, int(raw), writes=writes)

    def serve():
        with server:
            server.serve_forever()

    thread = threading.Thread(target=serve, name="coach-local", daemon=True)
    thread.start()
    LOG.info("Coach local socket ready (planning actions=%s)", writes)
    return server
