# Changelog

## v0.1.0 (2026-11-18)

First public release.

QuadLoom is a skill for Claude Code and Codex that retopologizes meshes in Blender by hand. Your agent plans where
the edge loops go, builds the quad mesh one piece at a time, and has each piece checked by a second agent before
moving on. It never uses an auto-retopology tool.

- Works in Claude Code and Codex. Needs only Python and Blender, no API key.
- Builds loops around eyes, mouths and joints, so faces and limbs can be animated.
- Checks every round for gaps, non-quad faces and drift from the original shape.
- Picks up where it left off if Blender crashes, and always writes out a result.

**Install:** in Claude Code, run `/plugin marketplace add AidenZhao/QuadLoom` and then
`/plugin install quadloom@quadloom`. Or run `python3 install.py --claude` (or `--codex`). Or unzip
`quadloom-skill-v0.1.0.zip` into `~/.claude/skills/` or `~/.codex/skills/`.
