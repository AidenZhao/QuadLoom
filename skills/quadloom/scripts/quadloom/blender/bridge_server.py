"""JSON-over-TCP bridge that lets the agent drive Blender.

Normally started by `BlenderClient.launch()`. By hand, headless:
    blender -b --factory-startup --python quadloom/blender/bridge_server.py -- --port 8765
or without `-b` to watch the agent work in the Blender UI. Arguments after "--":
    --host        interface to bind (default 127.0.0.1)
    --port        TCP port (default 8765)
    --token       per-launch nonce echoed by ping, so a client can tell its own bridge from another run's
    --parent-pid  exit once this process (the launching client) is gone; 0 (default) = never
    --idle-timeout  exit after this many seconds without a request; 0 (default) = never (for bridges
                    that outlive their client, e.g. the step-by-step session CLI)

Protocol: one request per TCP connection; the client sends one newline-terminated JSON object and
gets one back.
    {"type": "ping"}                          -> {"blender": version string, "pid": int, "token": str}
    {"type": "call", "fn": "...", "kwargs": {...}}
                                              -> retopo_ops.<fn>(**kwargs); any name in retopo_ops.__all__
    {"type": "exec", "code": "..."}           -> runs the code in a persistent namespace (variables survive
                                                 between requests) with bpy, bmesh, mathutils, Vector and
                                                 R (= retopo_ops); returns whatever it assigned to `result`,
                                                 as a JSON-safe copy capped at MAX_EXEC_RESULT chars
    {"type": "reload"}                        -> re-import retopo_ops (development; checkpoints are kept)
    {"type": "shutdown"}                      -> replies "bye" and stops serving (Blender then exits)
Response: {"ok": bool, "result": ..., "stdout": str, "error": str | null}, where stdout is the last
MAX_STDOUT chars printed during the request and error the traceback (last MAX_TRACEBACK chars).
Invalid JSON or a request that is not a JSON object gets ok=false.

Security: any local process that can reach the port can run arbitrary Python inside Blender (`exec`)
or shut it down. The token identifies a bridge; it does not authenticate. Keep --host on loopback.

This runs inside Blender's Python: retopo_ops is imported as a top-level module from this directory,
never through the quadloom package (that would load the whole agent stack into Blender).
"""

from __future__ import annotations

import argparse
import contextlib
import importlib
import io
import json
import os
import queue
import socket
import sys
import threading
import time
import traceback

import bmesh
import bpy
import mathutils

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import retopo_ops  # noqa: E402

MAX_EXEC_RESULT = 20000  # chars; exec results land in the LLM's context
MAX_STDOUT = 8000  # chars of captured stdout returned per request (the tail)
MAX_TRACEBACK = 4000  # chars of a failing request's traceback (the tail, where the error is)
EXEC_PREVIEW = 4000  # chars of an oversized exec result shown as a preview
TOKEN = ""  # per-launch nonce so the client can tell its own bridge from another run's
PARENT_PID = 0  # client pid: when it dies, the bridge exits instead of holding the port forever
IDLE_TIMEOUT = 0.0  # seconds without a request before the bridge exits; 0 = never
_last_request = time.monotonic()  # when the last request arrived or finished (see _should_exit)
_SEQ_TYPES = (mathutils.Vector, mathutils.Matrix, mathutils.Quaternion, mathutils.Euler, mathutils.Color,
              bpy.types.bpy_prop_array)
_BM_SEQS = tuple(getattr(bmesh.types, n) for n in (
    "BMVertSeq", "BMEdgeSeq", "BMFaceSeq", "BMLoopSeq", "BMElemSeq", "BMIter", "BMEditSelSeq", "BMEditSelIter")
    if hasattr(bmesh.types, n))

# Persistent namespace for "exec" requests, so the LLM can keep variables
# between steps.
_NS: dict = {"bpy": bpy, "bmesh": bmesh, "mathutils": mathutils,
             "Vector": mathutils.Vector, "R": retopo_ops}


