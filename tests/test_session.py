"""End-to-end check of the packaged skill with real Blender and no API calls: the step-by-step loop a coding
agent (Claude Code / Codex) drives through `rt`, one command per step, on examples/sphere_high.obj.

    python3 tests/test_session.py                 # Blender from BLENDER_BIN, else the macOS default path

Round 1: two contours bridged -> finish -> a scripted "not passed" verdict; then Blender is killed and `revive`
restores the retopo from the autosave; round 2 fills the caps -> passed -> export. Along the way: an overlay
registered as a flow reference, an ERROR observation, `shape_check`. Finally a detached bridge with a short idle
timeout must exit by itself. Output goes to runs/session_test (git-ignored). Needs a POSIX system.
"""

from __future__ import annotations

import json
import os
import shutil
import signal
import socket
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SCRIPTS = ROOT / "skills" / "quadloom" / "scripts"
sys.path.insert(0, str(SCRIPTS))

from quadloom.blender_client import BlenderClient, _pid_alive  # noqa: E402
from quadloom.config import Config  # noqa: E402

RUN = ROOT / "runs" / "session_test"
RT = [sys.executable, str(SCRIPTS / "rt.py")]


def check(cond: object, msg: str) -> None:
    print(("  ok   " if cond else "  FAIL ") + msg)
    if not cond:
        raise AssertionError(msg)


def rt(*args: str, stdin: str | None = None) -> tuple[int, str]:
    env = {k: v for k, v in os.environ.items() if not k.startswith("RETOPO_LLM_")}  # no gateway: no API calls
    r = subprocess.run(RT + list(args), input=stdin, capture_output=True, text=True, timeout=600, env=env)
    return r.returncode, r.stdout + r.stderr


def state() -> dict:
    return json.loads((RUN / "session.json").read_text())


