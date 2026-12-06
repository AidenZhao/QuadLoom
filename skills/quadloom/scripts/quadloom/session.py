"""`rt`, QuadLoom's CLI: the retopology loop driven step by step by a coding agent (Claude Code, Codex).

The agent plays planner, executor and critic itself (or hands planner / critic to the gateway models), with the
prompts in the skill's roles/*.md (loaded by prompts.py). Every executor tool call is one shell command, and
the loop's state lives in <run>/session.json between commands: the Blender bridge (a detached Blender that
outlives each command), plan, round, step budget, task and progress log.
plan -> [build one region -> critique] x N -> export.

    start MESH --run DIR    launch Blender and load the high poly (--resume, --focus, --faces, --rounds ...)
    plan-render             renders for planning (+ image-model overlays when a gateway is configured)
    plan-overlay            register an edge-flow overlay the agent generated itself (e.g. Codex image_gen)
    plan-set FILE           register the plan JSON the agent wrote (or: plan-auto, plan-reuse DIR)
    brief                   the executor's instructions and this round's task
    tools                   the executor's tools and their parameters
    tool NAME [JSON]        one tool call; `finish` ends the round (stats, renders, gate, critic prompt)
    verdict FILE            record the critic's review -> next round's task, or accepted (or: critique-llm)
    export                  retopo.obj + result.json, then stop Blender
    status / revive / stop  where the run stands / relaunch a lost Blender from the autosave / stop Blender

Exit codes: 0 ok (tool ERROR observations included: they are feedback for the agent), 1 Blender / export
failure, 2 usage error or a command that doesn't fit the run's phase.
"""

from __future__ import annotations

import argparse
import contextlib
import json
import logging
import math
import os
import shlex
import shutil
import socket
import sys
from dataclasses import asdict
from pathlib import Path

from .agents import Critic, Plan, Planner, Verdict
from .agents.planner import IMAGE_EXTS
from .blender_client import BlenderClient, BlenderError
from .config import STEP_SAFETY_CAP, Config
from .llm import LLMError, OpenAICompatLLM, parse_json
from .prompts import (CRITIC_JSON_ONLY, CRITIC_SYSTEM, CRITIC_USER_MSG, EXECUTOR_PREAMBLE, EXECUTOR_ROUND_MSG,
                      EXECUTOR_SYSTEM, FIRST_TASK, FOCUS_SUFFIX, IMAGES, OVERLAY_EDIT, PLAN_SUBMIT,
                      PLANNER_IMAGE_PROMPT, PLANNER_NOTES_SYSTEM, PLANNER_NOTES_USER_MSG, PROGRESS_TASK, RESUME_TASK)
from .tools import REGISTRY, VIEWS, BridgeDown, Observation, Tool, ToolContext, run_tool, tool_specs
from .trace import Trace

HIGH, RETOPO = "HighPoly", "Retopo"  # object names in the Blender scene
STATE = "session.json"
AUTOSAVE = "autosave.obj"  # the retopo after every editing tool call: what `revive` and `export` fall back to
IDLE_TIMEOUT_S = 2 * 3600  # a forgotten detached Blender exits after this long without a request
READ_ONLY_TOOLS = {"get_stats", "shape_check", "render", "pick_points", "bounds", "chains", "chain_points",
                   "checkpoint", "finish"}
# Hard rule 2 (SKILL.md): one element per editing call, and run_python never builds. A call that adds more faces
# than PAVE_SHARE of the face budget (at least PAVE_MIN) is paving; run_python may add at most RUN_PYTHON_SLACK
# faces / verts (a tiny fix). rollback / symmetrize legitimately add many faces and are not counted.
PAVE_SHARE, PAVE_MIN = 0.04, 128
RUN_PYTHON_SLACK = (2, 4)
NOT_BUILDING = READ_ONLY_TOOLS | {"rollback", "symmetrize"}
CONFIG_FIELDS = ("target_faces", "max_rounds", "max_react_steps", "views", "render_resolution")


class SessionError(Exception):
    """A message for the agent instead of a traceback: exit code 2 (usage / phase) or 1 (Blender)."""

    def __init__(self, msg: str, code: int = 2):
        super().__init__(msg)
        self.code = code


