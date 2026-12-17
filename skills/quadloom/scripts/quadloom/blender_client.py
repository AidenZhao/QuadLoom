"""Client for the JSON-over-TCP Blender bridge (quadloom/blender/bridge_server.py).

`BlenderClient.launch()` starts Blender with the bridge (or attaches to one already running), `call()` runs a
named op from quadloom/blender/retopo_ops.py, `exec()` runs arbitrary bpy/bmesh code, and `shutdown()`
stops the Blender it launched. `launch(detach=True)` starts a bridge that outlives this process (the
step-by-step session CLI); `stop_detached()` stops it later. One request per connection: a JSON line out, a
JSON line back.
"""

from __future__ import annotations

import json
import os
import shutil
import signal
import socket
import subprocess
import time
import uuid
from typing import Any

from .config import Config


class BlenderError(RuntimeError):
    """An op or exec failed inside Blender; `stdout` holds what the code printed before failing."""

    def __init__(self, error: str, stdout: str = ""):
        super().__init__(error)
        self.error, self.stdout = error, stdout


class BlenderClient:
    """Launches/attaches to the bridge and sends it requests. Usable as a context manager:
    `with BlenderClient(cfg) as bl: bl.launch(); ...` shuts down the Blender it launched on exit."""

    def __init__(self, cfg: Config):
        self.cfg = cfg
        self.proc: subprocess.Popen | None = None
        self.token: str | None = None  # nonce of the bridge we launched
        self.pid: int | None = None  # pid of the Blender we launched (kept after a detached launch)

    def __enter__(self) -> BlenderClient:
        return self

    def __exit__(self, *exc: object) -> None:
        self.shutdown()

    # -- lifecycle ---------------------------------------------------------
    def launch(self, ui: bool = False, timeout: float = 60, attach: bool = False, detach: bool = False,
               idle_timeout: float = 0) -> None:
        """Start Blender with the bridge. A bridge already listening on the
        port is only reused with attach=True (e.g. a Blender UI you started
        yourself) — otherwise it may be another run, whose scene we'd wipe.

        detach=True: the bridge outlives this process (no parent-pid watch) and shutdown() leaves it running;
        `self.pid` / `self.token` identify it, stop it with stop_detached(). idle_timeout: seconds without a
        request after which the bridge exits by itself (0 = never) — a safety net for detached bridges."""
        # "In use" = anything accepts a TCP connection (a busy bridge may be
        # too slow to answer a ping, but it still accepts).
        if self._port_open():
            if not attach:
                raise RuntimeError(f"port {self.cfg.blender_port} is already in use (another run's Blender "
                                   "bridge?); pass --port <free port>, or --attach to reuse a bridge")
            deadline = time.time() + timeout
            while time.time() < deadline:
                if self.ping() is not None:
                    return  # attached: self.proc stays None, so shutdown() leaves it running
                time.sleep(1)
            raise RuntimeError(f"port {self.cfg.blender_port} is in use but no bridge answers there")
        # Fail fast: otherwise Blender exits at once and we'd report a misleading "port taken?".
        bin_ = self.cfg.blender_bin
        if not (shutil.which(bin_) or os.path.isfile(bin_)):
            raise RuntimeError(f"Blender not found at {bin_!r}; set BLENDER_BIN")
        if not os.path.isfile(self.cfg.bridge_script):
            raise RuntimeError(f"bridge script not found: {self.cfg.bridge_script}")
        token = uuid.uuid4().hex
        cmd = [bin_, "--factory-startup"]
        if not ui:
            cmd.append("-b")
        cmd += ["--python", str(self.cfg.bridge_script), "--",
                "--host", self.cfg.blender_host, "--port", str(self.cfg.blender_port),
                "--token", token, "--parent-pid", "0" if detach else str(os.getpid()),
                "--idle-timeout", str(max(0, idle_timeout))]
        # Blender runs model-written code (run_python): keep the gateway URL / key out of its environment.
        env = {k: v for k, v in os.environ.items() if not k.startswith("RETOPO_LLM_")}
        # Own process group: a BLENDER_BIN wrapper's child Blender gets cleaned up too.
        self.proc = subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.STDOUT, env=env,
                                     start_new_session=(os.name != "nt"))
        try:
            deadline = time.time() + timeout
            while time.time() < deadline:
                if self.proc.poll() is not None:
                    raise RuntimeError(f"Blender exited with {self.proc.returncode} (port taken?)")
                pong = self.ping()
                if pong is not None:
                    if pong.get("token") != token:  # identity by nonce, not pid (wrappers fork)
                        raise RuntimeError(f"port {self.cfg.blender_port} answered by another bridge "
                                           f"(pid {pong.get('pid')}), not ours")
                    self.token, self.pid = token, self.proc.pid
                    if detach:
                        self.proc = None  # not ours to stop on exit; stop_detached(pid) does it explicitly
                    return
                time.sleep(0.5)
            raise TimeoutError("Blender bridge did not come up")
        except BaseException:  # never leave an orphaned Blender holding the port
            self._kill()
            raise

    def shutdown(self) -> None:
        """Stop the Blender this client launched (graceful request, then kill its process group).
        A no-op when nothing was launched, e.g. after attaching to someone else's bridge."""
        if self.proc is None:
            return
        try:
            try:
                if self.proc.poll() is None:
                    self._request({"type": "shutdown"}, timeout=5)
            except (OSError, ValueError):
                pass
            try:
                self.proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                pass
        finally:
            self._kill()  # runs even on a second Ctrl-C: the Blender group is never orphaned

    def stop_detached(self, pid: int | None, timeout: float = 10) -> None:
        """Stop a bridge started with launch(detach=True): ask it to shut down, then kill its process group
        (pid = that launch's `self.pid`) if it is still there after `timeout` seconds. Check first (ping token)
        that the bridge on the port is that one."""
        try:
            self._request({"type": "shutdown"}, timeout=5)
        except (OSError, ValueError):
            pass
        if not pid:
            return
        deadline = time.time() + timeout
        while time.time() < deadline and _pid_alive(pid):
            time.sleep(0.2)
        if _pid_alive(pid):
            try:
                if os.name != "nt":
                    os.killpg(pid, signal.SIGKILL)  # launched with start_new_session: pgid == pid
                else:
                    subprocess.run(["taskkill", "/F", "/T", "/PID", str(pid)], capture_output=True)
            except (ProcessLookupError, PermissionError):
                pass

    # -- requests ----------------------------------------------------------
    def call(self, fn: str, **kwargs: Any) -> Any:
        """Run the bridge op `fn` (a public function of retopo_ops) with keyword arguments and return its
        result; raises BlenderError with the traceback on failure."""
        return self._unwrap(self._request({"type": "call", "fn": fn, "kwargs": kwargs}))

    def exec(self, code: str) -> dict:
        """Run arbitrary bpy/bmesh code. Returns {"result", "stdout"};
        raises BlenderError with the traceback on failure."""
        resp = self._request({"type": "exec", "code": code})
        self._unwrap(resp)
        return {"result": resp["result"], "stdout": resp["stdout"]}

    def reload_ops(self) -> None:
        """Re-import retopo_ops inside Blender (pick up edits without restarting)."""
        self._unwrap(self._request({"type": "reload"}))

    def ping(self, timeout: float = 2) -> dict | None:
        """The bridge's ping result (incl. its `pid` and `token`), or None when nothing
        (or something other than a bridge) answers on the port."""
        try:
            resp = self._request({"type": "ping"}, timeout=timeout)
        except (OSError, ValueError):
            return None
        if isinstance(resp, dict) and resp.get("ok") and isinstance(resp.get("result"), dict):
            return resp["result"]
        return None

    def is_alive(self) -> bool:
        """True when a bridge answers a ping (False once the Blender we launched has exited)."""
        return self.ping() is not None

    # -- internals ---------------------------------------------------------
    def _kill(self) -> None:
        proc, self.proc, self.token = self.proc, None, None
        if proc is None:
            return
        try:
            if os.name != "nt":
                os.killpg(proc.pid, signal.SIGKILL)  # the whole group (wrapper + Blender)
            elif proc.poll() is None:
                subprocess.run(["taskkill", "/F", "/T", "/PID", str(proc.pid)], capture_output=True)
        except (ProcessLookupError, PermissionError):
            pass
        if proc.poll() is None:
            proc.kill()
        try:
            proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            pass

    def _port_open(self) -> bool:
        if os.name == "nt":
            with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
                try:
                    s.bind((self.cfg.blender_host, self.cfg.blender_port))
                    return False
                except OSError:
                    return True
        try:
            socket.create_connection((self.cfg.blender_host, self.cfg.blender_port), timeout=1).close()
            return True
        except ConnectionRefusedError:
            return False
        except OSError:
            return True  # e.g. timeout after connect attempt: treat as in use

    def _request(self, payload: dict, timeout: float = 600) -> dict:
        if self.proc is not None and self.proc.poll() is not None:
            # Our Blender is gone; whatever owns the port now is not ours.
            raise ConnectionError(f"our Blender exited (code {self.proc.returncode})")
        with socket.create_connection((self.cfg.blender_host, self.cfg.blender_port), timeout=timeout) as s:
            s.sendall(json.dumps(payload).encode() + b"\n")
            buf = bytearray()
            while not buf.endswith(b"\n"):
                chunk = s.recv(65536)
                if not chunk:
                    break
                buf += chunk
        return json.loads(buf)

    @staticmethod
    def _unwrap(resp: dict) -> Any:
        if not resp.get("ok"):
            raise BlenderError(resp.get("error") or "unknown error", resp.get("stdout", ""))
        return resp["result"]


def _pid_alive(pid: int) -> bool:
    """Best effort: is process `pid` still running (and not a zombie we could reap)?"""
    if os.name == "nt":
        out = subprocess.run(["tasklist", "/FI", f"PID eq {pid}"], capture_output=True, text=True).stdout
        return str(pid) in out
    try:
        if os.waitpid(pid, os.WNOHANG) != (0, 0):
            return False  # our child and it exited (reaped now)
    except ChildProcessError:
        pass  # not our child (launched by an earlier process): fall back to a signal probe
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
