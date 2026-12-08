"""Query-time navmesh overlay prototype.

A small per-phase/per-instance patch list: extra crossing polylines (e.g. the
rubble route across a destroyed Wintergrasp wall) spliced into a navmesh route
at query time. The baked navmesh is never cloned or mutated, so memory stays
flat and consumers stay agnostic - they call the normal path query and the
overlay bridges what the static bake left separate.

Each patch describes one dynamic surface: the wall position, a crossing
direction (perpendicular to the wall line), an anchor on each side, and the
validated walkable polyline between them. ``side()`` classifies a point by its
projection on the crossing direction, so patches work for walls running any
orientation. ``overlay_route`` splices every active patch that bridges the
query, in order of proximity, concatenating static-navmesh legs between them.
"""
import math
from typing import Any, Callable, Dict, List, Optional, Sequence, Tuple

Point = Tuple[float, float, float]


def load_patches(path: str) -> List[Dict[str, Any]]:
    import json
    with open(path, encoding="utf-8") as fh:
        return json.load(fh)


def _dist(a: Sequence[float], b: Sequence[float]) -> float:
    return ((a[0]-b[0])**2 + (a[1]-b[1])**2 + (a[2]-b[2])**2) ** 0.5


def _dot(p: Sequence[float], wall: Sequence[float], cd: Sequence[float]) -> float:
    return (p[0]-wall[0])*cd[0] + (p[1]-wall[1])*cd[1]


def _cross_along_wall(patch: Dict[str, Any], p1: Sequence[float],
                      p2: Sequence[float]) -> Optional[float]:
    """Signed distance along the wall line where segment p1->p2 crosses it.

    None when the segment never crosses the wall line (same side, or exactly
    on it). The wall line is infinite, so this alone does not prove the query
    really passes through the wall - pair it with the span check below.
    """
    wx, wy = patch["wall"][0], patch["wall"][1]
    cd = patch["cross_dir"]
    n = (-cd[1], cd[0])          # wall line direction (perpendicular to crossing dir)
    d1 = (p1[0]-wx)*n[0] + (p1[1]-wy)*n[1]
    d2 = (p2[0]-wx)*n[0] + (p2[1]-wy)*n[1]
    s1 = (p1[0]-wx)*cd[0] + (p1[1]-wy)*cd[1]
    s2 = (p2[0]-wx)*cd[0] + (p2[1]-wy)*cd[1]
    if (s1 > 0) == (s2 > 0):
        return None              # same side (or exactly on the line)
    f = s1 / (s1 - s2)           # crossing fraction along the segment
    return d1 + (d2 - d1) * f


def _bridges(patch: Dict[str, Any], p1: Sequence[float], p2: Sequence[float]) -> bool:
    """True when segment p1->p2 actually crosses THIS patch's wall span.

    A patch bridges the query only if the segment crosses the wall line within
    the wall's own extent (half_len), not merely its infinite line - otherwise
    far-away parallel walls would drag the route across the whole fortress.
    """
    t = _cross_along_wall(patch, p1, p2)
    return t is not None and abs(t) <= patch.get("half_len", 16.0)


def side(patch: Dict[str, Any], p: Sequence[float]) -> int:
    """+1 / -1 depending on which side of the wall line the point lies."""
    return 1 if _dot(p, patch["wall"], patch["cross_dir"]) >= 0 else -1


def patch_oriented(patch: Dict[str, Any], p1: Sequence[float],
                   p2: Sequence[float]) -> Optional[Tuple[Point, Point, List[Point]]]:
    """Orient the patch so `near` is on p1's side and `far` on p2's.

    Returns (near, far, oriented_points) or None when the patch does not
    bridge this query (same side, or the crossing is outside the wall span).
    """
    if not _bridges(patch, p1, p2):
        return None
    s1, s2 = side(patch, p1), side(patch, p2)
    if s1 == s2:
        return None
    a, b = patch["anchor_a"], patch["anchor_b"]   # anchor_a on + side
    pts = list(patch["points"])                    # stored anchor_a -> anchor_b
    if s1 < 0:
        a, b = b, a
        pts = pts[::-1]
    return a, b, pts


def _append(route: List[Point], pts: Sequence[Point], eps: float) -> None:
    for p in pts:
        if route and _dist(route[-1], p) < eps:
            continue
        route.append(p)


def _closest_idx(pts: Sequence[Point], p: Sequence[float]) -> int:
    """Index of the polyline point nearest `p` horizontally (XY distance)."""
    best, bi = None, 0
    for i, q in enumerate(pts):
        d = (q[0]-p[0])**2 + (q[1]-p[1])**2
        if best is None or d < best:
            best, bi = d, i
    return bi


def overlay_route(start: Sequence[float], end: Sequence[float],
                  patches: Sequence[Dict[str, Any]],
                  leg_fn: Callable[[Sequence[float], Sequence[float]], Optional[List[Point]]],
                  joint_eps: float = 0.75) -> Optional[List[Point]]:
    """Splice every active patch that bridges the query, in proximity order.

    ``leg_fn(a, b)` returns the static-navmesh route between two points (or
    None). Returns the combined polyline, or None if no patch bridged (caller
    keeps the plain navmesh route).

    The patch polyline is CLIPPED to the query span: when an endpoint sits
    inside the patch anchors (close to the wall), the splice starts/ends at the
    nearest polyline point instead of backtracking out to the anchor.
    """
    route: List[Point] = []
    cur: Sequence[float] = start
    used = set()
    while True:
        cands = [pt for pt in patches if id(pt) not in used
                 and patch_oriented(pt, cur, end) is not None]
        if not cands:
            break
        best = min(cands, key=lambda pt: _dist(cur, patch_oriented(pt, cur, end)[0]))
        near, far, pts = patch_oriented(best, cur, end)
        i0 = _closest_idx(pts, cur)
        i1 = _closest_idx(pts, end)
        if i0 > i1:
            i0, i1 = i1, i0
        seg = pts[i0:i1 + 1]
        if not seg:
            break
        leg_a = leg_fn(cur, seg[0])
        if leg_a is None:
            break
        used.add(id(best))
        _append(route, leg_a, joint_eps)
        _append(route, seg, joint_eps)
        cur = seg[-1]
        if i1 < len(pts) - 1:
            # the query ends inside this patch's span; no further patch needed
            break
    leg_b = leg_fn(cur, end)
    if leg_b is not None:
        _append(route, leg_b, joint_eps)
    return route if len(route) >= 2 else None


def overlay_splice(start: Sequence[float], end: Sequence[float],
                   patch: Dict[str, Any],
                   leg_fn: Callable[[Sequence[float], Sequence[float]], Optional[List[Point]]],
                   joint_eps: float = 0.75) -> Optional[List[Point]]:
    """Single-patch convenience wrapper around overlay_route."""
    return overlay_route(start, end, [patch], leg_fn, joint_eps)