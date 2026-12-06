"""Retopology helpers that run *inside* Blender.

Every name in `__all__` is callable from the agent side via
`BlenderClient.call("<name>", **kwargs)` and returns JSON-serializable values.
`run_python` code also gets this module bound as `R`.

The retopo mesh is built incrementally, the way an artist does it by hand:
place key loops (contour slices, rings, strokes) -> extrude / bridge / fill
them into quads -> relax. Every new vertex is snapped onto the high poly.
Retopoflow is not used: its tools are modal (they need a 3D viewport and
mouse events), so they can't be driven headlessly; the ops here cover the
same ground (Contours, PolyStrips, PolyPen, Patches, Relax) with bmesh.

Conventions
- The retopo object always has an identity transform, so its local
  coordinates are world coordinates.
- An "open chain" is a maximal path of edges that have <= 1 face: either a
  boundary of the quad surface ("boundary") or a loose edge loop ("wire").
  Ops refer to chains by id (from the latest listing; ids shift after every
  edit) or, more robustly, by any [x, y, z] point near the chain.

run_python helpers
These private names are used by `run_python` code (the tool description
advertises `R._snapper`) and by the tests, so keep them stable:
- `R._snapper(name)`: cached `Snapper` (BVH of a mesh object in world space)
  with `.nearest(p) -> (loc, normal, dist)`, `.normal(p, radius)` (robust
  area-weighted surface normal), `.along(p, n, max_dist)` (snap by casting
  along +-n) and `.sym_plane(axis_index)` (estimated mirror-plane offset).
  Call `R._SNAPPERS.clear()` after editing the high poly in place (see `_snap_key`).
- `with R._edit(obj) as bm:` bmesh edit session on `obj`, written back only
  if the block succeeds.
- `R._camera(frame, view) -> (location, rotation, ortho_scale, view_dir)`:
  the orthographic camera `render_views` and `pick_points` use.
"""

from __future__ import annotations

import math
import os
from contextlib import contextmanager

import bmesh
import bpy
import numpy as np
from mathutils import Matrix, Vector
from mathutils.bvhtree import BVHTree
from mathutils.kdtree import KDTree

# The bridge's "call" request dispatches exactly these names.
__all__ = [
    # Scene / IO
    "reset_scene", "import_mesh", "ensure_retopo", "import_retopo", "export_mesh", "list_objects",
    # Analysis
    "bounds", "surface_area", "symmetry_plane", "mesh_stats", "shape_check",
    # Rendering / picking
    "render_views", "grid_overlay", "pick_points",
    # Chains
    "chains", "chain_points",
    # Build ops
    "add_loop", "add_contour", "add_ring", "add_strip",
    "extrude_chain", "bridge_chains", "fill_chain", "add_quad",
    "merge_by_distance", "move_vertex", "delete_region", "relax", "symmetrize",
    # Checkpoints
    "checkpoint", "rollback", "list_checkpoints",
]

_CHECKPOINTS: dict[str, bpy.types.Mesh] = {}
_SNAPPERS: dict[str, "Snapper"] = {}

# Direction from the model to the camera per view name; keep in sync with VIEWS in quadloom/tools.py.
VIEW_DIRS = {
    "front": Vector((0, -1, 0)),
    "back": Vector((0, 1, 0)),
    "left": Vector((-1, 0, 0)),
    "right": Vector((1, 0, 0)),
    "top": Vector((0, 0, 1)),
    "bottom": Vector((0, 0, -1)),
    "three_quarter": Vector((0.7, -0.7, 0.35)),
}


# --------------------------------------------------------------------------- #
# Scene / IO
# --------------------------------------------------------------------------- #

def reset_scene() -> str:
    """Delete all objects and mesh/material/camera/light/curve/image datablocks,
    and clear the checkpoints and snapper caches. Returns "ok"."""
    # Not read_factory_settings: in UI mode that would tear down the bridge timer.
    for o in list(bpy.data.objects):
        bpy.data.objects.remove(o, do_unlink=True)
    for coll in (bpy.data.meshes, bpy.data.materials, bpy.data.cameras,
                 bpy.data.lights, bpy.data.curves, bpy.data.images):
        for block in list(coll):
            coll.remove(block)
    _CHECKPOINTS.clear()
    _SNAPPERS.clear()
    return "ok"


def import_mesh(path: str, name: str = "HighPoly") -> str:
    """Import a .obj/.fbx/.glb/.gltf/.ply/.stl file; all imported mesh objects
    are joined into one object named `name`. Returns the object's actual name
    (Blender appends .001 etc. if `name` is taken)."""
    ext = os.path.splitext(path)[1].lower()
    before = set(bpy.data.objects)
    if ext == ".obj":
        bpy.ops.wm.obj_import(filepath=path)
    elif ext == ".fbx":
        bpy.ops.import_scene.fbx(filepath=path)
    elif ext in (".glb", ".gltf"):
        bpy.ops.import_scene.gltf(filepath=path)
    elif ext == ".ply":
        bpy.ops.wm.ply_import(filepath=path)
    elif ext == ".stl":
        bpy.ops.wm.stl_import(filepath=path)
    else:
        raise ValueError(f"unsupported format: {ext}")

    meshes = [o for o in set(bpy.data.objects) - before if o.type == "MESH"]
    if not meshes:
        raise RuntimeError("no mesh imported")
    if len(meshes) > 1:
        with bpy.context.temp_override(active_object=meshes[0], selected_editable_objects=meshes):
            bpy.ops.object.join()
    obj = meshes[0]
    obj.name = name
    _SNAPPERS.pop(name, None)
    return obj.name


def ensure_retopo(name: str = "Retopo") -> str:
    """Create an empty mesh object (identity transform) if it doesn't exist."""
    if name not in bpy.data.objects:
        o = bpy.data.objects.new(name, bpy.data.meshes.new(name))
        bpy.context.scene.collection.objects.link(o)
    return name


def import_retopo(path: str, name: str = "Retopo") -> dict:
    """Load an earlier retopo (e.g. a previous run's retopo.obj) as the retopo
    object to continue from. Transforms are applied so it has the identity
    transform the build ops expect (local coords == world coords)."""
    if name in bpy.data.objects:
        bpy.data.objects.remove(bpy.data.objects[name], do_unlink=True)
    tmp = import_mesh(path, name="__resume")
    o = bpy.data.objects[tmp]
    _make_active(o)
    bpy.ops.object.transform_apply(location=True, rotation=True, scale=True)
    o.name = o.data.name = name
    return {"object": o.name, "verts": len(o.data.vertices), "faces": len(o.data.polygons)}


def export_mesh(obj: str, path: str) -> str:
    """Export only `obj` to `path`; the format follows the extension (.obj
    without materials, .fbx, .glb/.gltf). Returns `path`."""
    o = _obj(obj)
    _make_active(o)
    ext = os.path.splitext(path)[1].lower()
    if ext == ".obj":
        bpy.ops.wm.obj_export(filepath=path, export_selected_objects=True, export_materials=False)
    elif ext == ".fbx":
        bpy.ops.export_scene.fbx(filepath=path, use_selection=True)
    elif ext in (".glb", ".gltf"):
        bpy.ops.export_scene.gltf(filepath=path, use_selection=True)
    else:
        raise ValueError(f"unsupported format: {ext}")
    return path


def list_objects() -> list[dict]:
    """[{name, type, verts, faces}] for every object in the file (verts/faces
    are None for non-meshes). Inspection only; the agent doesn't use it."""
    return [
        {"name": o.name, "type": o.type,
         "verts": len(o.data.vertices) if o.type == "MESH" else None,
         "faces": len(o.data.polygons) if o.type == "MESH" else None}
        for o in bpy.data.objects
    ]


# --------------------------------------------------------------------------- #
# Analysis
# --------------------------------------------------------------------------- #

def bounds(obj: str) -> dict:
    """World-space axis-aligned bounding box of `obj`: {min, max, center, diag}."""
    o = _obj(obj)
    pts = [o.matrix_world @ Vector(c) for c in o.bound_box]
    lo = Vector((min(p.x for p in pts), min(p.y for p in pts), min(p.z for p in pts)))
    hi = Vector((max(p.x for p in pts), max(p.y for p in pts), max(p.z for p in pts)))
    return {"min": _r(lo), "max": _r(hi), "center": _r((lo + hi) / 2), "diag": round((hi - lo).length, 5)}


def surface_area(obj: str) -> float:
    """Total world-space surface area of `obj` (not rounded)."""
    o = _obj(obj)
    bm = bmesh.new()
    bm.from_mesh(o.data)
    bm.transform(o.matrix_world)
    area = sum(f.calc_area() for f in bm.faces)
    bm.free()
    return area


