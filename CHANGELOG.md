# Changelog

## v0.1.1 (2026-12-28)

Fixes startup on Windows. Thanks to @inari-x for the report (#1) and @LiuYangArt for the fix (#2).

- Fixed: on Windows, every run failed to start with "port is already in use", even on a free port.
- New: on Windows, Blender is found automatically (on `PATH`, in Program Files or in Steam) when `BLENDER_BIN` is
  not set.
- Known issue: if `python3` opens the Microsoft Store on Windows, use `py -3` instead.

**Update:** in Claude Code, run `/plugin marketplace update quadloom`, then `claude plugin update quadloom@quadloom`
in a terminal, and restart Claude Code. If you used the install script, run `git pull` and then the script again. Or
unzip `quadloom-skill-v0.1.1.zip` into `~/.claude/skills/` or `~/.codex/skills/`.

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
