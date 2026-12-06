"""Tools the executor agent calls (native function calling).

Each tool: name, description, JSON-Schema parameters (sent to the model as a
function definition), and a function (ctx, **args) -> Observation. Most tools
simply forward to a function in quadloom/blender/retopo_ops.py with the
retopo/high-poly names filled in.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

from .blender_client import BlenderClient, BlenderError
from .config import Config


@dataclass
class Observation:
    text: str
    images: list[str] = field(default_factory=list)
    done: bool = False

    def __post_init__(self):
        if not isinstance(self.text, str):  # e.g. finish(summary={...}) from the LLM
            self.text = "" if self.text is None else json.dumps(self.text, ensure_ascii=False, default=str)


@dataclass
class ToolContext:
    cfg: Config
    blender: BlenderClient
    high: str          # high-poly object name
    retopo: str        # retopo object name
    work_dir: Path
    target_edge: float = 0.0  # desired quad edge length (world units)
    center: tuple = (0.0, 0.0, 0.0)  # bounds center, with x = the estimated mirror plane
    half: str | None = None  # "+X" while only one half of a symmetric model is built
    step: int = 0


@dataclass
class Tool:
    name: str
    description: str
    params: dict[str, dict]       # name -> JSON schema
    required: list[str]
    fn: Callable[..., Observation]

    def spec(self) -> dict:
        """OpenAI-style function definition (LiteLLM maps it to every provider)."""
        return {"type": "function", "function": {
            "name": self.name, "description": self.description,
            "parameters": {"type": "object", "properties": self.params, "required": self.required}}}


REGISTRY: dict[str, Tool] = {}


class BridgeDown(RuntimeError):
    """Blender stopped answering (hung or exited): fatal for the run."""


def tool(name: str, description: str, params: dict[str, dict] | None = None, required: list[str] | None = None):
    """Decorator: register fn(ctx, **args) -> Observation as tool `name`."""
    def deco(fn):
        REGISTRY[name] = Tool(name, description, params or {}, required or [], fn)
        return fn
    return deco


def forward(name: str, description: str, params: dict[str, dict] | None = None,
            required: list[str] | None = None, target: bool = True) -> None:
    """Register a tool that calls retopo_ops.<name>(obj=RETOPO[, target=HIGH], **args)."""
    def run(ctx: ToolContext, **kw) -> Observation:
        if target:
            kw["target"] = ctx.high
        return Observation(_j(ctx.blender.call(name, obj=ctx.retopo, **kw)))
    REGISTRY[name] = Tool(name, description, params or {}, required or [], run)


def tool_specs() -> list[dict]:
    """Function definitions of every registered tool, in registration order."""
    return [t.spec() for t in REGISTRY.values()]


def run_tool(ctx: ToolContext, name: Any, args: Any) -> Observation:
    """Run one model tool call. Bad calls and Blender errors come back as an ERROR observation for the model to
    correct; only an unresponsive bridge raises (BridgeDown)."""
    if not isinstance(name, str) or name not in REGISTRY:
        return Observation(f"ERROR: unknown tool {name!r}. Available: {list(REGISTRY)}")
    if args is None:
        args = {}
    if not isinstance(args, dict):
        return Observation(f"ERROR: arguments must be a JSON object of named arguments, got {type(args).__name__}")
    try:
        return REGISTRY[name].fn(ctx, **args)
    except BlenderError as e:
        return Observation(f"ERROR in Blender:\n{_last_lines(e.error)}\nstdout:\n{e.stdout}")
    except TypeError as e:
        return Observation(f"ERROR: bad arguments for {name}: {e}")
    except (OSError, ValueError) as e:  # bridge timeout / refused / garbled reply
        dead = ctx.blender.proc is not None and ctx.blender.proc.poll() is not None
        if dead or not ctx.blender.is_alive():  # hung main thread or gone: every later call would fail too
            raise BridgeDown(f"Blender bridge unresponsive after {type(e).__name__}: {e}") from e
        return Observation(f"ERROR: Blender bridge failure ({type(e).__name__}): {e}")


def _j(x: Any) -> str:
    return json.dumps(x, ensure_ascii=False)


def _last_lines(tb: str, n: int = 6) -> str:
    return "\n".join(tb.strip().splitlines()[-n:])


# --------------------------------------------------------------------------- #
# Schema helpers
# --------------------------------------------------------------------------- #

def Int(d: str) -> dict:
    return {"type": "integer", "description": d}


def Num(d: str) -> dict:
    return {"type": "number", "description": d}


def Bool(d: str) -> dict:
    return {"type": "boolean", "description": d}


def Str(d: str) -> dict:
    return {"type": "string", "description": d}


def Vec3(d: str) -> dict:
    return {"type": "array", "items": {"type": "number"}, "minItems": 3, "maxItems": 3, "description": d}


def Vec3List(d: str, n: int | None = None) -> dict:
    s = {"type": "array", "items": {"type": "array", "items": {"type": "number"}, "minItems": 3, "maxItems": 3},
         "description": d}
    if n:
        s["minItems"] = s["maxItems"] = n
    return s


def XYList(d: str) -> dict:
    return {"type": "array", "items": {"type": "array", "items": {"type": "number"}, "minItems": 2, "maxItems": 2},
            "description": d}


def Range(d: str) -> dict:
    return {"type": "array", "items": {"type": "integer"}, "minItems": 2, "maxItems": 2, "description": d}


VIEWS = ["front", "back", "left", "right", "top", "bottom", "three_quarter"]  # = retopo_ops.VIEW_DIRS keys


def View(d: str = "which render view the image coordinates refer to") -> dict:
    return {"type": "string", "enum": VIEWS, "description": d}


def Chain(d: str = "") -> dict:
    return {"anyOf": [{"type": "integer"},
                      {"type": "array", "items": {"type": "number"}, "minItems": 3, "maxItems": 3}],
            "description": (d + " " if d else "") + "Chain id from the latest listing, or a point [x,y,z] — preferably "
                           "the chain's listed `ref` (ids shift after every edit; a ring's `center` also works)."}


XY_DOC = ("image coords [x, y] in 0..1 from the top-left of that view's `render` image (read off its red grid; "
          "never off the plan overlays, which are not aligned)")

# --------------------------------------------------------------------------- #
# Inspect
# --------------------------------------------------------------------------- #


@tool("get_stats", "Retopo metrics: quad ratio, poles, open chains, edge-length uniformity, "
      "coverage of the high poly and the biggest uncovered regions (where to build next), two-way shape "
      "match (shape_*: chamfer / hausdorff95 relative to the bbox diagonal) and shape_local: the patches "
      "where the local chamfer / hausdorff95 is worst, with a view + xy to find each on a render.")
def _get_stats(ctx: ToolContext) -> Observation:
    return Observation(_j(ctx.blender.call("mesh_stats", obj=ctx.retopo, reference=ctx.high, half=ctx.half)))


@tool("shape_check", "Local two-way shape match (chamfer / hausdorff95 / max deviation, relative to the bbox "
      "diagonal) of the retopo vs the high poly inside a sphere, sampled densely, plus the worst spots: "
      "kind 'off' = retopo off the surface, 'missed' = high-poly form the retopo doesn't reach. Use it on a "
      "shape_local patch before and after fixing it.",
      {"center": Vec3("sphere center (e.g. a shape_local patch center)"), "radius": Num(
          "sphere radius in world units (default: 1/10 of the bbox diagonal)"),
       "view": View("instead of center: a render view ..."), "xy": {
           "type": "array", "items": {"type": "number"}, "minItems": 2, "maxItems": 2,
           "description": "... and the image coords [x, y] in it of the sphere center"}})
def _shape_check(ctx: ToolContext, center: list[float] | None = None, radius: float | None = None,
                 view: str | None = None, xy: list[float] | None = None) -> Observation:
    return Observation(_j(ctx.blender.call("shape_check", obj=ctx.retopo, reference=ctx.high, center=center,
                                           radius=radius, view=view, xy=xy)))


@tool("render", "Render the high poly (gray) with the retopo on top: blue faces, black edges, "
      "ORANGE open edges (where the mesh can still grow). Same framing as the plan images; "
      "red grid lines every 0.1.",
      {"views": {"type": "array", "items": {"type": "string", "enum": VIEWS},
                 "description": "default: the run's configured views (front, left, three_quarter unless --views "
                                "changed them)"}})
def _render(ctx: ToolContext, views: list[str] | None = None) -> Observation:
    paths = ctx.blender.call(
        "render_views", out_dir=str(ctx.work_dir / "steps"), prefix=f"step{ctx.step:03d}",
        views=views or list(ctx.cfg.views), frame=ctx.high, show=[ctx.high],
        retopo=ctx.retopo, target=ctx.high, resolution=ctx.cfg.render_resolution)
    return Observation(f"rendered {len(paths)} views: {[Path(p).stem for p in paths]}", images=paths)


@tool("pick_points", "Convert image coords of a view into 3D surface points (null = missed the model).",
      {"view": View(), "xy": XYList(XY_DOC)}, ["view", "xy"])
def _pick(ctx: ToolContext, view: str, xy: list[list[float]]) -> Observation:
    return Observation(_j(ctx.blender.call("pick_points", view=view, xy=xy, frame=ctx.high)))


@tool("bounds", "Bounding box of the high poly (world space).")
def _bounds(ctx: ToolContext) -> Observation:
    return Observation(_j(ctx.blender.call("bounds", obj=ctx.high)))


forward("chains", "List open chains: kind=boundary (edge of the quad surface) or wire (loose loop), closed, "
        "n_verts, ref (a point to refer to it), center, start/end, length.", target=False)
forward("chain_points", "Ordered vertex positions of one chain (indices are what `vrange` / ranges use).",
        {"chain": Chain()}, ["chain"], target=False)

# --------------------------------------------------------------------------- #
# Key loops (Contours / rings / strokes)
# --------------------------------------------------------------------------- #

forward("add_contour", "Slice the high poly with a plane; the cross-section nearest plane_co becomes an n-vertex "
        "edge loop. Best for tube-like parts: neck, torso, limbs, fingers, horns.",
        {"plane_co": Vec3("a point on the plane (inside the part to slice)"),
         "plane_no": Vec3("plane normal = direction along the tube"), "n": Int("vertex count of the loop")},
        ["plane_co", "plane_no", "n"])
forward("add_ring", "Circular/elliptic edge loop on the surface around a point: eyes, mouth, nostrils, ear "
        "canal, sockets. Give `center` OR `view`+`xy` (one point).",
        {"n": Int("vertex count"), "radius": Num("major radius (world units)"), "center": Vec3("ring center"),
         "view": View(), "xy": XYList("one image point [[x, y]]: " + XY_DOC),
         "radius2": Num("minor radius (default = radius)"), "axis": Vec3("major-axis direction (optional)")},
        ["n", "radius"])
forward("add_loop", "Edge loop/chain with n evenly spaced verts through a path: 3D `points` OR `view`+`xy` "
        "traced on a `render` image (e.g. along where the plan overlay shows a loop).",
        {"n": Int("vertex count"), "closed": Bool("closed loop (default true) or open chain"),
         "points": Vec3List("path points"), "view": View(), "xy": XYList("path: " + XY_DOC)}, ["n"])
forward("add_strip", "PolyStrip: a one-quad-wide strip of n_segments quads along a path (brow line, jaw line, "
        "muscle flow, panel edge).",
        {"n_segments": Int("number of quads"), "width": Num("strip width (world units)"),
         "points": Vec3List("path points"), "view": View(), "xy": XYList("path: " + XY_DOC)},
        ["n_segments", "width"])

# --------------------------------------------------------------------------- #
# Grow quads
# --------------------------------------------------------------------------- #

forward("extrude_chain", "Grow `steps` rows of quads from a chain (or an index range of it), sliding along the "
        "surface. Boundaries grow away from their faces; loose closed rings grow outward; for loose chains pass "
        "`toward` (otherwise the side is arbitrary for open ones); on boundaries `toward` is ignored, use `flip`. "
        "distance defaults to the chain's edge length (square quads).",
        {"chain": Chain(), "steps": Int("rows to add (default 1)"), "distance": Num("row spacing"),
         "vrange": Range("[i, j] sub-range of the chain's vertex indices (optional)"),
         "toward": Vec3("a point the new rows should move towards (optional)"),
         "flip": Bool("grow to the other side"),
         "smooth": Int("smoothing passes along each new row (default 2; raise for jagged boundaries, 0 = off)")},
        ["chain"])
forward("bridge_chains", "Connect two chains (or index ranges of them) with quads; `cuts` adds intermediate loops "
        "so wide gaps still get square-ish quads. Both sides need equal vertex counts.",
        {"a": Chain("first side."), "b": Chain("second side."), "a_range": Range("[i, j] on a (optional)"),
         "b_range": Range("[i, j] on b (optional)"), "cuts": Int("intermediate loops (default 0)")}, ["a", "b"])
forward("fill_chain", "Fill a closed hole with a quad grid patch (needs an even vertex count; patch is "
        "span x (n/2-span); `offset` rotates the patch corners along the loop).",
        {"chain": Chain(), "span": Int("patch width (optional)"), "offset": Int("corner rotation (default 0)")},
        ["chain"])
forward("add_quad", "PolyPen: one quad from 4 points; points near existing verts reuse them (use to patch "
        "corners and odd gaps).", {"points": Vec3List("4 corners in winding order", 4)}, ["points"])

# --------------------------------------------------------------------------- #
# Edit / cleanup
# --------------------------------------------------------------------------- #

forward("merge_by_distance", "Weld open-edge verts of separate patches that nearly touch (zip seams).",
        {"dist": Num("weld distance (default 0.3 x mean edge length)")}, target=False)
forward("move_vertex", "Move the retopo vertex nearest `near` to `to` (snapped to the surface).",
        {"near": Vec3("a point near the vertex to move"), "to": Vec3("destination")}, ["near", "to"])
forward("delete_region", "Delete retopo faces/loose verts inside a sphere, to rebuild that area.",
        {"center": Vec3("sphere center"), "radius": Num("sphere radius")}, ["center", "radius"], target=False)
forward("relax", "Smooth interior verts (optionally inside a sphere) and re-snap; open edges stay put.",
        {"iterations": Int("default 5"), "factor": Num("0..1, default 0.5"), "center": Vec3("optional"),
         "radius": Num("optional")})
forward("symmetrize", "Mirror the kept half across the model's symmetry plane (estimated from the high poly; "
        "for X it is the 'mirror plane x' in your instructions — not necessarily the bounds center) and weld "
        "the seam (quad-preserving; mirrored verts are snapped). Build only one half and call this at the end.",
        {"axis": {"type": "string", "enum": ["X", "Y", "Z"]},
         "keep": {"type": "string", "enum": ["positive", "negative"]},
         "plane": Num("override the mirror plane coordinate (optional)")}, ["axis", "keep"])


# The description points the model at R._snapper, a private helper in retopo_ops.py: renaming or changing it
# there silently changes what this prompt teaches the model, so keep the two in sync.
@tool("run_python", "Escape hatch for INSPECTION and SMALL LOCAL FIXES only (query positions, move a few "
      "verts, rotate an edge). It NEVER builds: no rings, contours, bridges, caps, fills or regions, and no "
      "loops placing several elements — those go through the build tools, one element per call (hard rule; "
      "a round that builds with run_python fails review). Runs bpy/bmesh code inside Blender. Pre-imported: "
      "bpy, bmesh, Vector, "
      "R (retopo_ops; e.g. loc = R._snapper(HIGH).nearest(p)[0] snaps a point). HIGH / RETOPO hold object "
      "names. Retopo coords are world coords. Assign `result = ...` to return a value; print() is captured. "
      "Always bm.to_mesh() + bm.free(), and snap moved verts to the surface. Return plain values "
      "(indices, [v.co[:] ...]) copied BEFORE bm.free(), never bmesh sequences. Changes made before an "
      "exception are NOT rolled back — checkpoint first.",
      {"code": Str("Python source")}, ["code"])
def _run_python(ctx: ToolContext, code: str) -> Observation:
    prelude = f"HIGH = {ctx.high!r}\nRETOPO = {ctx.retopo!r}\n"
    out = ctx.blender.exec(prelude + code)
    return Observation(f"result: {_j(out['result'])}\nstdout:\n{out['stdout'] or '(empty)'}")


@tool("checkpoint", "Snapshot the retopo mesh under a tag.", {"tag": Str("name")}, ["tag"])
def _checkpoint(ctx: ToolContext, tag: str) -> Observation:
    return Observation(ctx.blender.call("checkpoint", obj=ctx.retopo, tag=tag))


@tool("rollback", "Restore the retopo mesh from a checkpoint tag (rounds are saved as round1, round2, ...).",
      {"tag": Str("name")}, ["tag"])
def _rollback(ctx: ToolContext, tag: str) -> Observation:
    return Observation(ctx.blender.call("rollback", obj=ctx.retopo, tag=tag))


@tool("finish", "End this round when this round's region is done (or you're stuck).",
      {"summary": Str("what you built, vertex counts of the open chains left for later, open problems")},
      ["summary"])
def _finish(ctx: ToolContext, summary: str = "") -> Observation:
    return Observation(summary, done=True)
