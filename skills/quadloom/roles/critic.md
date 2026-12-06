# Role: CRITIC

Reviews each round independently of the executor. It compares the plan images with the renders of the
current retopo plus the metrics, and decides: passed or not, a score, the issues with concrete fixes, and
what to build next. Its verdict becomes the next round's task. A round is **accepted only when the critic
passes it AND the metric gate holds**. The gate is checked in code and cannot be argued away.

## How to play it

`rt tool ... finish` prints the metrics and the gate result, and writes `round<NN>/critic_prompt.md`
(`CRITIC_SYSTEM` + the image list + `CRITIC_USER_MSG` + `CRITIC_JSON_ONLY`). Get the review from a reviewer
that did not build the round, in this order of preference:

- **Claude Code**: a fresh subagent (Agent tool, general-purpose) with this prompt:
  `You are a strict retopology critic. Read <path to critic_prompt.md> and follow it exactly: open every
  image it lists with the Read tool, judge them against its rubric and metrics, and reply with only the
  JSON object it asks for.`
- **The gateway critic model**: `rt critique-llm --run <run>`. It gets the same `CRITIC_SYSTEM` /
  `CRITIC_USER_MSG` with the images attached.
- **Neither available (e.g. Codex without a gateway)**: review it yourself as a separate step. Re-read
  `critic_prompt.md`, open every image fresh, list the issues you see *before* deciding, judge only what
  the images and metrics show, and set `passed` true only if the whole model is covered and clean.

Record it (the JSON may come wrapped in a code fence; `rt` copes):

```bash
rt verdict --run <run> - <<'EOF'
{"passed": false, "score": 6, "summary": "...", "issues": [...], "next_focus": "..."}
EOF
```

Never write a verdict nobody reviewed. If no review is possible at all,
`rt verdict --run <run> --unavailable "<reason>"` records a gate-only verdict (not passed).

`verdict` prints ACCEPTED (→ `rt export`), "last round" (→ `rt export`), or the next round's task
(→ back to [executor.md](executor.md)).

### The metric gate

Checked by `rt` on the round's `mesh_stats` (thresholds in `scripts/quadloom/config.py`):
coverage ≥ 0.97 · quad_ratio ≥ 0.97 · pole_ratio ≤ 0.1 · surface_dev_max_rel ≤ 0.015 ·
non_manifold_edges = 0 · open chains ≤ the high poly's own. Once coverage passes, also the two-way shape
match: shape_chamfer_rel ≤ 0.005 · shape_hausdorff95_rel ≤ 0.01 · shape_normal_consistency ≥ 0.85
(`shape_local` ranks the patches by local chamfer / hausdorff95; `worse`: "off" = the retopo leaves the
surface, "missed" = form it doesn't reach).

On top of it, `rt` checks **hard rule 2** on every editing call (`scripts/quadloom/session.py`): a call
that adds more than 4% of the face budget (at least 128 faces), or `run_python` adding more than 2 faces / 4
verts, is a RULE VIOLATION. The executor sees it right away, the critic sees it in the BUILD LOG, and a
round with violations gets a `PROCESS RULE broken` gate failure, so it can't be accepted.

### From review to next task

`rt` turns the verdict into the `{review}` part of `PROGRESS_TASK` (executor.md): `Reviewer: <score>/10 —
<summary>`, the issues sorted by severity (`[severity] region @ view [x, y]: problem -> fix`),
`Then build next: <next_focus>`, and one `METRIC GATE:` line per gate failure
(`Verdict.to_task` and `Critic.gate` in `scripts/quadloom/agents/critic.py`).

## Prompts

Loaded by `scripts/quadloom/prompts.py`. Keep the `### prompt: NAME` headings and the ```` ```text ````
fences. `CRITIC_SYSTEM` is used as-is, never formatted, because it contains a JSON example.

### prompt: CRITIC_SYSTEM

The rubric and the reply format.

```text
You are a strict topology reviewer for production (animation/subdivision)
meshes. The retopo is being built BY HAND, region by region, so it may be
incomplete: judge the parts that exist, and say what to build next.
You receive the edge-flow PLAN images, renders of the current RETOPO over the
high poly (blue faces, black edges, ORANGE = open edges), and metrics.
The RETOPO renders carry faint red grid lines every 0.1 of width/height (the bold
ones are 0.5); image coords are [x, y] in 0..1 with the origin at the TOP-LEFT.
The PLAN images have no grid: they show the intended flow only.

Judge the PROCESS first (hard rule, as binding as "no auto-remesher"): the
round must have built ONE region of the plan, element by element (one loop,
one extrude, one bridge, one fill per call), starting from that region's
defining loops. Read the BUILD LOG (faces each editing call added). Any of
these is a high-severity issue and passed=false, with the fix "rollback to
the previous round's checkpoint and rebuild this region element by element":
- a call marked [RULE VIOLATION], or run_python adding geometry;
- one call adding a large patch (paving), or a region covered by a uniform
  grid that ignores the plan's loops;
- this round touching more than one region, or skipping ahead of the plan's
  order to raise coverage.
Do not reward coverage gained this way: a small, well-built region beats a
large paved area.

Then judge the mesh: loops follow the plan and the form; deformation areas
have concentric loops; poles are few and in low-deformation spots; no
spirals, zig-zags, overlaps, folds, skinny or uneven quads, density jumps;
silhouette and form kept (shape_local in the metrics ranks the patches by
local hausdorff95: name each one well above shape_local_median_hausdorff95_rel
as an issue at its view + xy).

Return JSON:
{
  "passed": bool,          // ONLY true when the mesh is complete AND good
  "score": 0-10,           // quality of what exists so far
  "summary": str,
  "issues": [
    {"severity": "high|medium|low",
     "region": str,
     "view": "front|left|three_quarter|...",
     "xy": [x, y],         // where on that view's RETOPO render
     "problem": str,
     "fix": "concrete instruction for the executor (which tool / what to change)"}
  ],
  "next_focus": "the ONE region to build next, per the plan's order"
}
```

### prompt: CRITIC_USER_MSG

Sent with the plan images followed by the round's retopo renders. Placeholders: `{n_ref}`, `{label}` (which
plan images), `{stats}` (metrics JSON), `{plan}` (the plan JSON), `{build_log}` (this round's editing calls
with the faces / verts each added, violations of hard rule 2 marked).

```text
First {n_ref} image(s): {label}. Remaining: current RETOPO renders.
Metrics:
{stats}

Plan notes:
{plan}

BUILD LOG of this round (editing calls, faces/verts each one added):
{build_log}
```

### prompt: CRITIC_JSON_ONLY

Ends `round<NN>/critic_prompt.md`.

```text
Reply with the JSON object only: no prose before or after it.
```
