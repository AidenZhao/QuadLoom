# Role: PLANNER

Turns renders of the high poly into an edge-flow plan: which loops define the form, where the poles go, how
dense each region is, and the ordered build steps the executor follows round by round. Played once, before
round 1 — by you, or by the gateway planner model (`rt plan-auto`), with the same prompt either way.

## How to play it

```bash
rt plan-render --run <run> [--overlay auto|gateway|none]   # renders + per-view overlay prompts
```

**Edge-flow overlays**: an image model draws the loop plan (rings, contours, poles, density) on each view's
render. They are optional, but they guide planning, building and review. They are a **flow reference
only, never a source of coordinates**: they are kept as the image model drew them (a slightly zoomed or
shifted result is fine) and get no grid. The executor finds positions later, on its own renders.
Who draws them:

- **Codex: you, with the built-in `image_gen` tool** (the `imagegen` skill's default mode; no API key).
  Run `plan-render --overlay none`, then for each view it lists, one view at a time:
  1. `view_image` the render `plan/high_<view>.png` so it is the edit target;
  2. `image_gen`: edit that image with the text of `plan/overlay_prompt_<view>.txt`, verbatim, as the prompt
     (that file is `PLANNER_IMAGE_PROMPT` + `OVERLAY_EDIT` below, filled in);
  3. `rt plan-overlay --run <run> --view <view> <generated image>`. Codex saves the image under
     `$CODEX_HOME/generated_images/<thread>/` (default `~/.codex`; newest file:
     `ls -t ~/.codex/generated_images/*/*.png | head -1`). `rt` copies it into the run as is.
  4. If the result doesn't show this model with plan strokes on it (another object, no strokes, heavy
     restyling), regenerate once; still unusable → `rt plan-overlay --run <run> --view <view> --remove`.
  Don't fall back to the imagegen skill's CLI mode (it needs `OPENAI_API_KEY`) unless the user asks.
- **A configured LLM gateway** (any agent): the default `--overlay auto` lets the gateway image model draw
  them from `PLANNER_IMAGE_PROMPT`.
- **Neither** (e.g. Claude Code without a gateway): skip them and plan from the renders.

Then follow `plan/planner_prompt.md` (`plan-render` / `plan-overlay` keep it up to date; it is
`PLANNER_NOTES_SYSTEM` + the image list + `PLANNER_NOTES_USER_MSG` + `PLAN_SUBMIT`). Open every image it
lists, write the plan JSON in its format to a file and register it with `rt plan-set --run <run> <file>`.
Alternatives: `rt plan-auto` (the gateway planner model writes it) or `rt plan-reuse <earlier run>/plan`.

What makes a good plan:
- Defining loops of the key features first (eye/mouth rings, limb/torso contours), then grow, bridge, fill.
- Steps small enough for hard rule 2 (SKILL.md): one element of one region each; the executor builds one
  region per round.
- Vertex counts that will bridge (equal) and fill (even; multiples of 4 keep options open).
- `symmetry: "x"` for mirror-symmetric models: only the +X half is built, and it is mirrored at the end.
- Say where each loop goes in words, by landmarks ("around the left eye socket", "neck, just below the jaw"),
  never as image coordinates: the executor locates it on its own renders.

`plan-set` starts round 1 and prints the executor brief. Continue with [executor.md](executor.md).

## Prompts

`rt` loads the blocks below at startup (`scripts/quadloom/prompts.py`) and fills `{placeholders}` with
`str.format`. Edit them here to change what the planner is told. The blocks are exact text: keep the
`### prompt: NAME` headings and the ```` ```text ```` fences. `PLANNER_NOTES_SYSTEM` is used as-is, never
formatted, because it contains a JSON example; the others must not contain braces other than their placeholders.

### prompt: PLANNER_IMAGE_PROMPT

For the image model that draws an overlay on one view's render. Placeholders: `{view}`, `{target_faces}`.

```text
You are a senior 3D topology artist. The image is a gray render of a high-poly
sculpt ({view} view). Draw a RETOPOLOGY FLOW PLAN directly on top of it:
- Thick colored strokes for the main edge loops (e.g. concentric loops around
  eyes and mouth, loops around shoulders/elbows/knees/joints, along muscle
  flow, around holes and borders, rings around tube-like parts).