class Session:
    """One run's state (<run>/session.json) plus the operations the commands share."""

    def __init__(self, run: Path, state: dict, prog: str):
        self.run, self.s, self.prog = run, state, prog
        self.trace = Trace(run / "trace.jsonl")

    @classmethod
    def load(cls, run: Path, prog: str) -> Session:
        p = run / STATE
        if not p.is_file():
            raise SessionError(f"no session in {run}; start one with: {prog} start MESH --run {_q(run)}")
        return cls(run, json.loads(p.read_text(encoding="utf-8")), prog)

    def save(self) -> None:
        tmp = self.run / (STATE + ".tmp")
        tmp.write_text(json.dumps(self.s, indent=1, ensure_ascii=False), encoding="utf-8")
        os.replace(tmp, self.run / STATE)

    def cmd(self, sub: str, *rest: str) -> str:
        """A ready-to-run command line for this session (printed as the next step)."""
        return " ".join([self.prog, sub, "--run", _q(self.run), *rest])

    @property
    def cfg(self) -> Config:
        cfg = Config()
        for k, v in self.s["config"].items():
            setattr(cfg, k, tuple(v) if k == "views" else v)
        cfg.blender_port = self.s["port"]
        return cfg

    # -- Blender -------------------------------------------------------------
    def client(self) -> BlenderClient:
        """A client for this session's bridge; raises SessionError (code 1) when it is gone or not ours."""
        bl = BlenderClient(self.cfg)
        pong = bl.ping()
        if pong is None:
            raise SessionError(f"the Blender bridge on port {self.s['port']} is not answering (Blender exited, "
                               f"timed out after idling, or crashed). Relaunch it from the autosave: "
                               f"{self.cmd('revive')}", 1)
        if self.s.get("token") and pong.get("token") != self.s["token"]:
            raise SessionError(f"port {self.s['port']} is answered by another bridge (pid {pong.get('pid')}), "
                               f"not this session's Blender. Relaunch this session's: {self.cmd('revive')}", 1)
        return bl

    def launch(self, ui: bool = False, attach: bool = False) -> BlenderClient:
        bl = BlenderClient(self.cfg)
        try:
            bl.launch(ui=ui, attach=attach, detach=True, idle_timeout=self.s["idle_timeout"])
        except (RuntimeError, TimeoutError) as e:
            raise SessionError(f"could not start Blender: {e}", 1) from e
        self.s.update(token=bl.token, pid=bl.pid, attached=bl.pid is None)
        return bl

    def stop(self, bl: BlenderClient | None = None) -> str:
        bl = bl or BlenderClient(self.cfg)
        pong = bl.ping()
        if pong is None:
            return "Blender is not running"
        if not self.s.get("token"):
            return f"left the attached bridge on port {self.s['port']} running (this session did not launch it)"
        if pong.get("token") != self.s["token"]:
            return f"port {self.s['port']} belongs to another bridge: left it running"
        bl.stop_detached(self.s.get("pid"))
        return f"stopped Blender (pid {self.s.get('pid')})"

    def load_scene(self, bl: BlenderClient, retopo_mesh: Path | None) -> dict | None:
        """Step 0: high poly in, retopo (empty or loaded), target edge, mirror plane."""
        bl.call("reset_scene")
        bl.call("import_mesh", path=self.s["mesh"], name=HIGH)
        loaded = None
        if retopo_mesh:
            loaded = bl.call("import_retopo", path=str(retopo_mesh), name=RETOPO)
        else:
            bl.call("ensure_retopo", name=RETOPO)
        area = bl.call("surface_area", obj=HIGH)
        center = list(bl.call("bounds", obj=HIGH)["center"])
        sym = bl.call("symmetry_plane", obj=HIGH, axis="X")
        center[0] = sym["plane"]  # robust mirror plane (an accessory can't shift it)
        high = bl.call("mesh_stats", obj=HIGH)
        self.s.update(area=area, target_edge=math.sqrt(area / self.s["config"]["target_faces"]), center=center,
                      symmetry=sym, high_open_chains=high["open_chains"],
                      high_size={"verts": high.get("verts"), "faces": high.get("faces")})
        self.trace.log("loaded", mesh=self.s["mesh"], area=area, target_edge=self.s["target_edge"], center=center,
                       symmetry=sym, high_open_chains=high["open_chains"],
                       retopo=str(retopo_mesh) if retopo_mesh else None)
        return loaded

    def autosave(self, bl: BlenderClient) -> None:
        with contextlib.suppress(Exception):  # best effort: never turn a good tool call into a failure
            bl.call("export_mesh", obj=RETOPO, path=str(self.run / AUTOSAVE))

    def ctx(self, bl: BlenderClient) -> ToolContext:
        return ToolContext(self.cfg, bl, HIGH, RETOPO, self.run, target_edge=self.s["target_edge"],
                           center=tuple(self.s["center"]), half=self.s.get("half"), step=self.s["step"])

    # -- plan ----------------------------------------------------------------
    def plan(self) -> Plan:
        notes_path = Path(self.s["plan_dir"]) / "plan.json"
        notes = json.loads(notes_path.read_text(encoding="utf-8")) if notes_path.is_file() else {}
        return Plan(self.s.get("plan_sources") or [], self.s.get("plan_images") or [], notes)

    def overlay_view(self, path: str) -> str:
        """plan/plan_<view>.<ext> -> <view>."""
        return Path(path).stem.removeprefix("plan_").removesuffix("_grid")

    def missing_overlays(self) -> list[str]:
        have = {self.overlay_view(p) for p in self.s.get("plan_images") or []}
        return [v for v in self.s["config"]["views"] if v not in have]

    def set_overlays(self, views_to_images: dict[str, str | None]) -> None:
        """Replace / drop (None) the overlays of the given views; plan_images stay in the run's view order."""
        views = list(self.s["config"]["views"])
        images = {self.overlay_view(p): p for p in self.s.get("plan_images") or []}
        images.update(views_to_images)
        self.s["plan_images"] = [images[v] for v in views if images.get(v)]

    def add_overlay(self, view: str, raw: Path) -> Path:
        """Register an overlay image drawn on plan/high_<view>.png: copied as is to plan/plan_<view>.<ext> (it is
        a flow reference only, so its framing need not match the render) and added to the plan images."""
        ext = raw.suffix.lower()
        if ext not in IMAGE_EXTS:
            raise SessionError(f"{raw.name}: overlays must be {', '.join(IMAGE_EXTS)} images")
        if raw.stat().st_size == 0:
            raise SessionError(f"{raw} is empty")
        plan_dir = Path(self.s["plan_dir"])
        for old in plan_dir.glob(f"plan_{view}.*"):  # an earlier overlay of this view, maybe another format
            if old.suffix.lower() in IMAGE_EXTS and old.resolve() != raw.resolve():
                old.unlink()
        dst = plan_dir / f"plan_{view}{ext}"
        if raw.resolve() != dst.resolve():
            shutil.copy2(raw, dst)
        self.set_overlays({view: str(dst)})
        self.trace.log("overlay", view=view, source=str(raw), dst=str(dst))
        return dst

    def write_planner_prompt(self) -> Path:
        """plan/planner_prompt.md: the planner system prompt + the renders and overlays to look at."""
        sources, images = self.s.get("plan_sources") or [], self.s.get("plan_images") or []
        user = PLANNER_NOTES_USER_MSG.format(n_renders=len(sources), renders=[Path(p).stem for p in sources],
                                             overlays=[Path(p).stem for p in images],
                                             target_faces=self.s["config"]["target_faces"])
        prompt = "\n\n".join([PLANNER_NOTES_SYSTEM.rstrip(), IMAGES.format(paths=_numbered(sources + images)),
                               user, PLAN_SUBMIT.format(cmd=self.cmd("plan-set"))]) + "\n"
        path = Path(self.s["plan_dir"]) / "planner_prompt.md"
        path.write_text(prompt, encoding="utf-8")
        return path

    def overlay_howto(self) -> str:
        """How to add overlays with the agent's own image generator, for the views that have none."""
        plan_dir = Path(self.s["plan_dir"])
        lines = ["EDGE-FLOW OVERLAYS (recommended): none yet for " + ", ".join(self.missing_overlays()) + ".",
                 "If you can generate / edit images (Codex: the built-in image_gen tool), make one per view, as an "
                 "EDIT of that view's render, with the prompt file's text, then register it:"]
        for v in self.missing_overlays():
            lines += [f"  {v}: render {plan_dir / f'high_{v}.png'}  prompt {plan_dir / f'overlay_prompt_{v}.txt'}",
                      f"      {self.cmd('plan-overlay', '--view', v, '<generated image>')}"]
        lines.append("Overlays are a flow reference (loops, poles, density) for planner, executor and critic, not a "
                     "source of coordinates, so a slightly re-framed result is fine. Registered overlays are added to "
                     "the planner prompt. Without an image generator, skip this and plan from the renders.")
        return "\n".join(lines)

    def set_plan(self, notes: dict, bl: BlenderClient) -> str:
        """Store the plan; in the plan phase this also starts round 1 (FIRST_TASK / RESUME_TASK + focus)."""
        if not self.s.get("plan_sources"):
            raise SessionError(f"render the high poly for planning first: {self.cmd('plan-render')}")
        (Path(self.s["plan_dir"]) / "plan.json").write_text(json.dumps(notes, ensure_ascii=False, indent=2),
                                                             encoding="utf-8")
        half = "+X" if str(notes.get("symmetry", "")).strip().lower().startswith("x") else None
        self.s["half"] = half
        warn = [f"warning: the plan has no `{k}`" for k in ("symmetry", "build_steps") if k not in notes]
        self.trace.log("plan", images=self.s.get("plan_images"), notes=notes)
        if self.s["phase"] != "plan":
            self.save()
            return "\n".join(warn + [f"plan updated (half: {half}); round {self.s['round']} continues."])
        if self.s.get("resume"):
            s0 = bl.call("mesh_stats", obj=RETOPO, reference=HIGH, half=half)
            task = RESUME_TASK.format(stats=json.dumps(s0))
        else:
            task = FIRST_TASK
        if self.s.get("focus"):
            task += FOCUS_SUFFIX.format(focus=self.s["focus"])
        self.s.update(task=task, round=1, steps_used=0, phase="build", round_log=[])
        self.save()
        return "\n".join(warn + ["plan registered; round 1 starts.", "", self.brief()])

    # -- texts ---------------------------------------------------------------
    def brief(self, full: bool = True) -> str:
        """The executor's instructions (full) or just this round's task."""
        plan = self.plan()
        ref, label = plan.reference()
        parts = []
        if full:
            parts.append(EXECUTOR_PREAMBLE.format(tool=self.cmd("tool"), tools=self.cmd("tools")))
            parts.append(EXECUTOR_SYSTEM.format(high=HIGH, retopo=RETOPO, edge=self.s["target_edge"],
                                                faces=self.s["config"]["target_faces"],
                                                center=tuple(self.s["center"])))
        attached = label + ("\n" + IMAGES.format(paths=_numbered(ref)) if ref else "")
        parts.append(EXECUTOR_ROUND_MSG.format(
            plan=plan.brief() if full else f"(unchanged; `{self.cmd('brief')}` prints it)",
            label=attached, task=self.s["task"]))
        parts.append(f"{self.budget_line()}\nEnd the round with: {self.finish_cmd()}")
        return "\n\n".join(parts)

    def budget_line(self) -> str:
        c = self.s["config"]
        cap = c["max_react_steps"] or "no limit"
        return f"[round {self.s['round']}/{c['max_rounds']} · {self.s['steps_used']}/{cap} tool calls used this round]"

    def finish_cmd(self) -> str:
        return self.cmd("tool", "finish", _q(json.dumps({"summary": "what you built, open chains left, problems"})))

    # -- hard rule 2: how the round was built ---------------------------------------
    def retopo_size(self, bl: BlenderClient) -> tuple[int, int] | None:
        """(faces, verts) of the retopo; None if the bridge can't say (the check is then skipped)."""
        with contextlib.suppress(Exception):
            o = next((o for o in bl.call("list_objects") if o["name"] == RETOPO), None)
            return (o["faces"], o["verts"]) if o else (0, 0)
        return None

    def rule_check(self, tool: str, faces: int, verts: int) -> str:
        """A warning for the executor when one editing call broke hard rule 2, else ''."""
        if tool == "run_python" and (faces > RUN_PYTHON_SLACK[0] or verts > RUN_PYTHON_SLACK[1]):
            return (f"RULE VIOLATION (hard rule 2D): run_python added {faces} faces / {verts} verts. run_python "
                    "never builds: rollback this and place the geometry with the build tools, one element per call.")
        limit = max(PAVE_MIN, round(PAVE_SHARE * self.cfg.target_faces))
        if faces > limit:
            return (f"RULE VIOLATION (hard rule 2B/C): this call added {faces} faces (limit {limit} per call). That "
                    "is paving, not one element: rollback and build it loop by loop, a few rows at a time.")
        return ""

    def build_log(self) -> str:
        """This round's editing calls with the faces each one added: what the critic judges the process by."""
        log = self.s.get("round_log") or []
        if not log:
            return "(no editing calls this round)"
        lines = [f"step {e['step']}: {e['tool']} {e['faces']:+d} faces {e['verts']:+d} verts"
                 + (f" ({e['note']})" if e.get("note") else "") + (" [RULE VIOLATION]" if e.get("violation") else "")
                 for e in log]
        return "\n".join(lines if len(lines) <= 80 else [f"... {len(lines) - 80} earlier calls"] + lines[-80:])

    def process_failures(self) -> list[str]:
        bad = [e for e in self.s.get("round_log") or [] if e.get("violation")]
        if not bad:
            return []
        calls = "; ".join(f"step {e['step']} {e['tool']} {e['faces']:+d} faces" for e in bad[:6])
        return [f"PROCESS RULE broken (hard rule 2: one element per call, run_python never builds) in "
                f"{len(bad)} call(s): {calls}. Roll those back and rebuild them element by element."]

    def critic_prompt(self, renders: list[str], stats: dict) -> str:
        plan = self.plan()
        ref, label = plan.reference()
        user = CRITIC_USER_MSG.format(n_ref=len(ref), label=label, stats=json.dumps(stats, indent=1),
                                      plan=plan.brief(), build_log=self.build_log())
        return "\n\n".join([CRITIC_SYSTEM.rstrip(), IMAGES.format(paths=_numbered(list(ref) + renders)),
                            user, CRITIC_JSON_ONLY]) + "\n"

    # -- rounds --------------------------------------------------------------
    def end_round(self, bl: BlenderClient, summary: str) -> str:
        """After `finish`, between executor and critic: stats, renders, checkpoint, a per-round mesh file, the metric
        gate and the critic prompt."""
        cfg, r = self.cfg, self.s["round"]
        rdir = self.run / f"round{r:02d}"
        stats = bl.call("mesh_stats", obj=RETOPO, reference=HIGH, half=self.s.get("half"))
        renders = bl.call("render_views", out_dir=str(rdir), prefix="retopo", views=list(cfg.views), frame=HIGH,
                          show=[HIGH], retopo=RETOPO, target=HIGH, resolution=cfg.render_resolution)
        bl.call("checkpoint", obj=RETOPO, tag=f"round{r}")
        with contextlib.suppress(Exception):
            bl.call("export_mesh", obj=RETOPO, path=str(rdir / "retopo.obj"))
        self.autosave(bl)
        gate = self.process_failures() + Critic(cfg, None).gate(stats, self.s["high_open_chains"])
        prompt_path = rdir / "critic_prompt.md"
        prompt_path.write_text(self.critic_prompt(renders, stats), encoding="utf-8")
        self.s.update(phase="review", summary=summary, stats=stats, gate=gate, renders=renders)
        self.save()
        self.trace.log("round_end", round=r, summary=summary, stats=stats, gate_failures=gate)
        keys = ("faces", "coverage", "coverage_half", "quad_ratio", "pole_ratio", "open_chains", "non_manifold_edges",
                "surface_dev_max_rel", "shape_chamfer_rel", "shape_hausdorff95_rel", "shape_normal_consistency")
        metrics = ", ".join(f"{k}={stats[k]}" for k in keys if k in stats)
        lines = [f"Round {r} ended. Summary: {summary.strip()[:300]}", f"metrics: {metrics}",
                 "metric gate: " + ("PASS" if not gate else "FAIL"), *[f"  - {g}" for g in gate],
                 f"retopo renders + snapshot: {rdir} (checkpoint tag round{r})", "",
                 "NEXT: the CRITIC reviews this round, independently of the executor.",
                 f"  critic prompt (images, metrics, rubric, reply format): {prompt_path}",
                 f"  record its JSON verdict: {self.cmd('verdict', '<file>')}   (or `-` to read it from stdin)",
                 f"  or let the gateway critic model review it: {self.cmd('critique-llm')}"]
        return "\n".join(lines)

    def apply_verdict(self, v: Verdict) -> str:
        """After the critique: accept, stop at max_rounds, or build the next round's task."""
        r, c = self.s["round"], self.s["config"]
        rdir = self.run / f"round{r:02d}"
        rdir.mkdir(parents=True, exist_ok=True)
        (rdir / "verdict.json").write_text(json.dumps(asdict(v), indent=1, ensure_ascii=False), encoding="utf-8")
        self.trace.log("round", round=r, summary=self.s.get("summary"), stats=self.s.get("stats"), verdict=asdict(v))
        self.s.update(score=v.score, accepted=v.accepted, verdict=asdict(v))
        head = (f"Round {r} verdict: score {v.score}/10, critic passed={v.passed}, "
                f"metric gate failures={len(v.gate_failures)}.")
        if v.accepted:
            self.s["phase"] = "done"
            self.save()
            return f"{head}\nACCEPTED: the critic passed it and the metric gate holds. Export: {self.cmd('export')}"
        if r >= c["max_rounds"]:
            self.s["phase"] = "done"
            self.save()
            return (f"{head}\nNot accepted, and that was the last round ({c['max_rounds']}). "
                    f"Export what exists: {self.cmd('export')}")
        progress = self.s.setdefault("progress", [])
        progress.append(f"Round {r}: {str(self.s.get('summary') or '').strip()[:600]}")
        task = PROGRESS_TASK.format(log="\n".join(progress[-6:]), stats=json.dumps(self.s.get("stats")),
                                    review=v.to_task())
        self.s.update(task=task, round=r + 1, steps_used=0, phase="build", round_log=[])
        self.save()
        return f"{head}\nNot accepted yet: round {r + 1} starts.\n\n" + self.brief(full=False)

    def next_hint(self) -> str:
        ph = self.s["phase"]
        if ph == "plan":
            if self.s.get("plan_sources"):
                overlay = self.cmd("plan-overlay", "--view", "<view>", "<image>")
                return (f"optional overlays ({overlay}), then write the "
                        f"plan JSON (see {Path(self.s['plan_dir']) / 'planner_prompt.md'}) and "
                        f"{self.cmd('plan-set', '<file>')}  (or {self.cmd('plan-auto')})")
            return f"{self.cmd('plan-render')}  (or {self.cmd('plan-reuse', '<earlier run>/plan')})"
        if ph == "build":
            return f"keep building with {self.cmd('tool', '<name>', '<json>')}; {self.cmd('brief')} reprints the task"
        if ph == "review":
            rdir = self.run / f"round{self.s['round']:02d}"
            return f"critic review of {rdir / 'critic_prompt.md'}, then {self.cmd('verdict', '<file>')}"
        return f"{self.cmd('export')}"


