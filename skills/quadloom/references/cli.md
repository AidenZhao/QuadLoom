# `rt` reference

`rt` = `python3 "<skill dir>/scripts/rt.py"` (the program is `scripts/quadloom/session.py`; the prompts it prints
come from `roles/*.md`). State lives in `<run>/session.json`; one command runs at a
time per run (a file lock serializes parallel calls).

Exit codes: `0` ok — including `ERROR ...` tool observations, which are feedback for the executor; `1` Blender
or export failure; `2` usage error or a command that doesn't fit the run's phase (the message says what to do).

## Phases

| Phase | Entered by | Allowed next |
|---|---|---|
| `plan` | `start` | `plan-render`, optional `plan-overlay`s, then `plan-set` / `plan-auto`; or `plan-reuse` |
| `build` | `plan-set` / `plan-auto` / `plan-reuse` (round 1), `verdict` (round N+1) | `tool ...`; `tool finish` ends the round |
| `review` | `tool finish` | `verdict FILE` / `verdict --unavailable R` / `critique-llm` |
| `done` | an accepting verdict, or the last round's verdict | `export` |

`status`, `brief`, `export`, `stop` and `revive` work in any phase.

## Commands

| Command | What it does |
|---|---|
| `start MESH --run DIR` | Launches a detached Blender bridge (free port; exits by itself after `--idle-timeout` s idle, default 7200), resets its scene, imports the high poly (`HighPoly`), creates or `--resume`s the retopo (`Retopo`), computes target edge length = √(area / faces) and the mirror plane. Flags: `--faces --rounds --steps --views --resume --focus --port --ui --attach --idle-timeout`. Refuses a DIR that already holds a session. |
| `plan-render [--overlay auto\|gateway\|none]` | Renders `plan/high_<view>.png` (no grid), and `plan/overlay_prompt_<view>.txt` (`PLANNER_IMAGE_PROMPT` + `OVERLAY_EDIT`). `auto` (default) / `gateway`: the gateway image model draws the overlays; `none`: no overlays here. Writes `plan/planner_prompt.md`; prints how to add the missing overlays yourself, or the planner prompt when every view has one. |
| `plan-overlay --view V IMAGE` / `--view V --remove` | Registers an overlay that the agent's own image generator (Codex `image_gen`) drew on `plan/high_<V>.png`: copied as is to `plan/plan_<V>.<ext>` (`.png .jpg .jpeg .webp`; no re-framing, no grid: overlays are a flow reference, never a coordinate source), added to the plan images and the planner prompt. Plan phase only; needs no Blender. |
| `plan-set FILE\|-` | Registers the plan JSON (tolerates code fences / surrounding prose) as `plan/plan.json`. In the plan phase it starts round 1 and prints the executor brief; later it only replaces the notes. `symmetry: "x"` makes the run build the +X half (`half = "+X"` in the metrics). |
| `plan-auto` | The gateway planner model writes the plan from the plan renders and overlays (`PLANNER_NOTES_SYSTEM`). |
| `plan-reuse DIR` | Copies an earlier run's `plan/` (plan.json, `high_<view>.png`, `plan_<view>.*`) into this run and starts round 1. |
| `brief [--task-only]` | Executor instructions (`EXECUTOR_PREAMBLE` + `EXECUTOR_SYSTEM`) + plan + plan images + this round's task + budget. |
| `tools [--json]` | All 24 executor tools with parameters (`--json`: the function-calling schemas). |
| `tool NAME [JSON\|-] [--note T] [--code-file F]` | One tool call through the tool layer (`tools.run_tool`). Prints the observation, image paths to open, and the step budget. Every call counts toward the round's budget (`--steps`), bad ones too. After every editing tool the retopo is exported to `autosave.obj`. `finish` ends the round (below). |
| `verdict FILE\|-` | Records the critic's JSON (`passed, score, summary, issues[], next_focus`), applies the metric gate, writes `round<NN>/verdict.json`. Prints ACCEPTED, "last round", or the next round's task. `--unavailable REASON`: gate-only verdict, not passed. |
| `critique-llm` | The gateway critic model reviews the round (`CRITIC_SYSTEM` + `CRITIC_USER_MSG`, images attached). On failure the round stays in review. |
| `status [--json]` | Phase, round, budget, Blender alive?, plan, last verdict, next step. |
| `export [--keep-blender]` | Exports `retopo.obj`, writes `result.json` (`output, rounds, accepted, score, error, stats`), stops Blender. Falls back to `autosave.obj` when Blender is gone. Exit 1 if nothing could be exported. |
| `revive [--ui]` | Relaunches a lost Blender (crash, idle timeout, reboot), reloads the high poly and the autosave; phase, round and budget are kept. In-Blender checkpoints are lost. |
| `stop` | Stops this session's Blender (an `--attach`ed bridge is left running). |

