"""Run configuration: the optional LLM gateway and its models, the Blender bridge, loop limits and the gate.

Environment-backed fields are read when `Config()` is created. On import, the skill's own `.env` (next to
SKILL.md) is loaded if present; variables already set in the real environment always take precedence.
Variables: RETOPO_LLM_BASE_URL, RETOPO_LLM_API_KEY, RETOPO_LLM_PROXY, RETOPO_PROMPT_CACHE,
RETOPO_PLAN_IMAGE_MODEL, RETOPO_PLANNER_MODEL, RETOPO_CRITIC_MODEL, BLENDER_BIN, BLENDER_PORT.
"""

from __future__ import annotations

import os
import re
import shutil
import warnings
from dataclasses import dataclass, field
from pathlib import Path

PKG_DIR = Path(__file__).resolve().parent
SKILL_DIR = PKG_DIR.parent.parent


def load_dotenv(path: str | Path) -> None:
    """KEY=VALUE lines from a .env file into os.environ (never overrides a variable that is already set).
    Supports `export KEY=...`, quoted values and trailing `# comments`. A missing file is a no-op."""
    path = Path(path)
    if not path.is_file():  # not exists(): a virtualenv is often *named* .env
        return
    for line in path.read_text(encoding="utf-8-sig").splitlines():  # -sig: tolerate a BOM (Windows editors)
        line = line.strip()
        if line.startswith("export "):
            line = line[len("export "):].lstrip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        v = v.strip()
        if v[:1] in ("'", '"'):  # quoted: take the text inside, ignore anything after (a comment)
            end = v.find(v[0], 1)
            v = v[1:end] if end != -1 else v[1:]
        else:
            v = v.split(" #", 1)[0].split("\t#", 1)[0].strip()
        os.environ.setdefault(k.strip(), v)


# Only the skill's own .env, never the working directory's: a .env in some other folder could otherwise
# redirect RETOPO_LLM_BASE_URL (sending the key elsewhere) or set BLENDER_BIN. Best effort: a broken file must
# not break imports.
try:
    load_dotenv(SKILL_DIR / ".env")
except (OSError, UnicodeDecodeError) as e:
    warnings.warn(f"quadloom: could not read {SKILL_DIR / '.env'}: {e}", stacklevel=2)


def _env(key: str, default: str) -> str:
    return os.environ.get(key, default)


def _default_blender_bin() -> str:
    if os.name == "nt":
        found = shutil.which("blender")
        if found:
            return found
        pf = Path(os.environ.get("ProgramFiles", r"C:\Program Files"))
        pf86 = Path(os.environ.get("ProgramFiles(x86)", r"C:\Program Files (x86)"))
        bf_dir = pf / "Blender Foundation"
        if bf_dir.is_dir():
            def _ver_key(p: Path) -> tuple[int, ...]:
                return tuple(int(n) for n in re.findall(r"\d+", p.parent.name))
            for exe in sorted(bf_dir.glob("Blender*/blender.exe"), key=_ver_key, reverse=True):
                if exe.is_file():
                    return str(exe)
        for steam_exe in (
            pf86 / "Steam" / "steamapps" / "common" / "Blender" / "blender.exe",
            pf / "Steam" / "steamapps" / "common" / "Blender" / "blender.exe",
        ):
            if steam_exe.is_file():
                return str(steam_exe)
        return "blender.exe"
    return "/Applications/Blender.app/Contents/MacOS/Blender"


STEP_SAFETY_CAP = 500  # per round, when max_react_steps is 0 (no limit)


@dataclass
class Config:
    # --- LLM gateway (OpenAI-compatible, e.g. LiteLLM) ---
    llm_base_url: str = field(default_factory=lambda: _env("RETOPO_LLM_BASE_URL", ""))
    llm_api_key: str = field(default_factory=lambda: _env("RETOPO_LLM_API_KEY", ""), repr=False)  # keep out of logs
    llm_proxy: str = field(default_factory=lambda: _env("RETOPO_LLM_PROXY", "auto"))  # auto|system|none|URL
    # cache the stable start of repeated requests (Claude: explicit cache_control markers); 0 to turn off
    prompt_cache: bool = field(default_factory=lambda: _env("RETOPO_PROMPT_CACHE", "1").strip().lower()
                               not in ("0", "false", "no", "off"))

    # --- models (all overridable via env) ---
    plan_image_model: str = field(default_factory=lambda: _env("RETOPO_PLAN_IMAGE_MODEL", "gemini-3.1-flash-image"))
    planner_model: str = field(default_factory=lambda: _env("RETOPO_PLANNER_MODEL", "gemini-3.1-pro-preview"))
    critic_model: str = field(default_factory=lambda: _env("RETOPO_CRITIC_MODEL", "gemini-3.1-pro-preview"))

    # --- blender bridge ---
    blender_bin: str = field(default_factory=lambda: _env("BLENDER_BIN", _default_blender_bin()))
    blender_host: str = "127.0.0.1"  # the launched bridge binds here; with attach, where to find a running one
    blender_port: int = field(default_factory=lambda: int(_env("BLENDER_PORT", "8765")))
    bridge_script: Path = PKG_DIR / "blender" / "bridge_server.py"  # run by Blender via --python

    # --- loop control ---
    max_rounds: int = 25            # plan -> (execute one region -> critique) x N
    max_react_steps: int = 0        # tool calls per executor round; 0 = no limit (the executor ends it with finish)

    # --- task defaults ---
    target_faces: int = 3000        # quad budget for the whole model (also sets the target edge length)
    views: tuple[str, ...] = ("front", "left", "three_quarter")  # planner, executor `render` default, critic
    render_resolution: int = 768

    # --- hard acceptance gate (critic must ALSO pass) ---
    # Checked against mesh_stats(Retopo, reference=HighPoly) after every round (Critic.gate); a round is accepted
    # only when the critic passes it AND all of these hold. The gate also requires no non-manifold edges and no
    # more open boundary chains than the high poly itself has.
    min_coverage: float = 0.97         # share of sampled high-poly vertices that lie near the retopo
    min_quad_ratio: float = 0.97       # quads / all faces
    max_pole_ratio: float = 0.1        # interior verts with valence 3, 5 or 6+ / all verts
    max_surface_dev_rel: float = 0.015  # worst retopo face-center distance to the high poly / its bbox diagonal
    # Two-way shape similarity (mesh_stats shape_*: area-sampled points on both surfaces, distances / bbox
    # diagonal). Only checked once coverage passes: before that, the unbuilt surface dominates them.
    max_chamfer_rel: float = 0.005       # mean two-way distance (hand-made GT retopos: 0.001-0.004)
    max_hausdorff95_rel: float = 0.01    # 95th percentile of the worse direction (GT mostly <= 0.012)
    min_normal_consistency: float = 0.85  # mean |cos| between matching normals (folds, flipped patches)