# --------------------------------------------------------------------------- #
# Commands
# --------------------------------------------------------------------------- #

def cmd_start(a: argparse.Namespace, prog: str) -> int:
    run = Path(a.run).resolve()
    if (run / STATE).is_file():
        raise SessionError(f"{run} already holds a session; continue it ({prog} status --run {_q(run)}) "
                           "or start the new one in another --run directory")
    mesh = Path(a.mesh).resolve()
    resume = Path(a.resume).resolve() if a.resume else None
    for p in [mesh] + ([resume] if resume else []):
        if not p.is_file():
            raise SessionError(f"file not found: {p}")
    cfg = Config()
    for attr, field in (("faces", "target_faces"), ("rounds", "max_rounds"), ("steps", "max_react_steps")):
        if getattr(a, attr) is not None:
            setattr(cfg, field, getattr(a, attr))
    if a.views:
        cfg.views = tuple(v.strip() for v in a.views.split(",") if v.strip())
        bad = [v for v in cfg.views if v not in VIEWS]
        if bad or not cfg.views:
            raise SessionError(f"unknown view(s) {bad}; valid: {', '.join(VIEWS)}")
    state = {"version": 1, "mesh": str(mesh), "resume": str(resume) if resume else None, "focus": a.focus,
             "config": {k: (list(getattr(cfg, k)) if k == "views" else getattr(cfg, k)) for k in CONFIG_FIELDS},
             "port": a.port or _free_port(), "idle_timeout": a.idle_timeout, "phase": "plan", "round": 0,
             "step": 0, "steps_used": 0, "task": "", "progress": [], "plan_dir": str(run / "plan"),
             "plan_sources": [], "plan_images": [], "half": None, "accepted": False, "score": None}
    run.mkdir(parents=True, exist_ok=True)
    sess = Session(run, state, prog)
    bl = sess.launch(ui=a.ui, attach=a.attach)
    try:
        loaded = sess.load_scene(bl, resume)
        sess.autosave(bl)
    except BaseException:
        if sess.s.get("token"):
            bl.stop_detached(sess.s.get("pid"))
        raise
    sess.save()
    s, c = sess.s, sess.s["config"]
    bridge = (f"attached to the bridge already running on port {s['port']} (its scene was reset)" if s["attached"]
              else f"Blender pid {s['pid']} on port {s['port']} (detached; exits after {s['idle_timeout']:.0f}s idle)")
    print("\n".join([
        f"session started: {run}",
        f"  {bridge}",
        f"  high poly: {mesh.name}: {s['high_size']['verts']} verts, {s['high_size']['faces']} faces, "
        f"{s['high_open_chains']} open chains of its own",
        *([f"  resumed retopo: {resume.name}: {loaded['faces']} faces"] if loaded else []),
        f"  target: ~{c['target_faces']} quads, edge length ≈ {s['target_edge']:.4f}; mirror plane x = "
        f"{s['symmetry']['plane']:.4f} (median mirror error {s['symmetry'].get('median_error_rel')})",
        f"  budget: {c['max_rounds']} rounds x {c['max_react_steps'] or 'unlimited'} tool calls; "
        f"views: {', '.join(c['views'])}",
        "",
        f"NEXT (planner): {sess.cmd('plan-render')}",
        f"  or reuse an earlier run's plan: {sess.cmd('plan-reuse', '<earlier run>/plan')}",
    ]))
    return 0


