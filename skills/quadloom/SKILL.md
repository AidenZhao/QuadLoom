---
name: quadloom
description: Hand-build a quad retopology of a high-poly mesh in Blender - plan the edge flow, build it region by region with bmesh tools (never an auto-remesher), review every round with an independent critic plus a metric gate that also checks the two-way shape match to the high poly (Chamfer / Hausdorff95, with the worst local patches pointed out), export. Self-contained (code, tools and every role prompt ship in the skill). Use when the user asks to retopologize / 重拓扑 / make clean quad topology for a sculpt, scan or AI-generated mesh (.obj .fbx .glb .gltf .ply .stl).
---

# QuadLoom: hand-built quad retopology

Shape fidelity is part of every review: `get_stats` reports the two-way shape match (`shape_chamfer_rel`,
`shape_hausdorff95_rel`, `shape_normal_consistency`) and `shape_local`, the patches with the worst local
chamfer / hausdorff95 (each with a `view` + `xy` to find it on a render); the `shape_check` tool measures one
spot densely; the metric gate fails a round whose shape drifts from the high poly once coverage passes.

You run a three-role loop yourself. The `rt` CLI keeps the loop's state (Blender, plan, round, step budget,
task, progress) between commands, so each step is one shell command:

```
start → plan (PLANNER) → [ build one region (EXECUTOR) → finish → review (CRITIC) → verdict ] × N → export
```

Everything ships in this skill folder; nothing else needs to be installed besides Python and Blender:

| Path | What |
|---|---|
| [roles/planner.md](roles/planner.md) | how to plan (overlays, plan JSON) + the planner prompts |
| [roles/executor.md](roles/executor.md) | how to build a round + the executor brief and round-task prompts |
| [roles/critic.md](roles/critic.md) | how to get an independent review, the metric gate + the critic prompts |
| [roles/common.md](roles/common.md) | image conventions shared by all roles |
| [references/cli.md](references/cli.md) | every `rt` command, phase, file and failure mode |
| `scripts/rt.py`, `scripts/quadloom/` | the CLI, the build tools, the Blender bridge and ops |

The `### prompt: NAME` blocks in `roles/*.md` are the exact text `rt` loads, fills in and prints, and also what
the optional gateway models get. To change what a role is told, edit its block there; nothing else holds a copy.
**Read each role file's "How to play it" section before you play that role.** You don't need to read the prompt
blocks below it: `rt` prints them filled in.

## The command

`rt` below means `python3 "<this skill's directory>/scripts/rt.py"` (quote it: the path may contain spaces).
Every command except `start` and `tools` takes `--run <run dir>`. **Each command prints the exact next
commands with absolute paths. Copy them** instead of re-typing paths. `rt <command> --help` lists the flags.

Needs: Python ≥ 3.10 and Blender ≥ 3.6 (set `BLENDER_BIN` if it is not at the macOS default). The LLM gateway
is optional: it adds image-model plan overlays, `plan-auto` and a second-model critic. Configure it with the
`RETOPO_LLM_*` variables in the environment or in a `.env` file next to this SKILL.md.

Blender runs as a separate long-lived process reached over TCP on 127.0.0.1. If a sandbox blocks that (or
blocks launching Blender), run the `rt` commands with the sandbox relaxed / escalated permissions.
Most commands take seconds. `start`, `plan-render` (with gateway overlays) and `critique-llm` can take minutes,
so give them a long shell timeout (10 min).

## Hard rules

1. **No auto-retopology, ever**: no QuadriFlow, voxel/quad remesh, Instant Meshes, remesh/decimate modifiers,
   shrinkwrapping a remeshed copy — not through `run_python` either. Every quad comes from the build tools.
2. **Build like an artist: one region per round, one element per tool call.** Equal in weight to rule 1.
   - A round builds **one** region of the plan (one eye, the muzzle, one ear, the neck...), in the plan's
     order, then `finish`es. Never two regions in a round, never "the rest of the body".
   - Each editing call places **one** element: one ring / contour / loop / strip, one extrude of a few rows,
     one bridge, one fill. Look at the result before the next element.
   - Start every region from its defining loops and grow outward from them. Never lay a large patch or grid
     over the surface and fit it afterwards.
   - `run_python` is for inspection and small local fixes (a few vertices, an edge rotation). It never
     builds: no rings, bridges, caps or whole regions inside it, and no loops that place several elements.
   - Coverage is the finish line of the whole run, not the target of a round: don't race to cover area.
   A round that breaks this rule is a failed round: the critic fails it and the next round rolls it back.
3. **One tool call per command.** Read the output, and open every image file it lists, before the next.
4. **Don't touch the high poly** (`HighPoly`) and never edit `session.json` or the plan files by hand.
5. **Never write a verdict nobody reviewed.** `passed: true` only after a real review found the mesh complete
   and good, never to escape the loop. The metric gate is checked by `rt` and can't be argued away.
6. **Always finish with `rt export`**: when accepted, when rounds run out, and when you stop early or hit
   errors (it falls back to the autosave if Blender is gone).

## Workflow

1. **Start**
   ```bash
   rt start <mesh> --run runs/<name> [--faces 3000] [--rounds 25] [--steps 0] [--views front,left,three_quarter]
                                     [--resume <earlier retopo.obj>] [--focus "what to build first"] [--ui]
   ```
   Take the face budget / focus from the user's request; otherwise keep the defaults. `--ui` opens Blender's
   window so the user can watch. `--resume` continues an earlier retopo instead of starting empty.
2. **Plan**: you are the PLANNER. Follow [roles/planner.md](roles/planner.md):
   `rt plan-render`, optional overlays, then write the plan JSON → `rt plan-set`. The overlays are a flow
   reference only; coordinates are only ever read off `render` images (see [roles/common.md](roles/common.md)).
3. **Build one region** (hard rule 2): you are the EXECUTOR. Follow [roles/executor.md](roles/executor.md):
   `rt tool ...` calls, one element each, ending with `rt tool ... finish` once that region is done.
4. **Review**: the CRITIC, independent of the executor. Follow [roles/critic.md](roles/critic.md):
   get the review → `rt verdict`. Not accepted → back to step 3 with the task it prints.
5. **Export** when `verdict` says ACCEPTED or the rounds are used up (or the user stops):
   ```bash
   rt export --run <run>             # retopo.obj + result.json, then stops Blender
   ```
   Report to the user: the output path, rounds used, accepted or not, score, key metrics (faces, coverage, shape_chamfer_rel /
   shape_hausdorff95_rel, quad_ratio, pole_ratio, open chains), and the last round's renders (`round<NN>/retopo_*.jpg`).

## When things go wrong

| Symptom | Do |
|---|---|
| Lost track (context reset, new session) | `rt status --run <run>`, then `rt brief --run <run>` |
| "bridge is not answering" | `rt revive --run <run>`: new Blender, retopo restored from the autosave (checkpoints are lost) |
| "budget ... used up" | end the round with `finish`; the critic decides what is next |
| A region keeps failing | `rollback` to the last good checkpoint, or `delete_region` and rebuild it differently |
| `critique-llm` fails (gateway down / budget) | the round stays open: use a subagent or self-review, then `verdict` |
| An overlay shows the wrong thing (no strokes, another object) | regenerate it once; else `plan-overlay --view <view> --remove` |
| Port already in use / Blender not found | `start --port <free port>`; set `BLENDER_BIN` |
| "cannot load the role prompts" | a `roles/*.md` edit broke a `### prompt:` block; the message names the file |

Keep the user posted with one line per round (region built, coverage, verdict). Runs are long: tens of
tool calls per round, several rounds for an organic model.
