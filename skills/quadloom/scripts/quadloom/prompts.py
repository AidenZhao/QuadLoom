"""Model-facing prompt text, loaded from the skill's role files (roles/*.md): those files are the only source.

In roles/<role>.md, every `### prompt: NAME` heading is followed (after an optional description) by a
```text fence holding the exact text; it becomes the constant NAME here, without the fence's final newline.
The rest of those files is guidance for the agent playing the role. A missing, duplicated or unknown block
fails at import, so a broken edit shows up on the first `rt` command.

Elsewhere, next to the code that produces them: tool names/descriptions/schemas and the ERROR observations of
tool calls (tools.py), the critic's review turned into instructions (Verdict.to_task) and gate-failure lines
(Critic.gate) in agents/critic.py.

Templates are filled with str.format. Inserted values are never re-parsed, so braces inside them (JSON
metrics, model text) are safe; a template itself must not contain literal braces besides its placeholders.
PLANNER_NOTES_SYSTEM and CRITIC_SYSTEM are sent as-is (never formatted) because they contain JSON examples.
"""

from __future__ import annotations

from pathlib import Path

ROLES_DIR = Path(__file__).resolve().parents[2] / "roles"

# file -> the blocks it must define
EXPECTED = {
    "common.md": ["IMAGES"],
    "planner.md": ["PLANNER_IMAGE_PROMPT", "OVERLAY_EDIT", "PLANNER_NOTES_SYSTEM", "PLANNER_NOTES_USER_MSG",
                   "PLAN_SUBMIT"],
    "executor.md": ["EXECUTOR_PREAMBLE", "EXECUTOR_SYSTEM", "EXECUTOR_ROUND_MSG", "FIRST_TASK", "RESUME_TASK",
                    "FOCUS_SUFFIX", "PROGRESS_TASK"],
    "critic.md": ["CRITIC_SYSTEM", "CRITIC_USER_MSG", "CRITIC_JSON_ONLY"],
}


def parse_blocks(text: str, where: str = "") -> dict[str, str]:
    """{NAME: text} for every `### prompt: NAME` heading + ```text fence in a role file's markdown."""
    blocks: dict[str, str] = {}
    name, body = None, None
    for n, line in enumerate(text.splitlines(), 1):
        if body is not None:  # inside a fence
            if line == "```":
                blocks[name] = "\n".join(body)
                name, body = None, None
            else:
                body.append(line)
        elif line.startswith("### prompt:"):
            if name:
                raise ValueError(f"{where}:{n}: prompt {name} has no ```text block before the next heading")
            name = line.removeprefix("### prompt:").strip()
            if name in blocks:
                raise ValueError(f"{where}:{n}: prompt {name} is defined twice")
        elif name and line == "```text":
            body = []
        elif name and line.startswith("#"):
            raise ValueError(f"{where}:{n}: prompt {name} has no ```text block before the next heading")
    if body is not None:
        raise ValueError(f"{where}: prompt {name}: the ```text block is never closed")
    if name:
        raise ValueError(f"{where}: prompt {name} has no ```text block")
    return blocks


def load(roles_dir: Path = ROLES_DIR) -> dict[str, str]:
    """Every expected prompt block from roles_dir; raises RuntimeError naming the file when one is off."""
    out: dict[str, str] = {}
    for fname, names in EXPECTED.items():
        path = roles_dir / fname
        try:
            blocks = parse_blocks(path.read_text(encoding="utf-8"), str(path))
        except (OSError, ValueError) as e:
            raise RuntimeError(f"quadloom: cannot load the role prompts: {e}") from e
        missing, extra = sorted(set(names) - set(blocks)), sorted(set(blocks) - set(names))
        if missing or extra:
            raise RuntimeError(f"quadloom: {path}: missing prompt block(s) {missing}, unknown {extra}")
        out.update(blocks)
    return out


_P = load()

# common.md
IMAGES = _P["IMAGES"]
# planner.md
PLANNER_IMAGE_PROMPT = _P["PLANNER_IMAGE_PROMPT"]
OVERLAY_EDIT = _P["OVERLAY_EDIT"]
PLANNER_NOTES_SYSTEM = _P["PLANNER_NOTES_SYSTEM"]
PLANNER_NOTES_USER_MSG = _P["PLANNER_NOTES_USER_MSG"]
PLAN_SUBMIT = _P["PLAN_SUBMIT"]
# executor.md
EXECUTOR_PREAMBLE = _P["EXECUTOR_PREAMBLE"]
EXECUTOR_SYSTEM = _P["EXECUTOR_SYSTEM"]
EXECUTOR_ROUND_MSG = _P["EXECUTOR_ROUND_MSG"]
FIRST_TASK = _P["FIRST_TASK"]
RESUME_TASK = _P["RESUME_TASK"]
FOCUS_SUFFIX = _P["FOCUS_SUFFIX"]
PROGRESS_TASK = _P["PROGRESS_TASK"]
# critic.md
CRITIC_SYSTEM = _P["CRITIC_SYSTEM"]
CRITIC_USER_MSG = _P["CRITIC_USER_MSG"]
CRITIC_JSON_ONLY = _P["CRITIC_JSON_ONLY"]