def cmd_plan_render(a: argparse.Namespace, prog: str) -> int:
    sess = Session.load(Path(a.run).resolve(), prog)
    if sess.s["phase"] != "plan":
        raise SessionError(f"the plan is already set (round {sess.s['round']}); plan-set FILE replaces its notes")
    bl, cfg = sess.client(), sess.cfg
    plan_dir = Path(sess.s["plan_dir"])
    clean = bl.call("render_views", out_dir=str(plan_dir), prefix="high", views=list(cfg.views), frame=HIGH,
                    show=[HIGH], resolution=cfg.render_resolution, grid=False)
    for v in cfg.views:  # for an image generator the agent runs itself (plan-overlay)
        (plan_dir / f"overlay_prompt_{v}.txt").write_text(
            PLANNER_IMAGE_PROMPT.format(view=v, target_faces=cfg.target_faces) + "\n\n" + OVERLAY_EDIT + "\n",
            encoding="utf-8")
    llm, notes = None, []
    if a.overlay != "none":
        try:
            llm = OpenAICompatLLM(cfg.llm_base_url, cfg.llm_api_key, proxy=cfg.llm_proxy,
                                  prompt_cache=cfg.prompt_cache)
        except LLMError as e:
            if a.overlay == "gateway":
                raise SessionError(f"--overlay gateway needs the LLM gateway: {e}") from e
            notes.append("no LLM gateway configured (RETOPO_LLM_BASE_URL / RETOPO_LLM_API_KEY): no gateway overlays")
    sess.s.update(plan_sources=clean, plan_images=[])
    if llm:  # the gateway image model draws plan/plan_<view>.<ext>
        for raw in Planner(cfg, llm).overlays(clean, plan_dir):
            view = Path(raw).stem.removeprefix("plan_")
            try:
                sess.add_overlay(view, Path(raw))
                notes.append(f"{view}: gateway overlay {raw}")
            except SessionError as e:
                notes.append(f"{view}: gateway overlay unusable ({e})")
        if not sess.s["plan_images"]:
            notes.append("the gateway image model returned no usable overlays (warnings above)")
    prompt_path = sess.write_planner_prompt()
    sess.save()
    out = [f"rendered {len(sess.s['plan_sources'])} view(s) into {plan_dir}; "
           f"{len(sess.s['plan_images'])} edge-flow overlay(s)", *notes, ""]
    if sess.missing_overlays():
        out += [sess.overlay_howto(), "",
                f"[PLANNER] then (or right away, if you skip overlays) follow {prompt_path}: open its images, write "
                f"the plan JSON and register it with {sess.cmd('plan-set', '<file>')} "
                f"(or let the gateway planner model write it: {sess.cmd('plan-auto')})"]
    else:
        out += ["[PLANNER] " + prompt_path.read_text(encoding="utf-8"),
                f"(saved as {prompt_path}; or let the gateway planner model write the plan: {sess.cmd('plan-auto')})"]
    print("\n".join(out))
    return 0


