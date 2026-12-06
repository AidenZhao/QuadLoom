"""Critic: VLM review of the current retopo against the plan, plus a deterministic metric gate."""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field

from ..config import Config
from ..llm import LLM, Msg
from ..prompts import CRITIC_SYSTEM, CRITIC_USER_MSG
from .planner import Plan


@dataclass
class Verdict:
    passed: bool
    score: float
    summary: str
    issues: list[dict] = field(default_factory=list)
    next_focus: str = ""
    gate_failures: list[str] = field(default_factory=list)

    @classmethod
    def parse(cls, r: dict, gate_failures: list[str]) -> "Verdict":
        """A verdict from the critic's JSON reply (tolerant: unclear `passed` == not passed, "7/10" scores)."""
        return cls(_as_bool(r.get("passed")), _as_score(r.get("score")), str(r.get("summary", "")),
                   _as_issues(r.get("issues")), str(r.get("next_focus", "") or ""), list(gate_failures))

    @property
    def accepted(self) -> bool:
        return self.passed and not self.gate_failures

    def to_task(self) -> str:
        """Turn the review into the executor's next-round instructions."""
        lines = [f"Reviewer: {self.score}/10 — {self.summary}"]
        if self.issues:
            lines.append("Fix these first (highest severity first):")
            order = {"high": 0, "medium": 1, "low": 2}
            key = lambda x: order.get(str(x.get("severity", "")).lower(), 3)  # noqa: E731
            for i, it in enumerate(sorted(self.issues, key=key), 1):
                where = f" @ {it.get('view')} {it.get('xy')}" if it.get("xy") else ""
                lines.append(f"{i}. [{it.get('severity')}] {it.get('region')}{where}: "
                             f"{it.get('problem')} -> {it.get('fix')}")
        if self.next_focus:
            lines.append(f"Then build next: {self.next_focus}")
        for g in self.gate_failures:  # process failures (hard rule 2) come first in the session's gate list
            lines.append(f"- {g}" if g.startswith("PROCESS") else f"- METRIC GATE: {g}")
        return "\n".join(lines)


class Critic:
    """VLM reviewer + deterministic metric gate."""

    def __init__(self, cfg: Config, llm: LLM):
        self.cfg, self.llm = cfg, llm

    def review(self, plan: Plan, renders: list[str], stats: dict, high_open_chains: int = 0,
               build_log: str = "", process_failures: list[str] | None = None) -> Verdict:
        """Have the critic model judge this round's renders + metrics + build log against the plan; the metric
        gate and the session's process failures (hard rule 2) are applied on top (Verdict.accepted needs all).
        Raises if the model call fails (`critique-llm` then leaves the round waiting for another review)."""
        ref_imgs, label = plan.reference()
        text = CRITIC_USER_MSG.format(n_ref=len(ref_imgs), label=label, stats=json.dumps(stats, indent=1),
                                      plan=plan.brief(), build_log=build_log or "(not recorded)")
        msg = Msg("user", text, list(ref_imgs) + list(renders))
        r = self.llm.chat_json(self.cfg.critic_model, CRITIC_SYSTEM, [msg], temperature=0.0)
        return Verdict.parse(r, list(process_failures or []) + self.gate(stats, high_open_chains))

    def gate(self, s: dict, high_open_chains: int = 0) -> list[str]:
        """Check mesh_stats `s` against the cfg thresholds; returns human-readable failures (empty = pass).
        Open chains only fail when there are more than the high poly itself has (high_open_chains). The shape
        checks wait for coverage: while surface is still missing, they'd only repeat it."""
        c, fails = self.cfg, []
        if s.get("coverage", 0) < c.min_coverage:
            fails.append(f"coverage {s.get('coverage')} < {c.min_coverage}; "
                         f"largest uncovered regions: {s.get('uncovered_regions')}")
        if s.get("open_chains", 0) > high_open_chains:
            fails.append(f"{s['open_chains']} open chains left (high poly has {high_open_chains}): "
                         "close holes / connect loose loops")
        if s.get("quad_ratio", 0) < c.min_quad_ratio:
            fails.append(f"quad_ratio {s.get('quad_ratio')} < {c.min_quad_ratio}")
        if s.get("pole_ratio", 1) > c.max_pole_ratio:
            fails.append(f"pole_ratio {s.get('pole_ratio')} > {c.max_pole_ratio}")
        if s.get("non_manifold_edges", 0) > 0:
            fails.append(f"{s['non_manifold_edges']} non-manifold edges (overlapping faces)")
        if s.get("surface_dev_max_rel", 0) > c.max_surface_dev_rel:
            fails.append(f"surface deviation {s.get('surface_dev_max_rel')} > {c.max_surface_dev_rel}")
        if "shape_chamfer_rel" in s and s.get("coverage", 0) >= c.min_coverage:
            dist = []
            if s["shape_chamfer_rel"] > c.max_chamfer_rel:
                dist.append(f"chamfer {s['shape_chamfer_rel']} > {c.max_chamfer_rel}")
            if s.get("shape_hausdorff95_rel", 0) > c.max_hausdorff95_rel:
                dist.append(f"hausdorff95 {s['shape_hausdorff95_rel']} > {c.max_hausdorff95_rel}")
            if dist:
                fails.append(f"shape deviates from the high poly: {', '.join(dist)}; worst patches "
                             f"(fix these, check with shape_check): {_worst_patches(s)}")
            if s.get("shape_normal_consistency", 1) < c.min_normal_consistency:
                fails.append(f"shape: normal consistency {s['shape_normal_consistency']} < "
                             f"{c.min_normal_consistency} (folds or flipped patches)")
        return fails


def _worst_patches(s: dict, n: int = 3) -> list[dict]:
    """The top shape_local patches, trimmed to what locates and ranks them."""
    keys = ("patch", "center", "view", "xy", "chamfer_rel", "hausdorff95_rel", "worse")
    return [{k: p[k] for k in keys if k in p} for p in (s.get("shape_local") or [])[:n]]


# --- tolerant parsing of the VLM's verdict (fail safe: unclear == not passed) ---

def _as_bool(v) -> bool:
    return v is True or (isinstance(v, str) and v.strip().lower() in ("true", "yes"))


def _as_score(v) -> float:
    if isinstance(v, (int, float)) and not isinstance(v, bool):
        return float(v)
    m = re.search(r"-?\d+(?:\.\d+)?", str(v or ""))  # "7/10", "7.5 out of 10"
    return float(m.group()) if m else 0.0


def _as_issues(v) -> list[dict]:
    if isinstance(v, (dict, str)):
        v = [v]
    if not isinstance(v, list):
        return []
    return [i if isinstance(i, dict) else {"problem": i} for i in v if isinstance(i, (dict, str))]
