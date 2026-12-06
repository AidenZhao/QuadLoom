"""Planner: an image model draws the edge-flow plan on clean renders; a VLM turns it into plan.json.

The overlays are a visual reference for the flow (loops, poles, density), never a source of coordinates: they
are kept as the image model returned them (no re-framing, no grid). Positions are read off the gridded
`render` images, whose framing `pick_points` shares.
"""

from __future__ import annotations

import json
import logging
from dataclasses import dataclass
from pathlib import Path

from ..config import Config
from ..llm import LLM, LLMError, Msg
from ..prompts import PLANNER_IMAGE_PROMPT, PLANNER_NOTES_SYSTEM, PLANNER_NOTES_USER_MSG

log = logging.getLogger(__name__)

IMAGE_EXTS = (".png", ".jpg", ".jpeg", ".webp")  # what overlays may come as (and the hosts can open)


@dataclass
class Plan:
    source_views: list[str]   # clean gray renders of the high poly, plan/high_<view>.png
    plan_images: list[str]    # edge-flow overlays, plan/plan_<view>.<ext>, as the image model drew them
    notes: dict               # structured plan incl. ordered build_steps

    def brief(self) -> str:
        """The plan notes as JSON text (sent to the executor and the critic)."""
        return json.dumps(self.notes, ensure_ascii=False, indent=1)

    def reference(self) -> tuple[list[str], str]:
        """Images to show as the plan, honestly labelled."""
        if self.plan_images:
            return self.plan_images, ("edge-flow PLAN overlays (flow reference only, no grid: read positions off "
                                      "your own render images) " + str([Path(p).stem for p in self.plan_images]))
        return self.source_views, ("plain high-poly renders (no plan overlay was made; follow the plan notes) "
                                   + str([Path(p).stem for p in self.source_views]))

    @classmethod
    def load(cls, plan_dir: Path) -> "Plan":
        """Reuse a plan written by an earlier run (plan.json + high_<view> renders + plan_<view> overlays)."""
        imgs = sorted(p for p in plan_dir.iterdir() if p.suffix.lower() in IMAGE_EXTS
                      and not p.stem.endswith("_grid"))
        src = [str(p) for p in imgs if p.name.startswith("high_")]
        if not src:  # an older plan dir with gridded renders only
            src = [str(p) for p in sorted(plan_dir.glob("high_*_grid.jpg"))]
        plans = [str(p) for p in imgs if p.name.startswith("plan_")]
        notes = json.loads((plan_dir / "plan.json").read_text(encoding="utf-8"))
        return cls(src, plans, notes)


class Planner:
    """The image model (cfg.plan_image_model) draws the edge-flow plan on clean
    renders; a VLM (cfg.planner_model) turns it into an ordered, executable build sequence."""

    def __init__(self, cfg: Config, llm: LLM):
        self.cfg, self.llm = cfg, llm

    def overlays(self, clean_views: list[str], out_dir: Path) -> list[str]:
        """The image model draws the flow plan on each clean render -> out_dir/plan_<view>.<ext>. A view
        whose image fails is skipped (logged), so the result may be shorter than clean_views or empty."""
        out_dir.mkdir(parents=True, exist_ok=True)
        plan_images = []
        for src in clean_views:
            view = Path(src).stem.split("_", 1)[-1]
            prompt = PLANNER_IMAGE_PROMPT.format(view=view, target_faces=self.cfg.target_faces)
            try:
                saved, text = self.llm.generate_image(
                    self.cfg.plan_image_model, prompt, [src], str(out_dir / f"plan_{view}"))
            # a missing overlay is survivable (NotImplementedError: a custom LLM without image generation)
            except (LLMError, OSError, ValueError, NotImplementedError) as e:
                saved, text = None, f"error: {e}"
            if saved:
                plan_images.append(saved)
            else:
                log.warning(f"[planner] no image returned for {view}: {text[:200]}")
        return plan_images

    def notes(self, renders: list[str], overlays: list[str], out_dir: Path) -> dict:
        """The planner model turns the renders + overlays into the structured plan (plan.json in
        out_dir, also returned). A failed call degrades to {"_warning": ...} instead of raising."""
        user = PLANNER_NOTES_USER_MSG.format(n_renders=len(renders), renders=[Path(p).stem for p in renders],
                                             overlays=[Path(p).stem for p in overlays],
                                             target_faces=self.cfg.target_faces)
        try:
            notes = self.llm.chat_json(self.cfg.planner_model, PLANNER_NOTES_SYSTEM,
                                       [Msg("user", user, renders + overlays)])
        except (LLMError, ValueError) as e:
            log.warning(f"[planner] plan notes failed ({e}); continuing with the overlays only")
            notes = {"_warning": f"plan notes unavailable: {e}"}
        if not isinstance(notes, dict):
            notes = {"build_steps": notes} if isinstance(notes, list) else {}
        (out_dir / "plan.json").write_text(json.dumps(notes, ensure_ascii=False, indent=2), encoding="utf-8")
        return notes