def main() -> None:
    shutil.rmtree(RUN, ignore_errors=True)
    R = ("--run", str(RUN))
    pid = None
    try:
        print("== tools")
        code, out = rt("tools")
        check(code == 0 and "add_contour" in out and "shape_check" in out and "finish" in out, "rt tools lists the tools")

        print("== start + plan")
        code, out = rt("start", str(ROOT / "examples" / "sphere_high.obj"), *R, "--faces", "600", "--rounds", "3",
                       "--steps", "8", "--idle-timeout", "600")
        check(code == 0 and "session started" in out, f"start ({out.strip()[-300:]})")
        pid = state()["pid"]
        code, out = rt("plan-render", *R)
        check(code == 0 and (RUN / "plan" / "high_front.png").is_file()
              and not list((RUN / "plan").glob("*_grid.*"))
              and (RUN / "plan" / "overlay_prompt_front.txt").is_file(),
              "plan-render: renders without grids, overlay prompts")
        check_overlay_reference()
        plan = {"object_type": "sphere", "symmetry": "none", "build_steps": [
            {"step": 1, "region": "band", "move": "add_contour", "n_verts": 16},
            {"step": 2, "region": "caps", "move": "fill", "n_verts": 16}]}
        code, out = rt("plan-set", *R, "-", stdin=json.dumps(plan))
        check(code == 0 and "TASK FOR THIS ROUND" in out, "plan-set starts round 1")

        print("== round 1: band")
        for name, args in (("add_contour", {"plane_co": [0, 0, -0.7], "plane_no": [0, 0, 1], "n": 16}),
                           ("add_contour", {"plane_co": [0, 0, 0.7], "plane_no": [0, 0, 1], "n": 16}),
                           ("bridge_chains", {"a": [0, 0, -0.7], "b": [0, 0, 0.7], "cuts": 6})):
            code, out = rt("tool", *R, name, json.dumps(args))
            check(code == 0 and not out.startswith("ERROR"), f"{name} ({out.splitlines()[0][:90]})")
        code, out = rt("tool", *R, "render", '{"views": ["front"]}')
        check(code == 0 and (RUN / "steps" / "step004_front.jpg").is_file(), "render writes steps/step004_front.jpg")
        code, out = rt("tool", *R, "fill_chain", '{"chain": 99}')
        check(code == 0 and "ERROR in Blender" in out, "a failing op comes back as an ERROR observation")
        code, out = rt("tool", *R, "finish", '{"summary": "band, two 16-vert holes"}')
        check(code == 0 and "metric gate: FAIL" in out and (RUN / "round01" / "retopo_front.jpg").is_file()
              and (RUN / "round01" / "retopo.obj").is_file(), "finish: round renders, round mesh, gate fails (holes)")
        prompt = (RUN / "round01" / "critic_prompt.md").read_text()
        check("BUILD LOG" in prompt and "bridge_chains +112 faces" in prompt and "PROCESS RULE" not in out,
              "the critic prompt carries the round's build log; no hard-rule-2 violation")
        code, out = rt("verdict", *R, "-", stdin='{"passed": false, "score": 6, "summary": "caps missing", '
                                                '"issues": [], "next_focus": "fill both caps"}')
        check(code == 0 and "round 2 starts" in out and "fill both caps" in out, "verdict -> round 2 task")

        print("== Blender dies -> revive from the autosave")
        os.killpg(pid, signal.SIGKILL)
        time.sleep(1)
        code, out = rt("tool", *R, "get_stats")
        check(code == 1 and "revive" in out, "a dead bridge: exit 1, pointing at revive")
        code, out = rt("revive", *R)
        check(code == 0 and "112 faces" in out, f"revive restores the 112-face band ({out.splitlines()[0][:120]})")
        pid = state()["pid"]

        print("== round 2: caps")
        for args in ({"chain": [0, 0, -1]}, {"chain": [0, 0, 1]}):
            code, out = rt("tool", *R, "fill_chain", json.dumps(args))
            check(code == 0 and '"added_faces": 16' in out, "fill_chain adds a 16-quad cap")
        code, out = rt("tool", *R, "relax", '{"iterations": 4}')
        check(code == 0 and "relaxed_verts" in out, "relax")
        code, out = rt("tool", *R, "shape_check", '{"view": "top", "xy": [0.5, 0.5]}')
        chk = json.JSONDecoder().raw_decode(out[out.index("{"):])[0] if code == 0 and "{" in out else {}
        check(chk.get("high_samples", 0) > 0 and chk.get("hausdorff95_rel", 1) < 0.02 and "worst" in chk,
              f"shape_check (view + xy): local match of the top cap ({out.strip()[:160]})")
        code, out = rt("tool", *R, "finish", '{"summary": "caps closed"}')
        check(code == 0 and "metric gate: PASS" in out, "finish: the closed sphere passes the gate")
        code, out = rt("verdict", *R, "-", stdin='{"passed": true, "score": 8, "summary": "clean"}')
        check(code == 0 and "ACCEPTED" in out, "verdict passed + gate -> ACCEPTED")
        code, out = rt("export", *R)
        res = json.loads((RUN / "result.json").read_text())
        check(code == 0 and res["accepted"] and res["rounds"] == 2 and res["stats"]["faces"] == 144
              and res["stats"]["quad_ratio"] == 1.0, "export: accepted, 2 rounds, 144 quads")
        deadline = time.time() + 15
        while time.time() < deadline and _pid_alive(pid):
            time.sleep(0.3)
        check(not _pid_alive(pid), "export stopped Blender")
        pid = None

        print("== a forgotten detached bridge exits after its idle timeout")
        cfg = Config()
        cfg.blender_port = _free_port()
        bl = BlenderClient(cfg)
        bl.launch(detach=True, idle_timeout=3)
        check(bl.proc is None and bl.pid and bl.ping() is not None, "detached launch: running, not owned by proc")
        idle_pid = bl.pid
        deadline = time.time() + 30
        while time.time() < deadline and _pid_alive(idle_pid):
            time.sleep(0.5)
        alive = _pid_alive(idle_pid)
        if alive:
            bl.stop_detached(idle_pid)
        check(not alive, "the idle bridge exited by itself")
    finally:
        if pid and _pid_alive(pid):
            os.killpg(pid, signal.SIGKILL)
    print("SESSION TEST PASSED")


def check_overlay_reference() -> None:
    print("== plan-overlay: the overlay is a flow reference, kept as is")
    gen = RUN / "generated.png"
    gen.write_bytes((RUN / "plan" / "high_front.png").read_bytes())  # stands in for an image generator's edit
    code, out = rt("plan-overlay", "--run", str(RUN), "--view", "front", str(gen))
    dst = RUN / "plan" / "plan_front.png"
    check(code == 0 and dst.read_bytes() == gen.read_bytes() and not list((RUN / "plan").glob("*_grid.*")),
          f"registered unchanged, no grid ({out.splitlines()[0][:100]})")
    check(state()["plan_images"] == [str(dst)] and str(dst) in (RUN / "plan" / "planner_prompt.md").read_text(),
          "the overlay is a plan image and in the planner prompt")
    bad = RUN / "generated.txt"
    bad.write_text("not an image")
    code, out = rt("plan-overlay", "--run", str(RUN), "--view", "front", str(bad))
    check(code == 2 and "overlays must be" in out, "a non-image file is refused")


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


if __name__ == "__main__":
    main()