def symmetry_plane(obj: str, axis: str = "X") -> dict:
    """Estimated mirror plane of a mesh on `axis` and how symmetric it is
    (median mirror error relative to the bbox diagonal)."""
    S = _snapper(obj)
    ax = _axis(axis)
    c = S.sym_plane(ax)
    pts = _sample(S.points, 600)
    d = []
    for p in pts:
        q = p.copy()
        q[ax] = 2 * c - q[ax]
        d.append(S.bvh.find_nearest(q)[3])
    d.sort()
    return {"axis": "XYZ"[ax], "plane": round(c, 6), "median_error_rel": round(d[len(d) // 2] / S.diag, 5)}


def mesh_stats(obj: str, reference: str | None = None, samples: int = 3000, half: str | None = None,
               patches: int = 24) -> dict:
    """Topology metrics; with `reference`, also surface deviation and how much
    of the high poly is covered (plus where the biggest uncovered areas are).
    `half` ("+X"/"-X"/...): while building one half of a symmetric model, also
    report `coverage_half`, and list uncovered regions of that half only.

    `coverage`: fraction of ~`samples` high-poly vertices (an index stride, so
    vertex-density weighted, not area weighted) lying within
    max(0.5 * avg_edge_length, 0.003 * bbox diagonal) of the retopo surface.
    `open_chains` is a count here (build-op reports list the chains under the
    same key). `half` only applies together with `reference`.

    Shape similarity (with `reference` and faces; whole model, all relative to
    the high poly's bbox diagonal): ~`samples` area-weighted points on each
    surface (fixed seed, so an unchanged mesh gives the same numbers), each
    measured to the nearest point of the other surface.
    `shape_chamfer_rel`: mean of the two directions' mean distances;
    `shape_hausdorff95_rel`: the larger 95th percentile; `shape_normal_consistency`:
    mean |cos| between a sample's face normal and the other surface's normal
    there (near samples only; 1 = same orientation everywhere).

    Local shape: the high poly is split into `patches` patches of about equal
    area (k-means on its samples; the split depends only on the high poly, so
    patch ids stay the same from round to round) and every sample of both
    surfaces is assigned to the nearest patch. `shape_local` lists the worst
    patches by local hausdorff95, each {patch, center, view, xy, area_share,
    chamfer_rel, hausdorff95_rel, max_dev_rel, worse, bbox_min, bbox_max}:
    `view` + `xy` = where to find it on a render (the view its surface faces
    most), `worse` = the direction that dominates there: "off" (the retopo
    leaves the surface: bulges, chords cutting across concave areas) or
    "missed" (high-poly shape the retopo does not reach: flattened or skipped
    detail, or not built yet). `shape_local_median_hausdorff95_rel` is the
    median patch, to tell outliers from a uniformly coarse fit. Measure one
    spot densely with `shape_check`."""
    o = _obj(obj)
    bm = bmesh.new()
    bm.from_mesh(o.data)

    tris = sum(1 for f in bm.faces if len(f.verts) == 3)
    quads = sum(1 for f in bm.faces if len(f.verts) == 4)
    ngons = sum(1 for f in bm.faces if len(f.verts) > 4)
    poles = {"3": 0, "5": 0, "6+": 0}
    for v in bm.verts:
        if v.is_boundary or not v.link_faces or not v.is_manifold:
            continue
        val = len(v.link_edges)
        if val == 3:
            poles["3"] += 1
        elif val == 5:
            poles["5"] += 1
        elif val >= 6:
            poles["6+"] += 1
    lengths = [e.calc_length() for e in bm.edges]
    avg_len = sum(lengths) / len(lengths) if lengths else 0.0
    std_len = math.sqrt(sum((x - avg_len) ** 2 for x in lengths) / len(lengths)) if lengths else 0.0
    angle_dev = [abs(math.degrees(l.calc_angle()) - 90.0)
                 for f in bm.faces if len(f.verts) == 4 for l in f.loops]
    nf = max(len(bm.faces), 1)

    stats = {
        "object": o.name,
        "verts": len(bm.verts), "faces": len(bm.faces),
        "tris": tris, "quads": quads, "ngons": ngons,
        "quad_ratio": round(quads / nf, 4) if bm.faces else 0.0,
        "poles": poles,
        "pole_ratio": round(sum(poles.values()) / max(len(bm.verts), 1), 4),
        "non_manifold_edges": sum(1 for e in bm.edges if len(e.link_faces) > 2),
        "boundary_edges": sum(1 for e in bm.edges if len(e.link_faces) == 1),
        "wire_edges": sum(1 for e in bm.edges if not e.link_faces),
        "open_chains": len(_chains(bm)),
        "avg_edge_length": round(avg_len, 5),
        "edge_length_cv": round(std_len / avg_len, 3) if avg_len else None,
        "quad_angle_dev_mean_deg": round(sum(angle_dev) / len(angle_dev), 2) if angle_dev else None,
    }

    if reference:
        S = _snapper(reference)
        local = None
        if bm.faces:
            fwd = _sample([f.calc_center_median() for f in bm.faces], samples)
            d = [S.nearest(p)[2] for p in fwd]
            stats["surface_dev_mean_rel"] = round(sum(d) / len(d) / S.diag, 5)
            stats["surface_dev_max_rel"] = round(max(d) / S.diag, 5)

            bm.normal_update()  # the BVH hands out face normals for shape_normal_consistency
            bvh = BVHTree.FromBMesh(bm)
            thr = max(0.5 * avg_len, S.diag * 0.003)
            pts = _sample(S.points, samples)
            uncovered = [p for p in pts if bvh.find_nearest(p)[3] > thr]
            stats["coverage"] = round(1 - len(uncovered) / len(pts), 4)
            stats["uncovered_regions"] = _clusters(uncovered, S.diag / 16, len(pts))
            pairs = _shape_pairs(S, bm, bvh, samples)
            if pairs:
                stats.update(_shape_summary(pairs))
                local = _shape_local(S, pairs, patches)
        else:
            pts, uncovered = _sample(S.points, samples), None
            stats["coverage"] = 0.0
            stats["uncovered_regions"] = [{"center": _r(S.center), "share": 1.0,
                                           "bbox_min": _r(S.lo), "bbox_max": _r(S.hi)}]
        if half:
            sgn = -1.0 if half.strip().startswith("-") else 1.0
            ax = _axis(half)
            c, tol = S.sym_plane(ax), S.diag * 1e-3
            mine = [p for p in pts if (p[ax] - c) * sgn >= -tol]
            unc = [p for p in (uncovered if uncovered is not None else pts) if (p[ax] - c) * sgn >= -tol]
            stats["coverage_half"] = round(1 - len(unc) / max(len(mine), 1), 4)
            half_regions = _clusters(unc, S.diag / 16, max(len(mine), 1))
            other = sum(1 for v in bm.verts if (v.co[ax] - c) * sgn < -tol)
            if other > 0.05 * max(len(bm.verts), 1):  # already mirrored: never hide the other side's gaps
                stats["uncovered_regions_half"] = half_regions
                stats["half_note"] = ("the retopo spans both halves (symmetrized); uncovered_regions covers "
                                      "the whole model — gaps on the other side are asymmetric parts to build")
            else:
                stats["uncovered_regions"] = half_regions
                stats["half_note"] = (f"building the {half} half (plane {'XYZ'[ax]}={c:.4f}); uncovered_regions "
                                      "and shape_local list that half only; `coverage` and the shape_* "
                                      "numbers count the whole model (symmetrize at the end)")
                if local:
                    local = [x for x in local if (x["center"][ax] - c) * sgn >= -tol]
        if local is not None:
            stats["shape_local_median_hausdorff95_rel"] = (
                round(float(np.median([x["hausdorff95_rel"] for x in local])), 5) if local else None)
            stats["shape_local"] = local[:6]
    bm.free()
    return stats


def shape_check(obj: str, reference: str, center: list[float] | None = None, radius: float | None = None,
                view: str | None = None, xy: list[float] | None = None, samples: int = 20000) -> dict:
    """Two-way shape match of `obj` vs `reference` within `radius` (default: 1/10 of the bbox diagonal) of
    `center`, or of the surface point at image coords `xy` of `view`. Both surfaces are sampled densely
    (`samples` points each over the whole model; those inside the sphere count). Returns {center, radius,
    high_samples, retopo_samples, chamfer_rel, hausdorff95_rel, max_dev_rel, normal_consistency, worse, worst}:
    distances relative to the high poly's bbox diagonal as in mesh_stats; `worst` = up to 5 spread-out spots
    deviating most, each {kind, point, dev_rel} (kind "off" = a retopo point off the surface, "missed" = a
    high-poly point the retopo doesn't reach)."""
    S = _snapper(reference)
    if center is None:
        _need(view is not None and xy is not None, "give `center`, or `view` + `xy`")
        center = pick_points(view, [xy], frame=reference)[0]
        _need(center is not None, f"{xy} misses the model in the {view} view")
    c = np.array(center, dtype=float)
    radius = float(radius) if radius else S.diag / 10
    o = _obj(obj)
    bm = bmesh.new()
    bm.from_mesh(o.data)
    try:
        _need(len(bm.faces) > 0, f"{obj} has no faces")
        bm.normal_update()
        pairs = _shape_pairs(S, bm, BVHTree.FromBMesh(bm), samples,
                             keep=lambda pts: np.linalg.norm(pts - c, axis=1) <= radius)
    finally:
        bm.free()
    out = {"center": _r(c), "radius": round(radius, 5),
           "high_samples": int(len(pairs["missed"][1])), "retopo_samples": int(len(pairs["off"][1]))}
    if not len(pairs["missed"][1]):
        return {**out, "note": "no high-poly surface inside the sphere: move `center` onto the model"}
    out.update(_patch_numbers(pairs["off"][1], pairs["missed"][1]))
    cos = np.concatenate([pairs[k][2] for k in ("off", "missed")])
    out["normal_consistency"] = round(float(np.nanmean(cos)), 4) if np.isfinite(cos).any() else None
    spots = sorted(((float(d), k, p) for k in ("off", "missed") for p, d in zip(pairs[k][0], pairs[k][1])),
                   key=lambda x: -x[0])
    worst: list[dict] = []
    for d, k, p in spots:  # greedy: the next worst spot at least radius/4 away from those taken
        if len(worst) == 5 or d <= 0:
            break
        if all(np.linalg.norm(p - np.array(w["point"])) > radius / 4 for w in worst):
            worst.append({"kind": k, "point": _r(p), "dev_rel": round(d, 4)})
    out["worst"] = worst
    return out


_NEAR_REL = 0.02  # samples farther than this (/ diag) are skipped for normal consistency


def _shape_pairs(S: "Snapper", bm, bvh: BVHTree, n: int, keep=None) -> dict | None:
    """Area-sampled points of both surfaces measured to the other one: {"off": retopo -> high poly, "missed":
    high poly -> retopo}, each (points (m, 3), distances / diag (m,), |cos| of the normals (m,), NaN where far).
    `keep(points) -> bool mask` limits the samples (shape_check); None when the retopo has no area."""
    tris = np.array([[l.vert.co[:] for l in t] for t in bm.calc_loop_triangles()])
    retopo = _surface_samples(tris, n, np.random.default_rng(0))
    if not len(retopo[0]):
        return None
    out = {}
    for (pts, nrms), other, kind in ((retopo, S.bvh, "off"), (S.samples(n), bvh, "missed")):
        if keep is not None:
            m = keep(pts)
            pts, nrms = pts[m], nrms[m]
        d, cos = np.full(len(pts), np.inf), np.full(len(pts), np.nan)
        for i, (p, sn) in enumerate(zip(pts, nrms)):
            loc, hn, _, dist = other.find_nearest(Vector(p))
            if loc is None:
                continue
            d[i] = dist / S.diag
            if d[i] < _NEAR_REL:  # a far sample's nearest point is some other part; its normal says nothing
                cos[i] = abs(Vector(sn).dot(hn))
        out[kind] = (pts, d, cos)
    return out


def _shape_summary(pairs: dict) -> dict:
    """Whole-model shape_* numbers of mesh_stats from _shape_pairs."""
    (_, dr, cr), (_, dh, ch) = pairs["off"], pairs["missed"]
    nc = [float(np.nanmean(c)) if np.isfinite(c).any() else 0.0 for c in (cr, ch)]
    return {"shape_chamfer_rel": round(float((dr.mean() + dh.mean()) / 2), 5),
            "shape_hausdorff95_rel": round(float(max(np.percentile(dr, 95), np.percentile(dh, 95))), 5),
            "shape_normal_consistency": round(sum(nc) / 2, 4)}


def _patch_numbers(dr: np.ndarray, dh: np.ndarray) -> dict:
    """Local chamfer / hausdorff95 / max deviation from the retopo -> high (`dr`) and high -> retopo (`dh`)
    distances of one area; a side without samples (nothing built there) counts as missing, not as zero."""
    sides = [d for d in (dr, dh) if len(d)]
    return {"chamfer_rel": round(float(np.mean([d.mean() for d in sides])), 5),
            "hausdorff95_rel": round(float(max(np.percentile(d, 95) for d in sides)), 5),
            "max_dev_rel": round(float(max(d.max() for d in sides)), 4),
            "worse": "off" if len(dr) and len(dh) and dr.mean() > dh.mean() else "missed"}


def _shape_local(S: "Snapper", pairs: dict, k: int) -> list[dict]:
    """mesh_stats' shape_local entries for every patch, worst local hausdorff95 first."""
    hp, dh, _ = pairs["missed"]
    rp, dr, _ = pairs["off"]
    centers, hl, hn = S.patches(len(hp), k)
    rl = np.argmin(((rp[:, None, :] - centers[None]) ** 2).sum(-1), axis=1)
    cams = {v: _camera(S.name, v) for v in VIEW_DIRS}
    out = []
    for j in range(len(centers)):
        mh = hl == j
        if not mh.any():
            continue
        pts = hp[mh]
        c, n = pts.mean(0), hn[mh].sum(0)
        view = max(VIEW_DIRS, key=lambda v: float(np.dot(n, VIEW_DIRS[v].normalized())))
        loc, rot, scale, _ = cams[view]
        rel = Vector(c) - loc
        xy = [0.5 + rel.dot(rot @ Vector((1, 0, 0))) / scale, 0.5 - rel.dot(rot @ Vector((0, 1, 0))) / scale]
        out.append({"patch": j, "center": _r(c), "view": view, "xy": [round(x, 3) for x in xy],
                    "area_share": round(float(mh.mean()), 4), **_patch_numbers(dr[rl == j], dh[mh]),
                    "bbox_min": _r(pts.min(0)), "bbox_max": _r(pts.max(0))})
    return sorted(out, key=lambda x: -x["hausdorff95_rel"])


def _surface_samples(tris: np.ndarray, n: int, rng) -> tuple[np.ndarray, np.ndarray]:
    """`n` area-weighted random points on triangles `tris` (m, 3, 3) and their unit face normals."""
    if not len(tris):
        return np.empty((0, 3)), np.empty((0, 3))
    e1, e2 = tris[:, 1] - tris[:, 0], tris[:, 2] - tris[:, 0]
    cr = np.cross(e1, e2)
    ar = np.linalg.norm(cr, axis=1)
    live = np.flatnonzero(ar > 0)
    if not len(live):
        return np.empty((0, 3)), np.empty((0, 3))
    idx = rng.choice(live, size=n, p=ar[live] / ar[live].sum())
    u, v = rng.random(n), rng.random(n)
    flip = u + v > 1
    u[flip], v[flip] = 1 - u[flip], 1 - v[flip]
    pts = tris[idx, 0] + e1[idx] * u[:, None] + e2[idx] * v[:, None]
    return pts, cr[idx] / ar[idx, None]


# --------------------------------------------------------------------------- #
# Rendering / picking (for the planner / executor / critic VLMs)
# --------------------------------------------------------------------------- #

def render_views(
    out_dir: str,
    prefix: str = "view",
    views: list[str] | None = None,
    frame: str = "HighPoly",
    show: list[str] | None = None,
    retopo: str | None = None,
    target: str | None = None,
    resolution: int = 768,
    grid: bool = True,
) -> list[str]:
    """Orthographic workbench renders, always framed on `frame` so pixel
    coordinates are stable across calls (see `pick_points`).

    `show`: meshes drawn in light gray (usually the high poly).
    `retopo`: drawn on top as blue faces, black interior edges and ORANGE open
    edges (where the mesh can still grow), offset slightly off `target`.
    `grid`: overlay faint red lines every 0.1 of the image (bold at 0.5) and
    save as JPEG (what the VLMs get); without grid a clean PNG is written.
    """
    views = views or ["front", "left", "three_quarter"]
    show = show if show is not None else [frame]
    os.makedirs(out_dir, exist_ok=True)
    scene, rnd = bpy.context.scene, bpy.context.scene.render
    shading = scene.display.shading

    # Snapshot everything we touch so UI-mode scenes come back unchanged.
    saved_hide = {o.name: o.hide_render for o in bpy.data.objects}
    saved_color = {o.name: tuple(o.color) for o in bpy.data.objects}
    saved = dict(camera=scene.camera, engine=rnd.engine, rx=rnd.resolution_x, ry=rnd.resolution_y,
                 pct=rnd.resolution_percentage, film=rnd.film_transparent,
                 fmt=rnd.image_settings.file_format, filepath=rnd.filepath, light=shading.light,
                 color_type=shading.color_type, cavity=shading.show_cavity, world=scene.world,
                 world_color=tuple(scene.world.color) if scene.world else None)
    temp: list = []
    paths = []
    try:
        for o in bpy.data.objects:
            o.hide_render = o.name not in show
            if o.name in show:
                o.color = (0.78, 0.78, 0.78, 1)

        radius = max(bounds(frame)["diag"] / 2, 1e-4)  # same clamp as _camera
        if retopo:
            temp += _retopo_display(_obj(retopo), _snapper(target or frame), radius)

        cam_data = bpy.data.cameras.new("__cam")
        temp.append(cam_data)
        cam_data.type = "ORTHO"
        # The camera sits at 10*radius, so the model lies within [9r, 11r].
        cam_data.clip_start = radius * 0.5
        cam_data.clip_end = radius * 30
        cam = bpy.data.objects.new("__cam", cam_data)
        temp.insert(0, cam)
        scene.collection.objects.link(cam)
        scene.camera = cam

        rnd.engine = "BLENDER_WORKBENCH"
        rnd.resolution_x = rnd.resolution_y = resolution
        rnd.resolution_percentage = 100
        rnd.film_transparent = False
        rnd.image_settings.file_format = "PNG"
        shading.light = "STUDIO"
        shading.color_type = "OBJECT"
        shading.show_cavity = True
        if scene.world is None:
            scene.world = bpy.data.worlds.new("__world")
            temp.append(scene.world)
        scene.world.color = (1, 1, 1)

        for v in views:
            loc, rot, scale, _ = _camera(frame, v)
            cam.location, cam.rotation_euler, cam_data.ortho_scale = loc, rot.to_euler(), scale
            path = os.path.join(out_dir, f"{prefix}_{v}.png")
            scene.render.filepath = path
            bpy.ops.render.render(write_still=True)
            if grid:
                jpg = path[:-4] + ".jpg"
                grid_overlay(path, jpg)
                os.remove(path)
                path = jpg
            paths.append(path)
    finally:
        scene.camera = saved["camera"]
        scene.world = saved["world"]
        if saved["world"] is not None and saved["world_color"] is not None:
            saved["world"].color = saved["world_color"]
        rnd.engine, rnd.resolution_x, rnd.resolution_y = saved["engine"], saved["rx"], saved["ry"]
        rnd.resolution_percentage, rnd.film_transparent = saved["pct"], saved["film"]
        rnd.image_settings.file_format, rnd.filepath = saved["fmt"], saved["filepath"]
        shading.light, shading.color_type, shading.show_cavity = saved["light"], saved["color_type"], saved["cavity"]
        for id_ in temp:
            if isinstance(id_, bpy.types.Object):
                bpy.data.objects.remove(id_, do_unlink=True)
        for id_ in temp:
            if isinstance(id_, bpy.types.Mesh):
                bpy.data.meshes.remove(id_)
            elif isinstance(id_, bpy.types.Curve):
                bpy.data.curves.remove(id_)
            elif isinstance(id_, bpy.types.Camera):
                bpy.data.cameras.remove(id_)
            elif isinstance(id_, bpy.types.World):
                bpy.data.worlds.remove(id_)
        for name, h in saved_hide.items():
            if name in bpy.data.objects:
                bpy.data.objects[name].hide_render = h
                bpy.data.objects[name].color = saved_color[name]
    return paths


def grid_overlay(src: str, dst: str, step: float = 0.1) -> str:
    """Draw faint red reference lines every `step` of width/height (bold at
    0.5), origin top-left, so a VLM can read normalized image coordinates."""
    img = bpy.data.images.load(src, check_existing=False)
    try:
        return _grid_overlay(img, dst, step)
    finally:
        bpy.data.images.remove(img)


def pick_points(view: str, xy: list[list[float]], frame: str = "HighPoly",
                target: str | None = None) -> list[list[float] | None]:
    """Normalized image coords (0..1, origin top-left) of a `render_views`
    image -> 3D points on the surface of `target` (None where the ray misses)."""
    S = _snapper(target or frame)
    loc, rot, scale, _ = _camera(frame, view)
    right, up, fwd = rot @ Vector((1, 0, 0)), rot @ Vector((0, 1, 0)), rot @ Vector((0, 0, -1))
    out = []
    for x, y in xy:
        origin = loc + right * (x - 0.5) * scale + up * (0.5 - y) * scale
        hit = S.bvh.ray_cast(origin, fwd, scale * 50)
        out.append(_r(hit[0]) if hit[0] is not None else None)
    return out


# --------------------------------------------------------------------------- #
# Chains
# --------------------------------------------------------------------------- #

def chains(obj: str, limit: int = 25) -> list[dict]:
    """Open chains (boundaries of the quad surface + loose loops)."""
    o = _obj(obj)
    bm = bmesh.new()
    bm.from_mesh(o.data)
    out = _chain_summary(bm, _chains(bm), limit)
    bm.free()
    return out


def chain_points(obj: str, chain) -> dict:
    """Ordered vertex positions of one chain; list indices are what `vrange`
    (extrude_chain) and `a_range` / `b_range` (bridge_chains) refer to."""
    o = _obj(obj)
    bm = bmesh.new()
    bm.from_mesh(o.data)
    vs, closed = _chain_ref(bm, chain)
    out = {"closed": closed, "n_verts": len(vs), "points": [_r(v.co) for v in vs]}
    bm.free()
    return out


# --------------------------------------------------------------------------- #
# Build ops: key loops
# --------------------------------------------------------------------------- #

def add_loop(obj: str, target: str, n: int, closed: bool = True, points=None,
             view: str | None = None, xy=None, frame: str | None = None) -> dict:
    """Edge loop/chain with `n` evenly spaced verts through the given 3D points
    (or image points `xy` in `view`, a render framed on `frame`, default
    `target`), snapped to the surface."""
    lo = 3 if closed else 2
    _need(n >= lo, f"n must be >= {lo} for {'a closed loop' if closed else 'an open chain'}, got {n}")
    S = _snapper(target)
    pts, missed = _resolve_points(points, view, xy, frame or target, target)
    pts = [S.nearest(p)[0] for p in pts]
    pts = [S.nearest(p)[0] for p in _resample(pts, n, closed)]
    with _edit(obj) as bm:
        _add_chain(bm, pts, closed)
    return _report(obj, added_verts=n, **_missed_note(missed, xy))


def add_contour(obj: str, target: str, plane_co, plane_no, n: int) -> dict:
    """Slice the high poly with a plane and add the cross-section nearest
    `plane_co` as an n-vertex edge loop (classic Contours tool: limbs, torso,
    neck, fingers...)."""
    _need(n >= 2, f"n must be >= 2, got {n}")
    co, no = Vector(plane_co), Vector(plane_no).normalized()
    t = _obj(target)
    bm2 = bmesh.new()
    bm2.from_object(t, bpy.context.evaluated_depsgraph_get())
    bm2.transform(t.matrix_world)
    res = bmesh.ops.bisect_plane(bm2, geom=bm2.verts[:] + bm2.edges[:] + bm2.faces[:],
                                 dist=1e-7, plane_co=co, plane_no=no)
    cut = {e for e in res["geom_cut"] if isinstance(e, bmesh.types.BMEdge)}
    loops = _walk(cut)
    if not loops:
        bm2.free()
        raise ValueError("plane does not intersect the high poly")
    vs, closed = min(loops, key=lambda l: min((v.co - co).length for v in l[0]))
    raw = [v.co.copy() for v in vs]
    bm2.free()
    _need(not closed or n >= 3, f"the cross-section is a closed loop; n must be >= 3, got {n}")
    if closed:
        raw = _orient_loop(raw, no)
    S = _snapper(target)
    pts = [S.nearest(p)[0] for p in _resample(raw, n, closed)]
    with _edit(obj) as bm:
        _add_chain(bm, pts, closed)
    return _report(obj, added_verts=n, contour_closed=closed,
                   contour_length=round(_polylen(raw, closed), 4))


def add_ring(obj: str, target: str, n: int, radius: float, center=None,
             view: str | None = None, xy=None, radius2: float | None = None,
             axis=None, frame: str | None = None) -> dict:
    """Circular/elliptic loop on the surface around a point (eyes, mouth,
    nostrils, sockets...), given as `center` or as one image point `xy` in
    `view` (a render framed on `frame`, default `target`). `axis` orients
    `radius` (major axis) in the tangent plane; `radius2` is the minor radius
    (defaults to `radius`)."""
    _need(n >= 3, f"n must be >= 3, got {n}")
    S = _snapper(target)
    c = Vector(center) if center is not None else _resolve_points(None, view, xy, frame or target, target)[0][0]
    loc = S.nearest(c)[0]
    nrm = S.normal(loc, max(radius, radius2 or 0))
    ref = Vector(axis) if axis is not None else Vector((1, 0, 0))
    u = ref - nrm * ref.dot(nrm)
    if u.length < 1e-6:
        u = nrm.orthogonal()
    u.normalize()
    v = nrm.cross(u)
    r2 = radius2 or radius
    pts = []
    for i in range(n):
        a = 2 * math.pi * i / n
        p = loc + u * radius * math.cos(a) + v * r2 * math.sin(a)
        pts.append(S.along(p, nrm, max(radius, r2) * 2)[0])
    with _edit(obj) as bm:
        _add_chain(bm, pts, True)
    return _report(obj, added_verts=n, center=_r(loc))


def add_strip(obj: str, target: str, n_segments: int, width: float, points=None,
              view: str | None = None, xy=None, frame: str | None = None) -> dict:
    """PolyStrips: a 1-quad-wide strip following a surface path (eyebrows,
    jaw line, muscle flow, panel borders...), given as 3D `points` or as image
    points `xy` in `view` (a render framed on `frame`, default `target`)."""
    _need(n_segments >= 1, f"n_segments must be >= 1, got {n_segments}")
    _need(width > 0, f"width must be > 0, got {width}")
    S = _snapper(target)
    path, missed = _resolve_points(points, view, xy, frame or target, target)
    path = [S.nearest(p)[0] for p in path]
    path = [S.nearest(p)[0] for p in _resample(path, n_segments + 1, False)]
    with _edit(obj) as bm:
        left, right = [], []
        k = len(path)
        for i, p in enumerate(path):
            t = (path[min(i + 1, k - 1)] - path[max(i - 1, 0)]).normalized()
            side = S.normal(p, width).cross(t).normalized()
            left.append(bm.verts.new(S.nearest(p + side * width / 2)[0]))
            right.append(bm.verts.new(S.nearest(p - side * width / 2)[0]))
        for i in range(k - 1):
            _face(bm, [left[i], left[i + 1], right[i + 1], right[i]], S)
    return _report(obj, added_faces=n_segments, **_missed_note(missed, xy))


# --------------------------------------------------------------------------- #
# Build ops: grow quads
# --------------------------------------------------------------------------- #

def extrude_chain(obj: str, target: str, chain, steps: int = 1, distance: float | None = None,
                  vrange: list[int] | None = None, toward=None, flip: bool = False, smooth: int = 2) -> dict:
    """Grow `steps` rows of quads from a chain (or a [i, j] sub-range of it),
    sliding along the surface perpendicular to the chain. Boundaries grow away
    from their existing faces. `toward` (a point the new rows should move
    towards) only applies to chains without faces; without it, loose closed
    rings grow outward and loose open chains to an arbitrary side. `flip`
    reverses whichever side was chosen.
    `distance` defaults to the chain's mean edge length (square quads).
    `smooth`: Taubin smoothing passes along each new row (keeps rows grown
    from jagged/irregular boundaries even; open-row ends stay fixed; skipped
    for rows of < 12 (closed) / < 5 (open) verts)."""
    _need(steps >= 1, f"steps must be >= 1, got {steps}")
    S = _snapper(target)
    added = 0
    with _edit(obj) as bm:
        vs, closed = _chain_ref(bm, chain)
        if vrange:
            vs, closed = _subrange(vs, closed, vrange), False
        k = len(vs)
        nseg = k if closed else k - 1
        dist = distance or sum((vs[i].co - vs[(i + 1) % k].co).length for i in range(nseg)) / nseg
        sign = None
        for _ in range(steps):
            dirs = []
            for i, v in enumerate(vs):
                a = vs[i - 1].co if closed else vs[max(i - 1, 0)].co
                b = vs[(i + 1) % k].co if closed else vs[min(i + 1, k - 1)].co
                dirs.append(S.normal(v.co, dist).cross((b - a).normalized()).normalized())
            if sign is None:
                votes = 0
                for i in range(nseg):
                    j = (i + 1) % k
                    e = bm.edges.get((vs[i], vs[j]))
                    if e and e.link_faces:
                        mid = (vs[i].co + vs[j].co) / 2
                        votes += 1 if (dirs[i] + dirs[j]).dot(e.link_faces[0].calc_center_median() - mid) < 0 else -1
                if votes == 0 and toward is not None:
                    tw = Vector(toward)
                    votes = sum(1 if d.dot(tw - v.co) > 0 else -1 for d, v in zip(dirs, vs))
                elif votes == 0 and closed:  # loose ring: default outward
                    cen = sum((v.co for v in vs), Vector()) / k
                    votes = sum(1 if d.dot(v.co - cen) > 0 else -1 for d, v in zip(dirs, vs))
                sign = -1 if votes < 0 else 1
                if flip:
                    sign = -sign
            P0 = [S.nearest(v.co + d * sign * dist)[0] for v, d in zip(vs, dirs)]
            P = list(P0)
            # Small rows: their own shape is "high frequency" for Taubin and would shrink.
            passes = max(0, smooth) if ((closed and k >= 12) or (not closed and k >= 5)) else 0
            for _ in range(passes):
                for lam in (0.5, -0.53):  # Taubin: smooth without shrinking the row
                    Q = list(P)
                    for i in range(k):
                        if not closed and i in (0, k - 1):
                            continue
                        L = (P[i - 1] + P[(i + 1) % k]) * 0.5 - P[i]
                        nn = S.nearest(P[i])[1]
                        L = L - nn * L.dot(nn)  # slide along the surface only (never through thin parts)
                        Q[i] = P[i] + L * lam
                    P = [S.nearest(q)[0] for q in Q]
            # A vertex that lost too much forward progress keeps its unsmoothed spot.
            P = [p if (p - v.co).dot(d * sign) >= 0.5 * dist else p0
                 for p, p0, v, d in zip(P, P0, vs, dirs)]
            new = [bm.verts.new(p) for p in P]
            for i in range(nseg):
                j = (i + 1) % k
                added += _face(bm, [vs[i], vs[j], new[j], new[i]], S) is not None
            vs = new
    return _report(obj, added_faces=added)


def bridge_chains(obj: str, target: str, a, b, a_range: list[int] | None = None,
                  b_range: list[int] | None = None, cuts: int = 0) -> dict:
    """Connect two chains (or sub-ranges) with quads; `cuts` inserts
    intermediate loops (snapped) so long gaps still get square-ish quads.
    Both sides need the same vertex count."""
    _need(cuts >= 0, f"cuts must be >= 0, got {cuts}")
    S = _snapper(target)
    added = skipped = 0
    with _edit(obj) as bm:
        A, ca = _chain_ref(bm, a)
        B, cb = _chain_ref(bm, b)
        if a_range:
            A, ca = _subrange(A, ca, a_range), False
        if b_range:
            B, cb = _subrange(B, cb, b_range), False
        if A == B:
            raise ValueError("a and b are the same chain; give a_range/b_range for a zipper")
        if ca != cb:
            raise ValueError("cannot bridge a closed loop with an open chain; use ranges")
        if len(A) != len(B):
            raise ValueError(f"vertex counts differ ({len(A)} vs {len(B)}); bridge sub-ranges with "
                             "equal counts, or rebuild one side with a matching count")
        n, closed = len(A), ca
        if closed:
            best = min(((sum((A[i].co - B[(o + s * i) % n].co).length for i in range(n)), o, s)
                        for o in range(n) for s in (1, -1)), key=lambda x: x[0])
            _, o, s = best
            B = [B[(o + s * i) % n] for i in range(n)]
        elif (A[0].co - B[0].co).length + (A[-1].co - B[-1].co).length > \
                (A[0].co - B[-1].co).length + (A[-1].co - B[0].co).length:
            B = B[::-1]
        rows = [A]
        for c in range(1, cuts + 1):
            t = c / (cuts + 1)
            # A vertex shared by both sides (zipper end) stays a single vertex.
            rows.append([p if p is q else bm.verts.new(S.nearest(p.co.lerp(q.co, t))[0])
                         for p, q in zip(A, B)])
        rows.append(B)
        tris = 0
        for r0, r1 in zip(rows, rows[1:]):
            for i in range(n if closed else n - 1):
                j = (i + 1) % n
                cell = list(dict.fromkeys([r0[i], r0[j], r1[j], r1[i]]))  # zipper apex: drop the repeat
                f = _face(bm, cell, S) if len(cell) >= 3 else None
                added += f is not None
                skipped += f is None
                tris += f is not None and len(cell) == 3
    extra = {"apex_triangles": tris, "note": "zipper apex closed with triangles; fix with a pole "
             "(e.g. delete_region + add_quad) if quads-only is required"} if tris else {}
    return _report(obj, added_faces=added, skipped_degenerate=skipped, **extra)


def fill_chain(obj: str, target: str, chain, span: int | None = None, offset: int = 0) -> dict:
    """Fill a closed chain (hole) with a quad grid patch (Coons patch).
    Needs an even vertex count n; the patch is span x (n/2 - span).
    `offset` rotates where the patch corners sit on the loop."""
    S = _snapper(target)
    with _edit(obj) as bm:
        vs, closed = _chain_ref(bm, chain)
        n = len(vs)
        if not closed:
            raise ValueError("fill_chain needs a closed chain")
        if n % 2 or n < 4:
            raise ValueError(f"loop has {n} verts; need an even count >= 4 "
                             "(add/remove a quad on the border first)")
        L = vs[offset % n:] + vs[:offset % n]
        half = n // 2
        a = span or max(1, round(half / 2))
        bb = half - a
        if bb < 1:
            raise ValueError(f"span {a} too large for loop of {n}")
        bottom = L[0:a + 1]
        right = L[a:a + bb + 1]
        top = L[a + bb:2 * a + bb + 1][::-1]
        left = (L[2 * a + bb:] + [L[0]])[::-1]
        P = lambda v: v.co  # noqa: E731
        c00, ca0, c0b, cab = P(bottom[0]), P(bottom[a]), P(top[0]), P(top[a])
        G = [[None] * (bb + 1) for _ in range(a + 1)]
        for i in range(a + 1):
            G[i][0], G[i][bb] = bottom[i], top[i]
        for j in range(bb + 1):
            G[0][j], G[a][j] = left[j], right[j]
        for i in range(1, a):
            for j in range(1, bb):
                u, v = i / a, j / bb
                p = ((1 - v) * P(bottom[i]) + v * P(top[i]) + (1 - u) * P(left[j]) + u * P(right[j])
                     - ((1 - u) * (1 - v) * c00 + u * (1 - v) * ca0 + (1 - u) * v * c0b + u * v * cab))
                G[i][j] = bm.verts.new(S.nearest(p)[0])
        added = 0
        for i in range(a):
            for j in range(bb):
                added += _face(bm, [G[i][j], G[i + 1][j], G[i + 1][j + 1], G[i][j + 1]], S) is not None
    return _report(obj, added_faces=added, patch=f"{a}x{bb}")


def add_quad(obj: str, target: str, points, snap_dist: float | None = None) -> dict:
    """PolyPen: one quad from 4 points; each point reuses an existing retopo
    vertex within `snap_dist`, otherwise a new vertex is snapped to the surface."""
    if len(points) != 4:
        raise ValueError("add_quad needs exactly 4 points")
    S = _snapper(target)
    with _edit(obj) as bm:
        sd = snap_dist or 0.35 * (_avg_edge_len(bm) or S.diag * 0.02)
        kd = _kd(bm)
        existing = list(bm.verts)  # kd indices; bm.verts[i] goes stale after verts.new()
        vs, reused = [], 0
        for p in points:
            p = Vector(p)
            if kd is not None:
                _, idx, d = kd.find(p)
                if d <= sd:
                    vs.append(existing[idx])
                    reused += 1
                    continue
            vs.append(bm.verts.new(S.nearest(p)[0]))
        if _face(bm, vs, S) is None:
            raise ValueError("degenerate quad (points snapped to the same vertex)")
    return _report(obj, reused_verts=reused)


# --------------------------------------------------------------------------- #
# Build ops: edit / cleanup
# --------------------------------------------------------------------------- #

def merge_by_distance(obj: str, dist: float | None = None) -> dict:
    """Weld open-chain verts (boundary / wire) to nearby open-chain verts of
    *other* edges/faces — i.e. zip seams between separately built patches.
    Verts already sharing an edge or face are never merged (no collapsed quads)."""
    with _edit(obj) as bm:
        d = dist or 0.3 * (_avg_edge_len(bm) or 1e-4)
        cand = [v for v in bm.verts if v.is_boundary or not v.link_faces]
        targetmap: dict = {}
        if cand:
            kd = KDTree(len(cand))
            for i, v in enumerate(cand):
                kd.insert(v.co, i)
            kd.balance()
            # Local cap: never weld farther than half a vertex's own shortest
            # edge (blocks i / i+2 on a small dense loop; real seam gaps pass).
            cap = [0.5 * min((e.calc_length() for e in v.link_edges), default=float("inf")) for v in cand]
            pairs = sorted((dd, i, j) for i, v in enumerate(cand)
                           for _, j, dd in kd.find_range(v.co, d) if j > i and dd < min(cap[i], cap[j]))
            # Closest-first clustering: two clusters join only if no member of
            # one touches (edge/face) a member of the other. Adjacent verts can
            # never collapse together, yet 3+ patches meeting at one corner
            # all weld in a single call.
            near = [{e.other_vert(v) for e in v.link_edges} | {u for f in v.link_faces for u in f.verts}
                    for v in cand]
            parent = list(range(len(cand)))
            members = {i: {i} for i in range(len(cand))}
            reach = {i: set(near[i]) for i in range(len(cand))}

            def find(x):
                while parent[x] != x:
                    parent[x] = parent[parent[x]]
                    x = parent[x]
                return x
            for _, i, j in pairs:
                ri, rj = find(i), find(j)
                if ri == rj:
                    continue
                mi, mj = {cand[m] for m in members[ri]}, {cand[m] for m in members[rj]}
                if reach[ri] & mj or reach[rj] & mi:
                    continue
                if any((a.co - b.co).length > d for a in mi for b in mj):  # complete linkage: no creeping
                    continue
                parent[rj] = ri
                members[ri] |= members.pop(rj)
                reach[ri] |= reach.pop(rj)
            for root, ms in members.items():
                for m in ms:
                    if m != root:
                        targetmap[cand[m]] = cand[root]
            bmesh.ops.weld_verts(bm, targetmap=targetmap)
    return _report(obj, merged_verts=len(targetmap), dist=round(d, 6))


def move_vertex(obj: str, target: str, near, to) -> dict:
    """Move the retopo vertex nearest `near` to `to` (snapped)."""
    S = _snapper(target)
    with _edit(obj) as bm:
        bm.verts.ensure_lookup_table()
        _, idx, d = _kd(bm).find(Vector(near))
        bm.verts[idx].co = S.nearest(to)[0]
    return _report(obj, moved_from_dist=round(d, 5))


def delete_region(obj: str, center, radius: float) -> dict:
    """Delete faces (and loose verts/edges) inside a sphere to rebuild it."""
    c = Vector(center)
    with _edit(obj) as bm:
        faces = [f for f in bm.faces if (f.calc_center_median() - c).length <= radius]
        bmesh.ops.delete(bm, geom=faces, context="FACES")
        loose = [v for v in bm.verts if not v.link_faces and (v.co - c).length <= radius]
        bmesh.ops.delete(bm, geom=loose, context="VERTS")
    return _report(obj, deleted_faces=len(faces), deleted_loose_verts=len(loose))


def relax(obj: str, target: str, iterations: int = 5, factor: float = 0.5,
          center=None, radius: float | None = None) -> dict:
    """Laplacian relax interior verts (optionally inside a sphere), snapping
    back to the surface every iteration. Open-chain verts stay put."""
    S = _snapper(target)
    with _edit(obj) as bm:
        verts = [v for v in bm.verts if v.link_faces and not v.is_boundary]
        if center is not None and radius:
            c = Vector(center)
            verts = [v for v in verts if (v.co - c).length <= radius]
        for _ in range(iterations):
            bmesh.ops.smooth_vert(bm, verts=verts, factor=factor,
                                  use_axis_x=True, use_axis_y=True, use_axis_z=True)
            for v in verts:
                v.co = S.nearest(v.co)[0]
    return _report(obj, relaxed_verts=len(verts))


def symmetrize(obj: str, target: str, axis: str = "X", keep: str = "positive",
               threshold: float | None = None, plane: float | None = None) -> dict:
    """Mirror the kept half onto the other side (quad-preserving: nothing is
    bisected). The mirror plane defaults to the high poly's estimated symmetry
    plane on `axis` (see Snapper.sym_plane). Verts within `threshold` of the plane snap onto it and
    weld with their mirror; the mirrored half is snapped to `target`; faces
    reaching past the plane are dropped and reported."""
    ax = _axis(axis)
    k = str(keep).strip().lower().replace("xyz"[ax], "")  # "+x" / "-x" style keep values
    if k in ("positive", "pos", "+", "plus"):
        sgn = 1.0
    elif k in ("negative", "neg", "-", "minus"):
        sgn = -1.0
    else:
        raise ValueError(f"keep must be 'positive' or 'negative', got {keep!r}")
    S = _snapper(target)
    # Round to float32 (mesh storage precision) so "on the plane" tests agree.
    c = Vector((S.sym_plane(ax) if plane is None else float(plane), 0.0, 0.0))[0]
    eps = 1e-6 * max(S.diag, 1e-6)
    with _edit(obj) as bm:
        thr = threshold or 0.15 * (_avg_edge_len(bm) or 1e-4)
        for v in bm.verts:
            if abs(v.co[ax] - c) <= thr:
                v.co[ax] = c
        side = lambda v: (v.co[ax] - c) * sgn  # noqa: E731  (>0 kept, <0 dropped)
        on_plane = lambda v: abs(v.co[ax] - c) <= eps  # noqa: E731
        drop = [f for f in bm.faces if any(side(v) < -eps for v in f.verts)]
        # Faces wholly on the other side are expected to go (the mirror copy
        # replaces them); only faces straddling the plane are really lost.
        straddle = sum(1 for f in drop if any(side(v) > eps for v in f.verts))
        replaced = len(drop) - straddle
        bmesh.ops.delete(bm, geom=drop, context="FACES_ONLY")
        bmesh.ops.delete(bm, geom=[v for v in bm.verts if side(v) < -eps], context="VERTS")
        bmesh.ops.delete(bm, geom=[v for v in bm.verts if not v.link_edges], context="VERTS")
        if not bm.verts:
            raise ValueError(f"nothing on the {keep} side of the plane {axis}={c:.4f} to mirror")
        # Faces straddling the plane collapse when their verts snap onto it;
        # drop only those (faces the weld doesn't touch keep their identity).
        pre = {f for f in bm.faces if len(f.verts) < 4}
        bmesh.ops.remove_doubles(bm, verts=[v for v in bm.verts if on_plane(v)], dist=thr * 0.5)
        collapsed = [f for f in bm.faces if len(f.verts) < 4 and f not in pre]
        bmesh.ops.delete(bm, geom=collapsed, context="FACES_ONLY")
        straddle += len(collapsed)
        dup = bmesh.ops.duplicate(bm, geom=bm.verts[:] + bm.edges[:] + bm.faces[:])["geom"]
        for v in (g for g in dup if isinstance(g, bmesh.types.BMVert)):
            v.co[ax] = 2 * c - v.co[ax]
            if not on_plane(v):
                v.co = S.nearest(v.co)[0]  # the high poly may not be exactly symmetric
        bmesh.ops.reverse_faces(bm, faces=[g for g in dup if isinstance(g, bmesh.types.BMFace)])
        bmesh.ops.remove_doubles(bm, verts=[v for v in bm.verts if on_plane(v)], dist=thr * 0.5)
    return _report(obj, mirror_plane=f"{'XYZ'[ax]}={c:.4f}",
                   replaced_faces_on_mirrored_side=replaced,  # expected: rebuilt from the kept side
                   lost_faces_straddling_plane=straddle,       # genuinely removed (crossed the plane)
                   note="the whole other half is replaced by a mirror of the kept half; only "
                        "lost_faces_straddling_plane are real losses (rebuild them along the seam if > 0)")


# --------------------------------------------------------------------------- #
# Checkpoints (cheap undo for the agent)
# --------------------------------------------------------------------------- #

def checkpoint(obj: str, tag: str) -> str:
    """Snapshot `obj`'s mesh under `tag` (overwrites an existing one). Returns
    the key "<obj>:<tag>". Checkpoints live until reset_scene."""
    o = _obj(obj)
    key = f"{o.name}:{tag}"
    if key in _CHECKPOINTS:
        bpy.data.meshes.remove(_CHECKPOINTS[key])
    snap = o.data.copy()
    snap.use_fake_user = True
    _CHECKPOINTS[key] = snap
    return key


def rollback(obj: str, tag: str) -> str:
    """Replace `obj`'s mesh with a copy of checkpoint `tag` (the checkpoint
    stays reusable). Returns the key; KeyError lists the known checkpoints."""
    o = _obj(obj)
    key = f"{o.name}:{tag}"
    if key not in _CHECKPOINTS:
        raise KeyError(f"no checkpoint {key}; have {list(_CHECKPOINTS)}")
    old = o.data
    o.data = _CHECKPOINTS[key].copy()
    o.data.use_fake_user = False
    if old.users == 0:
        bpy.data.meshes.remove(old)
    return key


def list_checkpoints() -> list[str]:
    """Keys ("<obj>:<tag>") of all checkpoints. Inspection only; the agent doesn't use it."""
    return list(_CHECKPOINTS)


# --------------------------------------------------------------------------- #
# internals
# --------------------------------------------------------------------------- #

class Snapper:
    """BVH of a mesh in world space: nearest-point and ray snapping."""

    def __init__(self, o: bpy.types.Object):
        bm = bmesh.new()
        bm.from_object(o, bpy.context.evaluated_depsgraph_get())
        bm.transform(o.matrix_world)
        bm.normal_update()  # transform() moves verts but leaves stale face normals
        self.bvh = BVHTree.FromBMesh(bm)
        self.areas = [f.calc_area() for f in bm.faces]  # BVH hit index == face index
        self.points = [v.co.copy() for v in bm.verts]
        lo = Vector((min(p.x for p in self.points), min(p.y for p in self.points), min(p.z for p in self.points)))
        hi = Vector((max(p.x for p in self.points), max(p.y for p in self.points), max(p.z for p in self.points)))
        self.lo, self.hi = lo, hi
        self.center, self.diag = (lo + hi) / 2, (hi - lo).length
        self.key = _snap_key(o)
        self.name = o.name
        self._sym: dict[int, float] = {}  # sym_plane cache per axis
        self._samples: dict[int, tuple[np.ndarray, np.ndarray]] = {}  # samples() cache per count
        self._patches: dict[tuple[int, int], tuple] = {}  # patches() cache per (count, k)
        bm.free()

    def nearest(self, p) -> tuple[Vector, Vector, float]:
        loc, nrm, _, d = self.bvh.find_nearest(Vector(p))
        return loc, nrm, d

    def samples(self, n: int) -> tuple[np.ndarray, np.ndarray]:
        """`n` area-weighted points on the surface (world space) and their face normals; fixed seed, cached."""
        if n not in self._samples:
            o = bpy.data.objects[self.name]
            eo = o.evaluated_get(bpy.context.evaluated_depsgraph_get())  # same geometry the BVH was built from
            me = eo.to_mesh()
            try:
                me.calc_loop_triangles()
                co = np.empty(len(me.vertices) * 3)
                me.vertices.foreach_get("co", co)
                tri = np.empty(len(me.loop_triangles) * 3, dtype=np.int32)
                me.loop_triangles.foreach_get("vertices", tri)
            finally:
                eo.to_mesh_clear()
            m = np.array(o.matrix_world)
            co = co.reshape(-1, 3) @ m[:3, :3].T + m[:3, 3]
            self._samples[n] = _surface_samples(co[tri.reshape(-1, 3)], n, np.random.default_rng(1))
        return self._samples[n]

    def patches(self, n: int, k: int) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
        """Split samples(n) into k patches of about equal area (k-means from a farthest-point start; fixed, so
        ids are stable while the mesh is). -> (centers (k', 3), label per sample, sample normals)."""
        if (n, k) not in self._patches:
            pts, nrm = self.samples(n)
            k = max(1, min(k, len(pts)))
            idx = [0]
            d = ((pts - pts[0]) ** 2).sum(1)
            for _ in range(k - 1):
                idx.append(int(d.argmax()))
                d = np.minimum(d, ((pts - pts[idx[-1]]) ** 2).sum(1))
            centers = pts[idx]
            for _ in range(10):
                lab = np.argmin(((pts[:, None, :] - centers[None]) ** 2).sum(-1), axis=1)
                centers = np.array([pts[lab == j].mean(0) if (lab == j).any() else centers[j] for j in range(k)])
            lab = np.argmin(((pts[:, None, :] - centers[None]) ** 2).sum(-1), axis=1)
            self._patches[(n, k)] = (centers, lab, nrm)
        return self._patches[(n, k)]

    def normal(self, p, radius: float) -> Vector:
        """Area-weighted surface normal around p, robust on detailed sculpts:
        - faces roughly opposite the nearest face (the other shell of a thin
          part: ears, cloth, wings) are ignored, so they can't cancel/flip it;
        - both walls of a sharp crease (down to ~60 deg) still count, giving
          the bisector instead of jumping between walls;
        - a nearest face that disagrees with most of the area around it (a
          flipped micro-face in a scan) is treated as an outlier."""
        p = Vector(p)
        _, n0, i0, d0 = self.bvh.find_nearest(p)
        cap = math.pi * radius * radius  # one huge face can't outweigh the whole disc
        tol = max(0.1 * radius, 1e-6)    # "same depth" as the nearest face
        same, opp, strict = Vector(), Vector(), Vector()
        a_same = a_opp_near = 0.0
        for _, hn, idx, d in self.bvh.find_nearest_range(p, radius):
            a, c = min(self.areas[idx], cap), hn.dot(n0)
            if c > -0.55:
                same += hn * a
                a_same += a
            else:
                opp += hn * a
                if d <= d0 + tol:  # not a separate shell further away (thin part's back, a ledge)
                    a_opp_near += a
            if c > 0:
                strict += hn * a
        if self.areas[i0] < 0.05 * cap and a_opp_near > 3 * a_same and opp.length > 1e-12:
            return opp.normalized()  # the nearest face is a tiny flipped outlier
        n = same if same.dot(n0) > 0 else strict  # never point against the surface under p
        return n.normalized() if n.length > 1e-12 else n0

    def sym_plane(self, ax: int = 0) -> float:
        """Best mirror plane on axis `ax`: the offset minimising the median
        distance between mirrored surface samples and the surface. Robust to
        an asymmetric accessory that would shift the bounding-box center."""
        cache = self._sym
        if ax in cache:
            return cache[ax]
        pts = _sample(self.points, 600)
        lo = min(p[ax] for p in self.points)
        hi = max(p[ax] for p in self.points)
        ext = max(hi - lo, 1e-9)

        ctr = self.center[ax]
        eps = 1e-4 * self.diag

        def dists(c):
            d = []
            for p in pts:
                q = p.copy()
                q[ax] = 2 * c - q[ax]
                d.append(self.bvh.find_nearest(q)[3])
            d.sort()
            return d

        def cost(c):  # the median leads: tolerates asymmetric parts up to ~50% of the samples
            d = dists(c)
            return d[len(d) // 2]
        # Lexicographic choice: median first; inside its near-flat band (faces
        # running along the axis mirror onto themselves for any plane) the 80th
        # percentile separates the candidates; remaining ties go to the center.
        cands = [ctr + ext * (k / 40 - 0.5) for k in range(41)] + [0.0]
        D = {c: dists(c) for c in cands}
        med = {c: D[c][len(D[c]) // 2] for c in cands}
        band = [c for c in cands if med[c] <= min(med.values()) + eps]
        q8 = {c: D[c][int(0.8 * (len(D[c]) - 1))] for c in band}
        best = min((c for c in band if q8[c] <= min(q8.values()) + eps), key=lambda c: abs(c - ctr))
        a, b = best - ext / 40, best + ext / 40
        g = (5 ** 0.5 - 1) / 2
        for _ in range(25):  # golden-section refine, tie-safe
            x1, x2 = b - g * (b - a), a + g * (b - a)
            c1, c2 = cost(x1), cost(x2)
            if abs(c1 - c2) <= 1e-9 * self.diag:
                if abs(x1 - ctr) <= abs(x2 - ctr):
                    b = x2
                else:
                    a = x1
            elif c1 < c2:
                b = x2
            else:
                a = x1
        c = (a + b) / 2
        if cost(best) <= cost(c) + eps:  # the refine must clearly win to move off the chosen candidate
            c = best
        if abs(c - round(c)) < ext * 1e-4:  # snap onto the nearest integer (usually 0) within 1e-4 * extent
            c = float(round(c))
        cache[ax] = Vector((c, 0.0, 0.0))[0]
        return cache[ax]

    def along(self, p, n, max_dist: float) -> tuple[Vector, Vector, float]:
        """Snap by casting along ±n (stays on the intended side of thin parts)."""
        p, n = Vector(p), Vector(n).normalized()
        best = None
        for s in (1, -1):
            hit = self.bvh.ray_cast(p, n * s, max_dist)
            if hit[0] is not None and (best is None or hit[3] < best[3]):
                best = hit
        return (best[0], best[1], best[3]) if best else self.nearest(p)


def _snapper(target: str) -> Snapper:
    """Cached Snapper of mesh object `target` (rebuilt when its _snap_key changes)."""
    o = _obj(target)
    s = _SNAPPERS.get(target)
    if s is None or s.key != _snap_key(o):
        s = _SNAPPERS[target] = Snapper(o)
    return s


def _snap_key(o) -> tuple:
    """Cache key for _SNAPPERS: mesh datablock name, vertex count and world
    matrix. In-place vertex moves and modifier edits are NOT detected; clear
    _SNAPPERS after editing the high poly."""
    return (o.data.name, len(o.data.vertices), tuple(tuple(r) for r in o.matrix_world))


@contextmanager
def _edit(obj: str):
    """bmesh edit session on `obj` (created if missing); written back only if
    the block succeeds, so a failing op leaves the mesh untouched."""
    ensure_retopo(obj)
    o = _obj(obj)
    bm = bmesh.new()
    bm.from_mesh(o.data)
    try:
        yield bm
        bm.normal_update()
        bm.to_mesh(o.data)
        o.data.update()
    finally:
        bm.free()


def _report(obj: str, **extra) -> dict:
    o = _obj(obj)
    bm = bmesh.new()
    bm.from_mesh(o.data)
    out = {**extra, "verts": len(bm.verts), "faces": len(bm.faces),
           "non_quads": sum(1 for f in bm.faces if len(f.verts) != 4),
           "open_chains": _chain_summary(bm, _chains(bm), 12)}
    bm.free()
    return out


def _walk(edges: set) -> list[tuple[list, bool]]:
    """Split a set of edges into maximal vertex paths: [(verts, closed)]."""
    adj: dict = {}
    for e in edges:
        for v in e.verts:
            adj.setdefault(v, []).append(e)
    used: set = set()
    out = []

    def walk(v0, e0):
        verts, v, e = [v0], v0, e0
        while True:
            used.add(e)
            v = e.other_vert(v)
            if v is v0:
                return verts, True
            verts.append(v)
            if len(adj[v]) != 2:
                return verts, False
            nxt = [x for x in adj[v] if x not in used]
            if not nxt:
                return verts, False
            e = nxt[0]

    order = sorted(adj, key=lambda v: v.index)
    for v in [v for v in order if len(adj[v]) != 2] + order:
        for e in sorted(adj[v], key=lambda e: e.other_vert(v).index):
            if e not in used:
                out.append(walk(v, e))
    return out


def _chains(bm) -> list[tuple[list, bool]]:
    open_edges = {e for e in bm.edges if len(e.link_faces) <= 1}
    chs = _walk(open_edges)

    def key(c):
        cen = sum((v.co for v in c[0]), Vector()) / len(c[0])
        return (-len(c[0]), round(cen.x, 3), round(cen.y, 3), round(cen.z, 3))
    return sorted(chs, key=key)


def _chain_summary(bm, chs, limit) -> list[dict]:
    degree: dict = {}
    for vs, closed in chs:
        k = len(vs)
        for j in range(k if closed else k - 1):
            for v in (vs[j], vs[(j + 1) % k]):
                degree[v] = degree.get(v, 0) + 1
    out = []
    for i, (vs, closed) in enumerate(chs[:limit]):
        k = len(vs)
        segs = [(vs[j], vs[(j + 1) % k]) for j in range(k if closed else k - 1)]
        has_faces = any((e := bm.edges.get(s)) and e.link_faces for s in segs)
        # `ref`: a point on this chain only (middle of a segment away from
        # junctions) — the safest way to refer to the chain in later calls.
        mid = len(segs) // 2
        good = [s for s in segs if degree.get(s[0], 0) <= 2 and degree.get(s[1], 0) <= 2]
        a, b = min(good or segs, key=lambda s: abs(segs.index(s) - mid))
        out.append({
            "id": i, "kind": "boundary" if has_faces else "wire", "closed": closed, "n_verts": k,
            "ref": _r((a.co + b.co) / 2),
            "center": _r(sum((v.co for v in vs), Vector()) / k),
            "start": _r(vs[0].co), "end": _r(vs[-1].co),
            "length": round(sum((p.co - q.co).length for p, q in segs), 4),
        })
    if len(chs) > limit:
        out.append({"note": f"{len(chs) - limit} more chains not shown"})
    return out


def _chain_ref(bm, ref) -> tuple[list, bool]:
    chs = _chains(bm)
    if not chs:
        raise ValueError("retopo mesh has no open chains")
    if isinstance(ref, int):
        if not 0 <= ref < len(chs):
            raise IndexError(f"chain id {ref} out of range (0..{len(chs) - 1})")
        return chs[ref]
    p = Vector(ref)

    def dist(c):
        vs, closed = c
        k = len(vs)
        seg = min(_point_seg_dist(p, vs[j].co, vs[(j + 1) % k].co) for j in range(k if closed else k - 1)) \
            if k > 1 else (vs[0].co - p).length
        cen = (sum((v.co for v in vs), Vector()) / k - p).length  # a ring's listed center counts too
        # Listed points are rounded to 4 decimals; concentric loops share a
        # centroid, so ties go to the loop whose segments are nearer (inner).
        return (max(min(seg, cen), 1e-4), seg)
    return min(chs, key=dist)


def _point_seg_dist(p, a, b) -> float:
    ab = b - a
    t = 0.0 if ab.length_squared == 0 else max(0.0, min(1.0, (p - a).dot(ab) / ab.length_squared))
    return (a + ab * t - p).length


def _subrange(vs, closed, rng) -> list:
    i, j = rng
    n = len(vs)
    if not (0 <= i < n and 0 <= j < n):
        raise IndexError(f"range {rng} outside chain of {n} verts")
    if j >= i:
        sub = vs[i:j + 1]
    elif closed:
        sub = vs[i:] + vs[:j + 1]
    else:
        raise ValueError("range must be increasing on an open chain")
    if len(sub) < 2:
        raise ValueError("range needs at least 2 verts")
    return sub


def _add_chain(bm, positions, closed) -> list:
    vs = [bm.verts.new(p) for p in positions]
    for p, q in zip(vs, vs[1:] + ([vs[0]] if closed else [])):
        bm.edges.new((p, q))
    return vs


def _face(bm, vs, S: Snapper):
    """Create (or reuse) a face. Its winding follows an existing neighbour
    across a shared edge (keeps the patch consistent); an isolated face is
    oriented to match the high-poly normal."""
    if len(set(vs)) < len(vs):
        return None
    f = bm.faces.get(vs)
    if f is not None:
        return f
    f = bm.faces.new(vs)
    for l in f.loops:
        other = next((g for g in l.edge.link_faces if g is not f), None)
        if other is not None:
            lg = next(x for x in other.loops if x.edge is l.edge)
            if lg.vert is l.vert:  # same direction along the shared edge -> flipped
                f.normal_flip()
            f.normal_update()
            return f
    f.normal_update()
    size = max((v.co - f.verts[0].co).length for v in f.verts)
    if f.normal.dot(S.normal(f.calc_center_median(), size)) < 0:
        f.normal_flip()
    return f


def _resolve_points(points, view, xy, frame, target) -> tuple[list[Vector], list[int]]:
    """-> (3D points, indices of image points whose ray missed the model)."""
    if points:
        return [Vector(p) for p in points], []
    if view and xy:
        picked = pick_points(view, xy, frame, target)
        hits = [Vector(p) for p in picked if p is not None]
        missed = [i for i, p in enumerate(picked) if p is None]
        if len(hits) < max(1, math.ceil(len(xy) / 2)):
            raise ValueError(f"only {len(hits)}/{len(xy)} image points hit the surface in view '{view}' "
                             f"(missed indices {missed})")
        return hits, missed
    raise ValueError("give either `points` (3D) or `view` + `xy` (image coords)")


def _missed_note(missed: list[int], xy) -> dict:
    if not missed:
        return {}
    return {"warning": f"{len(missed)}/{len(xy)} image points missed the model and were skipped "
                       f"(indices {missed}); the path was built through the rest"}


def _resample(pts, n, closed) -> list[Vector]:
    pts = [Vector(p) for p in pts]
    if len(pts) == 1:
        raise ValueError("need at least 2 points")
    if closed:
        pts = pts + [pts[0]]
    seg = [(pts[i + 1] - pts[i]).length for i in range(len(pts) - 1)]
    total = sum(seg)
    if total == 0:
        raise ValueError("points are all identical")
    count = n if closed else n - 1
    out, i, acc = [], 0, 0.0
    for k in range(n):
        t = total * k / count
        while i < len(seg) - 1 and acc + seg[i] < t:
            acc += seg[i]
            i += 1
        f = 0.0 if seg[i] == 0 else min(max((t - acc) / seg[i], 0.0), 1.0)
        out.append(pts[i].lerp(pts[i + 1], f))
    return out


def _orient_loop(pts, axis) -> list[Vector]:
    """CCW around `axis`, starting at the point furthest along a fixed reference."""
    axis = Vector(axis).normalized()
    c = sum(pts, Vector()) / len(pts)
    n = len(pts)
    if sum((pts[i] - c).cross(pts[(i + 1) % n] - c).dot(axis) for i in range(n)) < 0:
        pts = pts[::-1]
    ref = Vector((1, 0, 0)) if abs(axis.x) < 0.9 else Vector((0, 1, 0))
    ref = (ref - axis * ref.dot(axis)).normalized()
    k = max(range(n), key=lambda i: (pts[i] - c).dot(ref))
    return pts[k:] + pts[:k]


def _polylen(pts, closed) -> float:
    return sum((pts[i] - pts[(i + 1) % len(pts)]).length for i in range(len(pts) if closed else len(pts) - 1))


def _camera(frame: str, view: str):
    b = bounds(frame)
    center, radius = Vector(b["center"]), max(b["diag"] / 2, 1e-4)
    d = VIEW_DIRS[view].normalized()
    if abs(d.z) < 0.99:
        rot = (-d).to_track_quat("-Z", "Y")  # image-up = world +Z
    else:
        # Looking straight down/up: image-up = world +Y (top) / -Y (bottom),
        # like Blender's Top/Bottom views.
        up = Vector((0, 1, 0)) if d.z > 0 else Vector((0, -1, 0))
        right = (-d).cross(up).normalized()
        rot = Matrix((right, up, d)).transposed().to_quaternion()  # camera axes as columns
    return center + d * radius * 10, rot, radius * 2.2, d


def _retopo_display(o, S: Snapper, radius: float, sub: int = 4) -> list:
    """Temporary render objects that hug the high poly like a retopo overlay:
    faces/edges are subdivided and every sample is snapped to the surface,
    then pushed out a little so they draw on top. Orange = open edges."""
    scene = bpy.context.scene
    me = o.data
    lift_f, lift_e = radius * 0.003, radius * 0.006

    def hug(p, lift):
        loc, nrm, _ = S.nearest(p)
        return loc + nrm * lift

    temp = []
    if len(me.polygons):
        bm = bmesh.new()
        bm.from_mesh(me)
        bmesh.ops.subdivide_edges(bm, edges=bm.edges[:], cuts=sub - 1, use_grid_fill=True)
        for v in bm.verts:
            v.co = hug(v.co, lift_f)
        disp = bpy.data.meshes.new("__retopo_disp")
        bm.to_mesh(disp)
        bm.free()
        ob = bpy.data.objects.new("__retopo_disp", disp)
        ob.color = (0.45, 0.62, 0.95, 1)
        scene.collection.objects.link(ob)
        temp += [ob, disp]

    face_count: dict = {}
    for p in me.polygons:
        for k in p.edge_keys:
            face_count[k] = face_count.get(k, 0) + 1
    inner, open_ = [], []
    for e in me.edges:
        a, b = (me.vertices[i].co for i in e.vertices)
        pts = [hug(a.lerp(b, t / sub), lift_e) for t in range(sub + 1)]
        (inner if face_count.get(e.key, 0) >= 2 else open_).append(pts)
    for name, polys, th, col in (("__edges", inner, radius * 0.0022, (0.03, 0.03, 0.05, 1)),
                                 ("__open", open_, radius * 0.0045, (1.0, 0.45, 0.0, 1))):
        if not polys:
            continue
        cu = bpy.data.curves.new(name, "CURVE")
        cu.dimensions = "3D"
        cu.bevel_depth = th
        cu.bevel_resolution = 0
        for pts in polys:
            sp = cu.splines.new("POLY")
            sp.points.add(len(pts) - 1)
            for pt, p in zip(sp.points, pts):
                pt.co = (*p, 1)
        ob = bpy.data.objects.new(name, cu)
        ob.color = col
        scene.collection.objects.link(ob)
        temp += [ob, cu]
    return temp


def _grid_overlay(img, dst: str, step: float) -> str:
    w, h = img.size
    px = np.empty(w * h * 4, dtype=np.float32)
    img.pixels.foreach_get(px)
    px = px.reshape(h, w, 4)  # rows bottom -> top
    n = int(round(1 / step))
    for k in range(1, n):
        bold = abs(k * step - 0.5) < 1e-6
        col = np.array((0.85, 0.1, 0.1) if bold else (0.95, 0.45, 0.45), dtype=np.float32)
        a, t = (0.8, 2) if bold else (0.45, 1)
        x = int(round(k * step * w))
        row = h - int(round(k * step * h))
        px[:, x:x + t, :3] = px[:, x:x + t, :3] * (1 - a) + col * a
        px[max(row - t, 0):row, :, :3] = px[max(row - t, 0):row, :, :3] * (1 - a) + col * a
    img.pixels.foreach_set(px.ravel())
    jpeg = dst.lower().endswith((".jpg", ".jpeg"))  # JPEG keeps VLM payloads small
    img.file_format = "JPEG" if jpeg else "PNG"
    img.save(filepath=dst, quality=88 if jpeg else 0)
    return dst


def _avg_edge_len(bm) -> float:
    return sum(e.calc_length() for e in bm.edges) / len(bm.edges) if bm.edges else 0.0


def _kd(bm) -> KDTree | None:
    if not bm.verts:
        return None
    kd = KDTree(len(bm.verts))
    for i, v in enumerate(bm.verts):
        kd.insert(v.co, i)
    kd.balance()
    return kd


def _sample(pts: list, n: int) -> list:
    return pts[::max(1, len(pts) // n)]


def _clusters(pts: list, cell: float, total: int, top: int = 5) -> list[dict]:
    """Uncovered sample points grouped into connected regions (grid cells
    joined with their 26 neighbours), largest first, so one big hole (e.g.
    the back of a head) shows up as one region instead of many small cells."""
    bins: dict = {}
    for p in pts:
        bins.setdefault((math.floor(p.x / cell), math.floor(p.y / cell), math.floor(p.z / cell)), []).append(p)
    seen, regions = set(), []
    for start in bins:
        if start in seen:
            continue
        seen.add(start)
        stack, members = [start], []
        while stack:
            c = stack.pop()
            members += bins[c]
            for dx in (-1, 0, 1):
                for dy in (-1, 0, 1):
                    for dz in (-1, 0, 1):
                        nb = (c[0] + dx, c[1] + dy, c[2] + dz)
                        if nb in bins and nb not in seen:
                            seen.add(nb)
                            stack.append(nb)
        regions.append(members)
    regions.sort(key=len, reverse=True)
    out = []
    for m in regions[:top]:
        lo = Vector((min(p.x for p in m), min(p.y for p in m), min(p.z for p in m)))
        hi = Vector((max(p.x for p in m), max(p.y for p in m), max(p.z for p in m)))
        out.append({"center": _r(sum(m, Vector()) / len(m)), "share": round(len(m) / total, 4),
                    "bbox_min": _r(lo), "bbox_max": _r(hi)})
    return out


def _make_active(obj: bpy.types.Object) -> None:
    """Select only `obj` and make it active (operators read real context)."""
    vl = bpy.context.view_layer
    vl.update()  # drop stale entries left by bpy.data.objects.remove()
    for o in vl.objects:
        if o is not None:
            o.select_set(o == obj)
    vl.objects.active = obj


def _obj(name: str) -> bpy.types.Object:
    o = bpy.data.objects.get(name)
    if o is None or o.type != "MESH":
        raise KeyError(f"mesh object '{name}' not found; have {[x.name for x in bpy.data.objects]}")
    return o


def _r(v, nd: int = 4) -> list[float]:
    return [round(float(x), nd) for x in v]


def _need(cond: bool, msg: str) -> None:
    """Argument check: a clear ValueError up front instead of a confusing
    failure (ZeroDivisionError, IndexError, ...) deep inside an op."""
    if not cond:
        raise ValueError(msg)


def _axis(axis: str) -> int:
    """Axis name -> index 0..2. Accepts "X", "y", "+X", "-Z", ... (any sign is
    the caller's business: mesh_stats reads it from `half` itself)."""
    a = str(axis).strip().lstrip("+-").upper()
    if a not in ("X", "Y", "Z"):
        raise ValueError(f"axis must be X, Y or Z, got {axis!r}")
    return "XYZ".index(a)