def cmd_plan_overlay(a: argparse.Namespace, prog: str) -> int:
    sess = Session.load(Path(a.run).resolve(), prog)
    if sess.s["phase"] != "plan":
        raise SessionError("overlays are part of planning: add them before plan-set (this run is past that)")
    if not sess.s.get("plan_sources"):
        raise SessionError(f"render the high poly for planning first: {sess.cmd('plan-render')}")
    views = list(sess.s["config"]["views"])
    if a.view not in views:
        raise SessionError(f"--view must be one of this run's views: {', '.join(views)}")
    if a.remove:
        sess.set_overlays({a.view: None})
        msg = f"removed the {a.view} overlay"
    else:
        if not a.image:
            raise SessionError("pass the generated image file (or --remove)")
        raw = Path(a.image).expanduser().resolve()
        if not raw.is_file():
            raise SessionError(f"file not found: {raw}")
        dst = sess.add_overlay(a.view, raw)
        msg = (f"{a.view} overlay registered as {dst}. Open it once: if it doesn't show this model with plan strokes "
               f"on it, regenerate it or drop it ({sess.cmd('plan-overlay', '--view', a.view, '--remove')}).")
    prompt_path = sess.write_planner_prompt()
    sess.save()
    missing = sess.missing_overlays()
    print("\n".join([msg, "views still without an overlay: " + (", ".join(missing) if missing else "none"),
                     f"planner prompt updated: {prompt_path} — when the overlays are done, follow it and register the "
                     f"plan with {sess.cmd('plan-set', '<file>')}"]))
    return 0


def cmd_plan_set(a: argparse.Namespace, prog: str) -> int:
    sess = Session.load(Path(a.run).resolve(), prog)
    text = sys.stdin.read() if a.file == "-" else Path(a.file).read_text(encoding="utf-8")
    notes = _json_object(text, "plan")
    if isinstance(notes, list):
        notes = {"build_steps": notes}
    print(sess.set_plan(notes, sess.client()))
    return 0


def cmd_plan_auto(a: argparse.Namespace, prog: str) -> int:
    sess = Session.load(Path(a.run).resolve(), prog)
    if not sess.s.get("plan_sources"):
        raise SessionError(f"render the high poly for planning first: {sess.cmd('plan-render')}")
    cfg = sess.cfg
    try:
        llm = OpenAICompatLLM(cfg.llm_base_url, cfg.llm_api_key, proxy=cfg.llm_proxy,
                              prompt_cache=cfg.prompt_cache)
    except LLMError as e:
        raise SessionError(f"plan-auto needs the LLM gateway ({e}); write the plan yourself and use plan-set") from e
    bl = sess.client()
    notes = Planner(cfg, llm).notes(sess.s["plan_sources"], sess.s["plan_images"], Path(sess.s["plan_dir"]))
    if set(notes) <= {"_warning"}:
        raise SessionError(f"the planner model failed ({notes.get('_warning')}); write the plan yourself "
                           f"(see {Path(sess.s['plan_dir']) / 'planner_prompt.md'}) and use plan-set", 1)
    print(sess.set_plan(notes, bl))
    return 0