def _plain(x, depth: int = 0, seen: frozenset = frozenset()):
    """JSON-safe copy of a result: Vector/Matrix/tuple/numpy -> lists,
    non-string dict keys -> str, cycles / bpy collections -> short reprs.
    Never raises."""
    try:
        if x is None or isinstance(x, (bool, int, str)):
            return x
        if isinstance(x, float):
            return x if x == x and abs(x) != float("inf") else repr(x)  # NaN/inf aren't JSON
        if depth > 40 or id(x) in seen:
            return f"<{type(x).__name__}: recursion>"
        seen = seen | {id(x)}
        if isinstance(x, bpy.types.bpy_prop_collection):
            return f"<{type(x).__name__} of {len(x)} items; return a summary instead>"
        if isinstance(x, _BM_SEQS):  # never iterate: it may belong to an already-freed bmesh (segfault)
            return f"<{type(x).__name__}: copy values (e.g. [v.co[:] for v in seq]) before bm.free() and return those>"
        if isinstance(x, bmesh.types.BMesh):
            return "<BMesh>"
        if isinstance(x, bpy.types.bpy_struct):
            return repr(x)
        if isinstance(x, dict):
            return {(k if isinstance(k, (str, int, float, bool)) or k is None else str(k)):
                    _plain(v, depth + 1, seen) for k, v in x.items()}
        if hasattr(x, "tolist"):
            return _plain(x.tolist(), depth + 1, seen)
        if isinstance(x, (list, tuple, set, frozenset)):
            return [_plain(v, depth + 1, seen) for v in x]
        if isinstance(x, _SEQ_TYPES):  # mathutils types use the sequence protocol, no __iter__
            return [_plain(v, depth + 1, seen) for v in list(x)]
        if hasattr(x, "__next__") or hasattr(x, "send"):  # generators/map/zip: never drain (may touch freed bmesh)
            return f"<{type(x).__name__}: lazy iterator; assign a list instead, built before bm.free()>"
        try:
            return float(x)
        except (TypeError, ValueError):
            return repr(x)
    except Exception as e:  # noqa: BLE001 — serialization must not fail after exec ran
        return f"<unserializable {type(x).__name__}: {e}>"


def _exec_result(result):
    """Plain + size-capped result for exec requests."""
    r = _plain(result)
    s = json.dumps(r)
    if len(s) <= MAX_EXEC_RESULT:
        return r
    return {"truncated": True, "chars": len(s),
            "items": len(result) if hasattr(result, "__len__") else None,
            "preview": s[:EXEC_PREVIEW], "note": "result too large; return a summary (len, bounds, a slice)"}


def handle(req) -> dict:
    """Execute one request (ping / reload / call / exec) and return its response dict.

    Never raises except KeyboardInterrupt: any failure, even SystemExit from
    exec'd code, becomes ok=false with the traceback. stdout printed during the
    request is captured and returned."""
    out = io.StringIO()
    try:
        if not isinstance(req, dict):
            raise ValueError(f"request must be a JSON object, got {type(req).__name__}")
        with contextlib.redirect_stdout(out):
            kind = req.get("type")
            if kind == "ping":
                result = {"blender": bpy.app.version_string, "pid": os.getpid(), "token": TOKEN}
            elif kind == "reload":
                # Re-executing the module rebinds _CHECKPOINTS to {}; carry the snapshots over (they
                # live in bpy.data either way). Snappers are rebuilt, since the Snapper class may change.
                keep = retopo_ops._CHECKPOINTS
                try:
                    importlib.reload(retopo_ops)
                finally:
                    retopo_ops._CHECKPOINTS.update(keep)
                _NS["R"] = retopo_ops
                result = "reloaded"
            elif kind == "call":
                fn = req["fn"]
                if fn not in retopo_ops.__all__:
                    raise AttributeError(f"unknown op: {fn}")
                result = getattr(retopo_ops, fn)(**req.get("kwargs", {}))
            elif kind == "exec":
                _NS.pop("result", None)
                exec(compile(req["code"], "<agent>", "exec"), _NS)
                result = _NS.get("result")  # code may assign `result = ...`
            else:
                raise ValueError(f"bad request type: {kind}")
        # exec'd code has already run (and changed the scene): never report a
        # non-serializable result as a failure.
        result = _exec_result(result) if kind == "exec" else _plain(result)
        return {"ok": True, "result": result, "stdout": out.getvalue()[-MAX_STDOUT:], "error": None}
    except KeyboardInterrupt:
        raise
    except BaseException:  # incl. SystemExit from sys.exit() in run_python code
        return {"ok": False, "result": None, "stdout": out.getvalue()[-MAX_STDOUT:],
                "error": traceback.format_exc()[-MAX_TRACEBACK:]}


def _recv_line(conn: socket.socket) -> bytes:
    buf = bytearray()
    while not buf.endswith(b"\n"):
        chunk = conn.recv(65536)
        if not chunk:
            break
        buf += chunk
    return bytes(buf)


def _send(conn: socket.socket, resp: dict) -> None:
    conn.sendall(json.dumps(resp).encode() + b"\n")


def _read_request(conn: socket.socket):
    conn.settimeout(30)  # a stalled / half-sent client can't block the bridge
    try:
        raw = _recv_line(conn)
    finally:
        conn.settimeout(None)
    try:
        return json.loads(raw or b"{}")
    except ValueError as e:
        return {"type": "__bad__", "error": f"invalid JSON request: {e}"}