## What `tool finish` does

1. `mesh_stats(Retopo, reference=HighPoly, half)` → the round's metrics.
2. Renders `round<NN>/retopo_<view>.jpg` (high poly gray, retopo blue, open edges orange, red grid).
3. Checkpoint `round<N>`; exports `round<NN>/retopo.obj` and the autosave.
4. Metric gate (thresholds from `scripts/quadloom/config.py`): coverage ≥ 0.97 · quad_ratio ≥ 0.97 · pole_ratio ≤ 0.1 ·
   surface_dev_max_rel ≤ 0.015 · non_manifold_edges = 0 · open chains ≤ the high poly's own · and, once
   coverage passes, shape_chamfer_rel ≤ 0.005 · shape_hausdorff95_rel ≤ 0.01 · shape_normal_consistency ≥ 0.85. Plus a
   `PROCESS RULE broken` failure when any editing call this round broke hard rule 2 (`tool` measures the faces /
   verts each editing call adds: more than 4% of the face budget, min 128 faces, or `run_python` adding more than
   2 faces / 4 verts, is a RULE VIOLATION, printed with that call's output).
5. Writes `round<NN>/critic_prompt.md`: `CRITIC_SYSTEM`, the image list (plan images first, then this round's
   renders), `CRITIC_USER_MSG` (metrics, plan notes, the round's build log), `CRITIC_JSON_ONLY`.

## Round tasks

Round 1: `FIRST_TASK`, or `RESUME_TASK` with `--resume`, plus `FOCUS_SUFFIX` with `--focus`. Rounds 2+:
`PROGRESS_TASK`: the last 6 round summaries, the current metrics, then the review: score + summary, issues sorted by severity
(`[severity] region @ view [x, y]: problem -> fix`), "Then build next: next_focus", and one line per gate failure.

## Run directory

```
<run>/
├── session.json            state (don't edit)
├── trace.jsonl             events: loaded, plan, overlay, executor_step, round_end, round, revived, done
├── plan/                   high_<view>.png (renders, no grid), overlay_prompt_<view>.txt, plan_<view>.* (overlays,
│                           as drawn), plan.json, planner_prompt.md
├── steps/step<NNN>_<view>.jpg   renders from the `render` tool (red grid: the coordinate source for view+xy)
├── round<NN>/              retopo_<view>.jpg, retopo.obj, critic_prompt.md, verdict.json
├── autosave.obj            retopo after the latest editing tool call
├── retopo.obj, result.json after `export`
```

## Where things live

| What | File |
|---|---|
| Role guidance + every prompt template | `roles/planner.md`, `roles/executor.md`, `roles/critic.md`, `roles/common.md` |
| Prompt loader (`### prompt: NAME` + ```` ```text ```` block → constant `NAME`) | `scripts/quadloom/prompts.py` |
| Commands, phases, state, round tasks | `scripts/quadloom/session.py` |
| Tool names, descriptions, parameter schemas | `scripts/quadloom/tools.py` |
| Plan images / plan.json, review → task, metric gate | `scripts/quadloom/agents/planner.py`, `agents/critic.py` |
| Gate thresholds, gateway models, Blender path | `scripts/quadloom/config.py` (env / `.env` next to SKILL.md) |
| Blender bridge and the geometry ops | `scripts/quadloom/blender/bridge_server.py`, `blender/retopo_ops.py` |
| Gateway client (overlays, `plan-auto`, `critique-llm`) | `scripts/quadloom/llm.py` |

## Security

The bridge has no authentication: any local process that can reach its port can run Python inside Blender.
It listens on 127.0.0.1 only. `run_python` executes the code you write with the user's permissions. The
gateway variables (`RETOPO_LLM_*`) are stripped from Blender's environment. `--attach` wipes the scene of the
Blender it attaches to.
