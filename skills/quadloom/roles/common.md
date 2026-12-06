# Shared by all roles

## Images

Every role works from images of three kinds:

- **High-poly renders** (`plan/high_<view>.png`): orthographic, framed on the high poly's bounds, no grid.
- **Edge-flow overlays** (`plan/plan_<view>.*`): an image model's edit of a high-poly render. A **flow
  reference only** (loops, poles, density): kept as drawn, so their framing may be slightly off, and they
  have no grid. Nobody reads coordinates off them.
- **`render` images** (`steps/`, `round<NN>/`): the retopo over the high poly, same orthographic framing per
  view as the high-poly renders, with faint red grid lines every 0.1 of width/height (the bold ones are 0.5).
  Image coordinates are `[x, y]` in 0..1 with the origin at the TOP-LEFT. These are the only images
  coordinates come from: `view`+`xy` tool arguments and `pick_points` cast rays through exactly this framing.

The system prompts in planner.md, executor.md and critic.md each spell out what applies to them.

A model called through the gateway gets the images attached. You get their absolute paths instead, as the
list below, and you open each one (Claude Code: Read; Codex: `view_image`) before using it.

## Prompts

Loaded by `scripts/quadloom/prompts.py`. Keep the `### prompt: NAME` heading and the ```` ```text ```` fence.

### prompt: IMAGES

Stands in for attached images in every prompt `rt` writes or prints. Placeholder: `{paths}` (a numbered list
of absolute paths, in the order the text refers to them).

```text
Open these image files, in this order (they are the images referred to here):
{paths}
```