def cmd_plan_reuse(a: argparse.Namespace, prog: str) -> int:
    sess = Session.load(Path(a.run).resolve(), prog)
    src, dst = Path(a.dir).resolve(), Path(sess.s["plan_dir"])
    if not (src / "plan.json").is_file():
        raise SessionError(f"{src} has no plan.json (pass an earlier run's plan/ directory)")
    if src != dst:
        dst.mkdir(parents=True, exist_ok=True)
        for f in src.iterdir():
            if f.is_file():
                shutil.copy2(f, dst / f.name)
    plan = Plan.load(dst)
    sess.s.update(plan_sources=plan.source_views, plan_images=plan.plan_images)
    print(f"reusing the plan from {src} ({len(plan.plan_images)} overlay(s), "
          f"{len(plan.notes.get('build_steps') or [])} build steps)")
    print(sess.set_plan(plan.notes, sess.client()))
    return 0


def cmd_brief(a: argparse.Namespace, prog: str) -> int:
    sess = Session.load(Path(a.run).resolve(), prog)
    if sess.s["phase"] == "plan":
        raise SessionError(f"no plan yet. Next: {sess.next_hint()}")
    print(sess.brief(full=not a.task_only))
    if sess.s["phase"] != "build":
        print(f"\n(phase {sess.s['phase']}: {sess.next_hint()})")
    return 0


def cmd_tools(a: argparse.Namespace, prog: str) -> int:
    if a.json:
        print(json.dumps(tool_specs(), indent=1, ensure_ascii=False))
    else:
        print("\n\n".join(_tool_doc(t) for t in REGISTRY.values()))
    return 0


def cmd_tool(a: argparse.Namespace, prog: str) -> int:
    sess = Session.load(Path(a.run).resolve(), prog)
    ph = sess.s["phase"]
    if ph != "build":
        raise SessionError({"plan": "no plan yet, so no round is running",
                            "review": f"round {sess.s['round']} has ended and waits for the critic's verdict",
                            "done": "the run is finished"}.get(ph, ph) + f". Next: {sess.next_hint()}")
    raw = sys.stdin.read() if a.args == "-" else a.args
    args, bad = {}, None
    if raw and raw.strip():
        try:
            args = json.loads(raw)
        except ValueError:
            bad = raw
    if a.code_file and bad is None:
        if not isinstance(args, dict):
            raise SessionError("--code-file needs the JSON arguments to be an object")
        args["code"] = Path(a.code_file).read_text(encoding="utf-8")
    limit = sess.s["config"]["max_react_steps"] or STEP_SAFETY_CAP  # 0 = no limit (a safety ceiling only)
    if sess.s["steps_used"] >= limit and a.name != "finish":
        print(f"ERROR: this round's budget of {limit} tool calls is used up; end the round now: {sess.finish_cmd()}")
        return 0
    bl = sess.client()
    ctx = sess.ctx(bl)
    ctx.step += 1
    sess.s["steps_used"] += 1
    building = bad is None and a.name not in NOT_BUILDING
    before = sess.retopo_size(bl) if building else None
    added = None
    if bad is not None:
        obs = Observation(f"ERROR: arguments were not valid JSON: {bad[:300]}")
    else:
        try:
            obs = run_tool(ctx, a.name, args)
        except BridgeDown as e:
            sess.s["step"] = ctx.step
            sess.save()
            sess.trace.log("error", round=sess.s["round"], error=str(e))
            raise SessionError(f"{e}. Relaunch it from the autosave: {sess.cmd('revive')}", 1) from e
        after = sess.retopo_size(bl) if before is not None else None
        if after is not None:
            added = (after[0] - before[0], after[1] - before[1])
            warn = sess.rule_check(a.name, *added)
            if warn:
                obs.text = f"{obs.text}\n\n{warn}"
            sess.s.setdefault("round_log", []).append(
                {"step": ctx.step, "tool": a.name, "faces": added[0], "verts": added[1],
                 "note": (a.note or "")[:120], "violation": bool(warn)})
    sess.s["step"] = ctx.step
    sess.trace.log("executor_step", step=ctx.step, model="session", thought=(a.note or "")[:2000], action=a.name,
                   args=args if bad is None else None, observation=obs.text[:3000], images=obs.images,
                   added=added)
    if a.name not in READ_ONLY_TOOLS:
        sess.autosave(bl)
    sess.save()
    if obs.done:
        print(sess.end_round(bl, obs.text))
        return 0
    print(obs.text)
    if obs.images:
        print("\n" + IMAGES.format(paths=_numbered(obs.images)))
    print("\n" + sess.budget_line())
    return 0


def cmd_verdict(a: argparse.Namespace, prog: str) -> int:
    sess = Session.load(Path(a.run).resolve(), prog)
    if sess.s["phase"] != "review":
        raise SessionError(f"no round is waiting for a verdict (phase {sess.s['phase']}). Next: {sess.next_hint()}")
    gate = sess.s.get("gate") or []
    if a.unavailable:  # no review possible: gate only, not passed
        v = Verdict(False, 0.0, f"critic unavailable this round: {a.unavailable}", [], "", gate)
    else:
        if not a.file:
            raise SessionError("pass the verdict JSON file (or `-` for stdin), or --unavailable REASON")
        text = sys.stdin.read() if a.file == "-" else Path(a.file).read_text(encoding="utf-8")
        r = _json_object(text, "verdict")
        if not isinstance(r, dict):
            raise SessionError("the verdict must be a JSON object (passed, score, summary, issues, next_focus)")
        v = Verdict.parse(r, gate)
    print(sess.apply_verdict(v))
    return 0


def cmd_critique_llm(a: argparse.Namespace, prog: str) -> int:
    sess = Session.load(Path(a.run).resolve(), prog)
    if sess.s["phase"] != "review":
        raise SessionError(f"no round is waiting for a verdict (phase {sess.s['phase']}). Next: {sess.next_hint()}")
    cfg = sess.cfg
    try:
        llm = OpenAICompatLLM(cfg.llm_base_url, cfg.llm_api_key, proxy=cfg.llm_proxy,
                              prompt_cache=cfg.prompt_cache)
    except LLMError as e:
        raise SessionError(f"critique-llm needs the LLM gateway ({e}); review it yourself and use verdict") from e
    try:
        v = Critic(cfg, llm).review(sess.plan(), sess.s["renders"], sess.s["stats"], sess.s["high_open_chains"],
                                    sess.build_log(), sess.process_failures())
    except Exception as e:  # the round stays open: the agent can still review it
        rdir = sess.run / f"round{sess.s['round']:02d}"
        raise SessionError(f"the gateway critic failed ({type(e).__name__}: {str(e)[:400]}). The round still waits "
                           f"for a review: do it as described in {rdir / 'critic_prompt.md'} and record it with "
                           f"{sess.cmd('verdict', '<file>')}, or record a gate-only verdict (not passed) with "
                           f"{sess.cmd('verdict', '--unavailable', _q('<reason>'))}", 1) from e
    print(sess.apply_verdict(v))
    return 0


