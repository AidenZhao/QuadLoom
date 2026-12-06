#!/usr/bin/env python3
"""Install the QuadLoom skill where Claude Code / Codex discover skills, as real files (not symlinks).

    python3 install.py --claude            # ~/.claude/skills/quadloom   (Claude Code, every project)
    python3 install.py --codex             # ~/.codex/skills/quadloom    (Codex, every project)
    python3 install.py --project DIR       # DIR/.claude/skills/quadloom + DIR/.agents/skills/quadloom (one project)
    python3 install.py --dest DIR          # DIR/quadloom (any other skills directory)

Re-run it to update. An existing `quadloom` folder is replaced, but its `.env` is kept. Copies, not symlinks:
Claude Code's skill discovery does not reliably follow symlinked skill directories.
"""

from __future__ import annotations

import argparse
import shutil
import sys
from pathlib import Path

NAME = "quadloom"
SOURCE = Path(__file__).resolve().parent / "skills" / NAME
IGNORE = shutil.ignore_patterns("__pycache__", "*.pyc", ".DS_Store", ".env")


def install(dest_dir: Path) -> Path:
    target = dest_dir / NAME
    env = None
    if target.is_symlink():
        target.unlink()
    elif target.exists():
        skill = target / "SKILL.md"
        if not (skill.is_file() and f"\nname: {NAME}\n" in skill.read_text(encoding="utf-8")):
            sys.exit(f"{target} exists and is not the {NAME} skill; not touching it")
        if (target / ".env").is_file():
            env = (target / ".env").read_bytes()
        shutil.rmtree(target)
    dest_dir.mkdir(parents=True, exist_ok=True)
    shutil.copytree(SOURCE, target, ignore=IGNORE)
    if env is not None:
        (target / ".env").write_bytes(env)
    return target


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--claude", action="store_true", help="~/.claude/skills (Claude Code, user level)")
    ap.add_argument("--codex", action="store_true", help="~/.codex/skills (Codex, user level)")
    ap.add_argument("--project", type=Path, metavar="DIR", help="a project's .claude/skills and .agents/skills")
    ap.add_argument("--dest", type=Path, metavar="DIR", help="another skills directory")
    a = ap.parse_args()
    if sys.version_info < (3, 10):
        sys.exit(f"QuadLoom needs Python >= 3.10 (this is {sys.version.split()[0]})")
    targets: list[Path] = []
    if a.claude:
        targets.append(Path.home() / ".claude" / "skills")
    if a.codex:
        targets.append(Path.home() / ".codex" / "skills")
    if a.project:
        p = a.project.expanduser().resolve()
        targets += [p / ".claude" / "skills", p / ".agents" / "skills"]
    if a.dest:
        targets.append(a.dest.expanduser().resolve())
    if not targets:
        ap.error("choose at least one of --claude, --codex, --project DIR, --dest DIR")
    for d in targets:
        print(f"installed {install(d)}")
    print("Start a new Claude Code / Codex session, then ask it to retopologize a mesh (or type /quadloom).")


if __name__ == "__main__":
    main()