def _control(conn: socket.socket, req) -> str | None:
    """Answer the requests the serve loops handle themselves instead of handle():
    "shutdown" (replied "bye"; the caller stops serving) and "handled" (an
    unparsable request, error already sent). None: a job for handle()."""
    if isinstance(req, dict) and req.get("type") == "shutdown":
        _send(conn, {"ok": True, "result": "bye", "stdout": "", "error": None})
        return "shutdown"
    if isinstance(req, dict) and req.get("type") == "__bad__":
        _send(conn, {"ok": False, "result": None, "stdout": "", "error": req["error"]})
        return "handled"
    return None


def _touch() -> None:
    global _last_request
    _last_request = time.monotonic()


def _should_exit() -> str | None:
    """Why the bridge should stop on its own (client gone / idle too long), or None to keep serving."""
    if _parent_gone():
        return "client process is gone"
    if IDLE_TIMEOUT and time.monotonic() - _last_request > IDLE_TIMEOUT:
        return f"no request for {IDLE_TIMEOUT:.0f}s"
    return None


def _parent_gone() -> bool:
    """True once the launching client process (--parent-pid) has exited."""
    if not PARENT_PID or os.name == "nt":  # on Windows os.kill(pid, 0) sends CTRL_C_EVENT, it doesn't probe
        return False
    try:
        os.kill(PARENT_PID, 0)
        return False
    except ProcessLookupError:
        return True
    except PermissionError:
        return False


def serve_blocking(sock: socket.socket) -> None:
    """Background mode (-b): no event loop, so run on the main thread. One bad
    or vanished client must never take Blender (and the scene) down."""
    print(f"[bridge] serving (background) on {sock.getsockname()}", flush=True)
    sock.settimeout(2.0)  # wake up regularly to notice a dead client
    while True:
        try:
            conn, _ = sock.accept()
        except TimeoutError:
            why = _should_exit()
            if why:
                print(f"[bridge] {why}; exiting", flush=True)
                return
            continue
        _touch()
        conn.settimeout(None)
        with conn:
            try:
                req = _read_request(conn)
                c = _control(conn, req)
                if c == "shutdown":
                    return
                if c is None:
                    _send(conn, handle(req))
            except Exception:  # incl. OSError: the client went away mid-request
                traceback.print_exc()
            finally:
                _touch()  # a long request (render) must not count as idle time


def serve_ui(sock: socket.socket) -> None:
    """UI mode: accept on a thread, execute on Blender's main thread via a timer."""
    jobs: queue.Queue = queue.Queue()
    shutdown = object()  # sentinel job; no JSON request can be identical to it

    def accept_loop():
        while True:
            try:
                conn, _ = sock.accept()
            except OSError:  # listening socket closed by shutdown
                return
            _touch()
            try:
                req = _read_request(conn)
                c = _control(conn, req)
                if c == "shutdown":
                    jobs.put((shutdown, None))
                    return
                if c is None:
                    done: queue.Queue = queue.Queue(maxsize=1)
                    jobs.put((req, done))
                    _send(conn, done.get(timeout=3600))
            except Exception:
                traceback.print_exc()
            finally:
                _touch()
                conn.close()

    def pump():
        why = _should_exit()
        if why:
            print(f"[bridge] {why}; exiting", flush=True)
            sock.close()
            bpy.ops.wm.quit_blender()
            return None
        while not jobs.empty():
            req, done = jobs.get()
            if req is shutdown:
                sock.close()
                bpy.ops.wm.quit_blender()
                return None
            done.put(handle(req))
        return 0.05

    threading.Thread(target=accept_loop, daemon=True).start()
    bpy.app.timers.register(pump, persistent=True)
    print(f"[bridge] serving (UI) on {sock.getsockname()}", flush=True)


def main() -> None:
    argv = sys.argv[sys.argv.index("--") + 1:] if "--" in sys.argv else []
    ap = argparse.ArgumentParser()
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=8765)
    ap.add_argument("--token", default="")
    ap.add_argument("--parent-pid", type=int, default=0)
    ap.add_argument("--idle-timeout", type=float, default=0.0)
    args = ap.parse_args(argv)
    global TOKEN, PARENT_PID, IDLE_TIMEOUT
    TOKEN, PARENT_PID, IDLE_TIMEOUT = args.token, args.parent_pid, max(0.0, args.idle_timeout)
    _touch()

    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
    sock.bind((args.host, args.port))
    sock.listen(8)
    if bpy.app.background:
        serve_blocking(sock)
    else:
        serve_ui(sock)


if __name__ == "__main__":  # Blender runs --python scripts as __main__; importing this must not serve
    main()