def cmd_status(a: argparse.Namespace, prog: str) -> int:
    sess = Session.load(Path(a.run).resolve(), prog)
    s, c = sess.s, sess.s["config"]
    if a.json:
        print(json.dumps(s, indent=1, ensure_ascii=False))
        return 0
    pong = BlenderClient(sess.cfg).ping()
    alive = pong is not None and (not s.get("token") or pong.get("token") == s["token"])
    notes = sess.plan().notes if s["phase"] != "plan" else {}
    v = s.get("verdict") or {}
    print("\n".join([
        f"run: {sess.run}",
        f"phase: {s['phase']} · round {s['round']}/{c['max_rounds']} · {s['steps_used']}/"
        f"{c['max_react_steps'] or 'no limit'} tool calls this round · {s['step']} in total",
        f"blender: {'alive' if alive else 'NOT answering (revive)'} on port {s['port']}",
        f"plan: {len(notes.get('build_steps') or [])} build steps, symmetry {notes.get('symmetry')}, "
        f"{len(s.get('plan_images') or [])} overlay(s)" if s["phase"] != "plan" else "plan: not set",
        f"last verdict: score {v.get('score')}, passed {v.get('passed')}, gate failures {v.get('gate_failures')}"
        if v else "last verdict: none",
        f"accepted: {s.get('accepted')}",
        f"next: {sess.next_hint()}",
    ]))
    return 0


def cmd_export(a: argparse.Namespace, prog: str) -> int:
    sess = Session.load(Path(a.run).resolve(), prog)
    out = sess.run / "retopo.obj"
    output = stats = error = None
    bl = None
    try:
        bl = sess.client()
        bl.call("export_mesh", obj=RETOPO, path=str(out))
        output = str(out)
        stats = bl.call("mesh_stats", obj=RETOPO, reference=HIGH)
    except (SessionError, BlenderError, OSError, ValueError) as e:
        auto = sess.run / AUTOSAVE
        if output is None and auto.is_file():
            shutil.copy2(auto, out)
            output, error = str(out), f"exported the last autosave instead (Blender: {e})"
        elif output is None:
            error = f"export failed: {e}"
    s = sess.s
    result = {"output": output, "rounds": s["round"], "accepted": bool(s.get("accepted")), "score": s.get("score"),
              "error": error, "stats": stats}
    (sess.run / "result.json").write_text(json.dumps(result, indent=2), encoding="utf-8")
    sess.trace.log("done", **result)
    s["exported"] = True
    sess.save()
    print(json.dumps(result, indent=2))
    if not a.keep_blender:
        print(sess.stop(bl))
    return 0 if output else 1


def cmd_revive(a: argparse.Namespace, prog: str) -> int:
    sess = Session.load(Path(a.run).resolve(), prog)
    try:
        sess.client()
        print(f"this session's Blender is alive on port {sess.s['port']}; nothing to do")
        return 0
    except SessionError:
        pass
    if _port_in_use(sess.s["port"]):
        sess.s["port"] = _free_port()
    bl = sess.launch(ui=a.ui)
    auto = sess.run / AUTOSAVE
    has_mesh = auto.is_file() and any(line.startswith("v ") for line in auto.open(encoding="utf-8", errors="ignore"))
    try:
        loaded = sess.load_scene(bl, auto if has_mesh else None)
    except BaseException:
        bl.stop_detached(sess.s.get("pid"))
        raise
    sess.save()
    sess.trace.log("revived", port=sess.s["port"], pid=sess.s.get("pid"), restored=bool(loaded))
    print("\n".join([
        f"relaunched Blender (pid {sess.s.get('pid')}, port {sess.s['port']}); retopo restored from "
        + (f"{auto} ({loaded['faces']} faces)" if loaded else "nothing (no autosave yet): it is empty"),
        "checkpoints made before (round tags and your own) are gone; the per-round meshes are in round<NN>/retopo.obj.",
        f"phase: {sess.s['phase']}. Next: {sess.next_hint()}",
    ]))
    return 0


def cmd_stop(a: argparse.Namespace, prog: str) -> int:
    sess = Session.load(Path(a.run).resolve(), prog)
    print(sess.stop())
    return 0


# --------------------------------------------------------------------------- #
# Helpers
# --------------------------------------------------------------------------- #

def _q(p: object) -> str:
    return shlex.quote(str(p))


def _numbered(paths: list[str]) -> str:
    return "\n".join(f"{i}. {p}" for i, p in enumerate(paths, 1))


def _json_object(text: str, what: str):
    try:
        return json.loads(text)
    except ValueError:
        try:
            return parse_json(text)  # fenced / surrounded by prose
        except ValueError as e:
            raise SessionError(f"the {what} is not valid JSON: {e}") from e


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _port_in_use(port: int) -> bool:
    with socket.socket() as s:
        return s.connect_ex(("127.0.0.1", port)) == 0


def _schema_type(s: dict) -> str:
    if "enum" in s:
        return "|".join(map(str, s["enum"]))
    if "anyOf" in s:
        return " | ".join(_schema_type(x) for x in s["anyOf"])
    t = s.get("type")
    if t == "array":
        items = s.get("items", {})
        if items.get("type") in ("number", "integer") and items.get("maxItems") is None and s.get("maxItems"):
            n = s["maxItems"]
            return "[" + ", ".join("xyz"[:n] if n <= 3 and items.get("type") == "number" else "ij"[:n]) + "]"
        inner = _schema_type(items)
        if s.get("maxItems") and s.get("maxItems") == s.get("minItems"):
            return "[" + ", ".join([inner] * s["maxItems"]) + "]"
        return f"[{inner}, ...]"
    return {"integer": "int", "number": "number", "string": "str", "boolean": "bool"}.get(t, str(t))


def _tool_doc(t: Tool) -> str:
    sig = ", ".join(p if p in t.required else f"{p}?" for p in t.params)
    lines = [f"{t.name}({sig})", f"    {t.description}"]
    lines += [f"    - {p}: {_schema_type(s)}" + (f" — {s['description']}" if s.get("description") else "")
              for p, s in t.params.items()]
    if t.name == "finish":
        lines.append("    (ends the round: stats, renders, checkpoint and the critic prompt)")
    return "\n".join(lines)


