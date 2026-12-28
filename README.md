<div align="center">

<picture>
  <source media="(prefers-color-scheme: dark)" srcset="assets/wordmark-dark.svg">
  <img alt="QuadLoom" src="assets/wordmark-light.svg" width="560">
</picture>

<p>An agent skill for hand-built quad retopology in Blender.</p>

[![arXiv](https://img.shields.io/badge/arXiv-2612.09587-B4544B?style=flat-square&labelColor=2B3137&logo=arxiv&logoColor=white)](https://arxiv.org/abs/2612.09587)
[![Project Page](https://img.shields.io/badge/Project-Page-4E8C88?style=flat-square&labelColor=2B3137&logo=googlechrome&logoColor=white)](https://aidenzhao.github.io/quadloom-page/)
[![Claude Code](https://img.shields.io/badge/Claude_Code-skill-C2785C?style=flat-square&labelColor=2B3137&logo=claude&logoColor=white)](#installation)
[![Codex](https://img.shields.io/badge/Codex-skill-6B8396?style=flat-square&labelColor=2B3137)](#installation)
[![Blender](https://img.shields.io/badge/Blender-3.6+-C98A4B?style=flat-square&labelColor=2B3137&logo=blender&logoColor=white)](https://www.blender.org/download/)
[![Python](https://img.shields.io/badge/Python-3.10+-4F7DA6?style=flat-square&labelColor=2B3137&logo=python&logoColor=white)](https://www.python.org/)
[![License](https://img.shields.io/badge/license-MIT-6A9A78?style=flat-square&labelColor=2B3137)](LICENSE)

<sub><a href="https://arxiv.org/abs/2612.09587">Paper</a> &nbsp;·&nbsp; <a href="https://aidenzhao.github.io/quadloom-page/">Project Page</a> &nbsp;·&nbsp; <a href="#news">News</a> &nbsp;·&nbsp; <a href="#features">Features</a> &nbsp;·&nbsp; <a href="#installation">Installation</a> &nbsp;·&nbsp; <a href="#quick-start">Quick Start</a> &nbsp;·&nbsp; <a href="#how-it-works">How It Works</a> &nbsp;·&nbsp; <a href="#results">Results</a> &nbsp;·&nbsp; <a href="#citation">Citation</a></sub>

</div>

<br>

<img src="assets/hero.png" alt="Eight meshes retopologized with QuadLoom" width="100%">

<br>

## News

- **2026-12-28** · **v0.1.1** released. It fixes startup on Windows.
- **2026-12-06** · The paper, *QuadLoom: Agentic Edge-Flow Planning and Construction for Quad Mesh Retopology*, is
  on [arXiv](https://arxiv.org/abs/2612.09587).
- **2026-11-18** · **v0.1.0** released. This is the first public version of QuadLoom, with support for Claude Code
  and Codex.

## Overview

QuadLoom is an agent skill for [Claude Code](https://claude.com/claude-code) and
[Codex](https://github.com/openai/codex) that retopologizes high-poly meshes in Blender. The agent doesn't run an
auto-remesher. It plans the edge flow and builds the quad mesh region by region with a set of modeling tools, the
way a 3D artist works. Each round is reviewed by an independent critic and checked against quality metrics before
the next region is built.

It works with sculpts, scans and AI-generated meshes in `.obj`, `.fbx`, `.glb`, `.gltf`, `.ply` and `.stl`, and
outputs a quad mesh as `retopo.obj`. The method and its evaluation are described in the
[paper](https://arxiv.org/abs/2612.09587).

## Features

- **Artist-style edge flow.** The agent places loops around the eyes, mouth and joints, which faces and limbs
  need in order to deform.
- **Region-by-region construction.** It builds with 24 modeling tools (contours, rings, strips, extrude, bridge,
  fill and more), one region per round.
- **Review every round.** A separate critic reviews each round from fresh renders. QuadLoom also checks coverage,
  quad ratio, poles and how closely the result matches the original shape.
- **Runs in your agent.** It works in Claude Code and Codex with no API key. An optional LLM gateway adds
  edge-flow sketches from an image model and a second-model critic.
- **Recoverable runs.** The mesh is autosaved after every edit, a crashed Blender can be restored, and a run can
  continue from an earlier result.

## Installation

**Requirements:** Blender 3.6 or later, Python 3.10 or later, and Claude Code or Codex.

### Claude Code (plugin)

```text
/plugin marketplace add AidenZhao/QuadLoom
/plugin install quadloom@quadloom
```

### Claude Code or Codex (install script)

```bash
git clone https://github.com/AidenZhao/QuadLoom.git
cd QuadLoom
python3 install.py --claude     # or --codex
```

If Blender is not installed at the default macOS location, set the `BLENDER_BIN` environment variable to its path.

## Quick Start

Start a new session and describe the task:

```text
Retopologize examples/suzanne_high.obj to about 1,500 quads and open the Blender window so I can watch.
```

The skill is triggered automatically. You can also invoke it directly with `/quadloom` in Claude Code
(`/quadloom:quadloom` when installed as a plugin) or `$quadloom` in Codex. In your request you can specify the target face count, which part to build first, and
whether to show the Blender window.

## How It Works

<img src="assets/pipeline.png" alt="The QuadLoom pipeline: sketch-guided planning, region-by-region building and round-wise checking" width="100%">

1. **Planning.** The planner studies renders of the input, optionally with an edge-flow sketch drawn by an image
   model, and writes ordered build steps: where the loops and poles go, the density, and the order of the regions.
2. **Building.** In each round the builder adds one region in Blender, one element per tool call, starting from the
   region's key loop and growing outward.
3. **Checking.** A critic that didn't build the round reviews it on fixed views, and automatic checks test the quad
   ratio, poles, the build process and coverage. Anything that fails becomes the next round's task.
4. **Export.** When the mesh passes, or the round limit is reached, the result is exported to `retopo.obj`.

## Results

<p align="center">
  <img src="assets/gallery_female_bust.png" alt="Female bust" width="32%">
  <img src="assets/gallery_dog.png" alt="Dog" width="32%">
  <img src="assets/gallery_bunny.png" alt="Cartoon bunny" width="32%">
</p>
<p align="center">
  <img src="assets/gallery_bust.png" alt="Smiling bust" width="32%">
  <img src="assets/gallery_head.png" alt="Realistic head" width="32%">
  <img src="assets/gallery_suzanne.png" alt="Suzanne" width="32%">
</p>

## Notes

- **Run time.** Simple shapes take a few rounds. Heads and characters typically take 10 to 25 rounds, which can
  take from several minutes to a few hours.
- **Optional gateway.** To use an image model for edge-flow sketches or a second model as critic, configure an
  OpenAI-compatible gateway as described in [`.env.example`](skills/quadloom/.env.example).
- **Sandbox.** Blender runs as a background process that the agent reaches over `127.0.0.1`. If your agent's
  sandbox blocks local networking or launching applications, allow these commands to run outside the sandbox.
- **Security.** The agent can run Python inside Blender with your user permissions. Use QuadLoom on a machine
  you trust.

## Documentation

- [`SKILL.md`](skills/quadloom/SKILL.md): the workflow the agent follows
- [`references/cli.md`](skills/quadloom/references/cli.md): command reference
- `python3 tests/test_session.py`: an end-to-end test that runs a full retopology in Blender

## Citation

If you use QuadLoom in your research, please cite the paper:

```bibtex
@article{zhao2026quadloom,
  title   = {QuadLoom: Agentic Edge-Flow Planning and Construction for Quad Mesh Retopology},
  author  = {Zhao, Yuming and Hou, Junhui},
  journal = {arXiv preprint arXiv:2612.09587},
  year    = {2026}
}
```

## License

[MIT](LICENSE)
