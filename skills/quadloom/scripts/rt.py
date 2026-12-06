#!/usr/bin/env python3
"""`rt` for the QuadLoom skill: runs the skill's own session CLI (scripts/quadloom/session.py).

    python3 <skill dir>/scripts/rt.py <command> --run <run dir> ...     (`--help` lists the commands)

Self-contained: everything it needs ships in this skill (code in scripts/quadloom/, prompts in roles/*.md).
Needs only Python >= 3.10 and Blender.
"""

import os
import shlex
import sys
from pathlib import Path

if sys.version_info < (3, 10):
    sys.exit(f"quadloom: needs Python >= 3.10 (this is {sys.version.split()[0]}); run it with a newer python3")
sys.path.insert(0, str(Path(__file__).resolve().parent))

from quadloom.session import main  # noqa: E402

# The command the hints print: the script path as invoked (a skill symlink stays a symlink), made absolute.
main(prog="python3 " + shlex.quote(os.path.abspath(sys.argv[0])))