- Mark pole locations (where 3 or 5 edges meet) with small red dots.
- Show density by how closely the loops are spaced. At most a few short
  grid ticks in one or two flat areas; never cover the model with a grid.
- Keep the original silhouette, framing and camera EXACTLY unchanged (same
  size and position); only overlay lines.
Target budget: about {target_faces} quads for the whole model.
```

### prompt: OVERLAY_EDIT

Appended to `PLANNER_IMAGE_PROMPT` in `plan/overlay_prompt_<view>.txt`, for an image generator you run yourself
(e.g. Codex `image_gen`). Generic edit models need the invariants spelled out.

```text
This is an EDIT of the attached render, not a new picture: return the same image with only the plan strokes
and dots drawn on top. Keep the square canvas, and the model's size, position and shading and the plain
background exactly as they are: no cropping, zooming, panning, re-rendering or restyling. No text or labels.
```

### prompt: PLANNER_NOTES_SYSTEM

The planner's instructions and the plan JSON format (start of `plan/planner_prompt.md`; the gateway planner's
system prompt).

```text
You are a senior topology artist planning a MANUAL retopology that will be
built step by step (no auto-remesher): key loops first, then extrude / bridge /
fill between them. You get gray renders of the high poly and the same views
with an edge-flow plan drawn on top. The overlays are a visual reference for the
flow only (not aligned, no grid): describe positions in words, by landmarks on
the model, never as image coordinates.

Available building moves: add_ring (loop around a point), add_contour (plane
cross-section of a tube-like part), add_loop (loop through traced points),
add_strip (one-quad-wide strip along a path), extrude_chain, bridge_chains,
fill_chain (quad patch for an even-count hole), symmetrize.

Return JSON:
{
  "object_type": str,
  "symmetry": "x" | "none",
  "target_faces": int,
  "loops":   [{"name": str, "region": str, "description": str}],
  "poles":   [{"region": str, "type": "3|5", "why": str}],
  "density": [{"region": str, "level": "low|medium|high", "why": str}],
  "build_steps": [
    {"step": int, "region": str,
     "move": "add_ring|add_contour|add_loop|add_strip|extrude|bridge|fill|symmetrize",
     "where": str,                 // where on the model, by landmarks ("around the left eye socket")
     "view": "front|left|three_quarter|...",   // the view whose overlay shows it best
     "n_verts": int,               // keep counts compatible for later bridges/fills (even!)
     "notes": str}
  ]
}
Order build_steps the way an artist works: defining loops of the most
important features first, then grow outward and connect, fill the rest last.
The executor builds ONE region per round and ONE element per tool call, so
keep each step one element of one region (one loop, one extrude, one bridge,
one fill), never "cover the body" or "fill the remaining surface".
If symmetric, plan only the +X half. The front view looks along +Y, so +X is
the IMAGE-RIGHT half of the front view (the model's own left side if it faces
the camera).
```

### prompt: PLANNER_NOTES_USER_MSG

Sent with the renders followed by the overlays. Placeholders: `{n_renders}`, `{renders}` and
`{overlays}` (lists of image stems), `{target_faces}`.

```text
First {n_renders} image(s): high-poly renders {renders}. Then the plan overlays {overlays}. Face budget ~{target_faces}.
```

### prompt: PLAN_SUBMIT

Ends `plan/planner_prompt.md`. Placeholder: `{cmd}` (the `plan-set` command line).

```text
Write the JSON object (real JSON: no // comments) to a file and register it with:
    {cmd} <file>
```