@contextlib.contextmanager
def _locked(run: Path):
    """One command at a time per run (session.json and the bridge are shared state)."""
    try:
        import fcntl
    except ImportError:  # Windows: no lock (run the commands one after another)
        yield
        return
    run.mkdir(parents=True, exist_ok=True)
    with open(run / ".session.lock", "w") as f:
        fcntl.flock(f, fcntl.LOCK_EX)
        yield


def _parser(prog: str) -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(prog=prog, description="hand-built quad retopology, one step per command: "
                                 "the coding agent plays planner, executor and critic.")
    sub = ap.add_subparsers(dest="cmd", required=True)

    def add(name: str, fn, help: str) -> argparse.ArgumentParser:
        p = sub.add_parser(name, help=help, description=help)
        p.add_argument("--run", required=True, help="the run directory (holds session.json)")
        p.set_defaults(func=fn)
        return p

    def nonneg_int(s: str) -> int:
        v = int(s)
        if v < 0:
            raise argparse.ArgumentTypeError("must be >= 0")
        return v

    def pos_int(s: str) -> int:
        v = int(s)
        if v <= 0:
            raise argparse.ArgumentTypeError("must be > 0")
        return v

    p = add("start", cmd_start, "launch a detached Blender bridge and load the high poly")
    p.add_argument("mesh", help="high-poly mesh (.obj/.fbx/.glb/.gltf/.ply/.stl)")
    p.add_argument("--faces", type=pos_int, help="target quad count (default 3000)")
    p.add_argument("--rounds", type=pos_int, help="max build + critique rounds (default 25)")
    p.add_argument("--steps", type=nonneg_int, help="max tool calls per round (default 0 = no limit)")
    p.add_argument("--views", help="comma-separated views (default front,left,three_quarter; valid: "
                                   + ", ".join(VIEWS) + ")")
    p.add_argument("--resume", help="continue from an earlier retopo mesh (e.g. runs/x/retopo.obj)")
    p.add_argument("--focus", help="extra instruction for the first round (what to build first)")
    p.add_argument("--port", type=pos_int, help="bridge port (default: a free one)")
    p.add_argument("--ui", action="store_true", help="Blender with its UI, to watch the build")
    p.add_argument("--attach", action="store_true",
                   help="reuse the bridge already running on --port (resets its scene)")
    p.add_argument("--idle-timeout", type=float, default=IDLE_TIMEOUT_S,
                   help=f"Blender exits after this many idle seconds (default {IDLE_TIMEOUT_S}; 0 = never)")

    p = add("plan-render", cmd_plan_render, "render the high poly for planning (+ gateway edge-flow overlays)")
    p.add_argument("--overlay", choices=["auto", "gateway", "none"], default="auto",
                   help="who draws the edge-flow overlays here: the gateway image model "
                        "(gateway: required; auto, the default: when a gateway is configured), or none (you add "
                        "your own with plan-overlay, e.g. Codex image_gen, or plan without)")
    p = add("plan-overlay", cmd_plan_overlay, "register an edge-flow overlay drawn on a view's render by "
            "your own image generator (a flow reference: kept as it is)")
    p.add_argument("--view", required=True, help="which view's render the overlay was drawn on")
    p.add_argument("image", nargs="?", help="the generated image (.png / .jpg / .webp, any size)")
    p.add_argument("--remove", action="store_true", help="drop this view's overlay instead")
    p = add("plan-set", cmd_plan_set, "register the plan JSON (starts round 1)")
    p.add_argument("file", help="plan JSON file, or - for stdin")
    add("plan-auto", cmd_plan_auto, "let the gateway planner model write the plan (starts round 1)")
    p = add("plan-reuse", cmd_plan_reuse, "reuse an earlier run's plan/ directory (starts round 1)")
    p.add_argument("dir", help="an earlier run's plan/ directory (plan.json + renders + overlays)")
    p = add("brief", cmd_brief, "print the executor's instructions and this round's task")
    p.add_argument("--task-only", action="store_true", help="only this round's task")
    p = sub.add_parser("tools", help="list the executor's tools and their parameters")
    p.add_argument("--run", help="ignored (accepted for symmetry with the other commands)")
    p.add_argument("--json", action="store_true", help="the JSON-Schema function definitions instead")
    p.set_defaults(func=cmd_tools)
    p = add("tool", cmd_tool, "run one executor tool call (`finish` ends the round)")
    p.add_argument("name", help="tool name (see `tools`)")
    p.add_argument("args", nargs="?", default="{}", help="JSON object of arguments, or - for stdin (default {})")
    p.add_argument("--note", help="your one-line reasoning for this step (logged to trace.jsonl)")
    p.add_argument("--code-file", help="run_python: read `code` from this file")
    p = add("verdict", cmd_verdict, "record the critic's JSON verdict for the round that just ended")
    p.add_argument("file", nargs="?", help="verdict JSON file, or - for stdin")
    p.add_argument("--unavailable", metavar="REASON", help="no review possible: gate-only verdict (not passed)")
    add("critique-llm", cmd_critique_llm, "let the gateway critic model review the round that just ended")
    p = add("status", cmd_status, "where the run stands and what to do next")
    p.add_argument("--json", action="store_true", help="the raw session state")
    p = add("export", cmd_export, "export retopo.obj + result.json, then stop Blender")
    p.add_argument("--keep-blender", action="store_true", help="leave Blender running")
    p = add("revive", cmd_revive, "relaunch a lost Blender and restore the retopo from the autosave")
    p.add_argument("--ui", action="store_true", help="Blender with its UI")
    add("stop", cmd_stop, "stop this session's Blender (the session can be revived later)")
    return ap


def main(argv: list[str] | None = None, prog: str | None = None) -> None:
    prog = prog or "rt"
    a = _parser(prog).parse_args(argv)
    logging.basicConfig(level=logging.WARNING, format="%(message)s", stream=sys.stderr)
    try:
        if a.cmd == "tools":
            code = a.func(a, prog)
        else:
            with _locked(Path(a.run).resolve()):
                code = a.func(a, prog)
    except SessionError as e:
        print(f"ERROR: {e}", file=sys.stderr)
        sys.exit(e.code)
    except BlenderError as e:
        print(f"ERROR in Blender: {e.error.strip().splitlines()[-1] if e.error.strip() else e}\n{e.stdout}",
              file=sys.stderr)
        sys.exit(1)
    except (OSError, ConnectionError) as e:
        print(f"ERROR: {type(e).__name__}: {e}", file=sys.stderr)
        sys.exit(1)
    sys.exit(code)


if __name__ == "__main__":
    main()
