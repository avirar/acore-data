"""Offline port of ``PathGenerator::TryDynamicCrossing`` (core: Pathfinder.DynamicCrossing).

When the baked navmesh has no connected route (runtime-deployed bridges,
trapdoors, ramps that are game objects, or a wall the navmesh baked as an
isolated island), the server validates a straight-line route against the
dynamic collision the client walks on. This module mirrors
``src/server/game/Movement/MovementGenerators/PathGenerator.cpp`` sample-for-sample:

* ground probe from ``Z_OFFSET_FIND_HEIGHT`` above the last accepted ground,
  reach ``DYNAMIC_CROSSING_PROBE_DIST`` below, taking the HIGHEST of:
    - static vmap tree (WMO/M2 world collision),
    - state/phase-gated dynamic GO models (rubble, deployed bridges),
    - ADT heightmap, gated to the probe window (never fabricates floor over a
      lakebed or indoors - ``gridZ <= zAbove`` and ``zAbove-gridZ <= reach``);
* step discontinuity limit ``DYNAMIC_CROSSING_MAX_STEP`` between samples
  (0.5 yd spacing);
* liquid contact rejection;
* mode 2: body-ray obstacle check (static vmap LOS + dynamic GO LOS);
* two bisection refinement passes that insert the real surface where a chord
  between samples would cut below it (the source of the dense point count).

The validator only ever runs where navmesh routing already failed or detoured
(see the CalculatePath hook), and a rejected crossing changes nothing - exactly
like the server hook.
"""

from __future__ import annotations

import math
from typing import Any, Dict, List, Optional, Tuple

from core.terrain.map_resolver import Z_OFFSET_FIND_HEIGHT, INVALID_HEIGHT

# Constants mirrored from PathGenerator.cpp (anonymous namespace).
DYNAMIC_CROSSING_STEP = 0.5          # horizontal sample spacing, yards
DYNAMIC_CROSSING_PROBE_DIST = 6.0    # ground probe reach below its start, yards
DYNAMIC_CROSSING_MAX_STEP = 1.0      # largest ground delta between samples, yards
DYNAMIC_CROSSING_REFINE_STEP = 0.05  # smallest endpoint |dz| considered for subdivision
DYNAMIC_CROSSING_REFINE_EPS = 0.03   # chord-vs-surface deviation needing subdivision
DYNAMIC_CROSSING_REFINE_PASSES = 2   # bisection passes over subdivided segments

MODE_NAMES = {
    0: "disabled",
    1: "ground/step/liquid validation",
    2: "validation + obstacle rays",
}

# ---------------------------------------------------------------------------
# Client-faithful config. The server hook (PathGenerator.cpp) now hardcodes
# these values; this preset lets the offline validator reproduce the same
# behaviour for testing.
#
# The server's PREVIOUS symmetric ``DYNAMIC_CROSSING_MAX_STEP = 1.0`` and
# half-body obstacle ray were stricter than the client actually moves, so a
# breached wall's rubble - a ~3 yd mound whose edge is a 1.3-2.0 yd ledge the
# capsule simply lifts over - never validated and the bot detoured up the
# keep-tower ramp instead. The server has since been ported to the values
# below. Ground truth from ~/wowdecomp ``CMovement_C``:
#
#   * GetStepUpHeight() = 2.0 for a non-client-controlled unit (the case for
#     playerbot units/pets as the local client simulates them); AttemptStepUp
#     lifts the capsule over a ledge up to that height when the LANDING facet is
#     walkable (IsSurfaceTooSteep: n.z > cos50), so a steep-but-low rubble edge
#     is stepped over, not blocked.
#   * IsTooSteepForUnit: a non-client unit walks facets down to n.z > 0.1736
#     (80 deg); the mound flanks are 25-40 deg, so they are walked, not stepped.
#   * the obstacle ray must sit ABOVE the step-up height: at half-body (1.0) it
#     clips step-over-able rubble and false-rejects; at step-up height it only
#     catches geometry taller than the unit can lift over - a true wall.
#
# Verified offline (acore-data) against the real Wintergrasp fortress models with
# the wall destroyed: reproduces every in-game-accepted breach span (parity),
# makes the breach middle validate consistently 2-3 yd sideways, still rejects an
# intact wall/tower, and keeps the output surface-following.
# ---------------------------------------------------------------------------
CROSSING_CLIENT_FAITHFUL: Dict[str, Any] = {
    "max_step_up": 2.0,     # GetStepUpHeight(), non-client unit
    "max_step_down": 2.5,   # stepping/falling down is easier than up; fluidity bound
    "los_height": 2.0,      # obstacle ray at step-up height: walls block, rubble doesn't
    # "max_slope_deg": None,  # optional; step_up=2.0 already covers the mound flanks
    # "sample_step": 0.5,     # server default; robust obstacle detection
}


def _probe_ground(resolver, overlay, phasemask: int, x: float, y: float,
                  z_above: float) -> Tuple[Optional[float], Dict[str, Any]]:
    """Highest surface hit probing down from zAbove (static vmap + dynamic GO + ADT).

    Mirrors the server's ``probeGround`` lambda exactly, including the ADT
    fallback gating. Returns ``(ground, sources)`` where ``ground`` is None when
    nothing was hit and ``sources`` records each contributor for diagnostics.
    """
    ground: Optional[float] = None
    src: Dict[str, Any] = {}

    # 1) static vmap tree (WMO/M2 world collision only, never terrain).
    tree = resolver._tree()
    vmap_z = None
    if tree is not None:
        tree.ensure_tiles_for_point(x, y)
        h = tree.get_height(x, y, z_above, DYNAMIC_CROSSING_PROBE_DIST)
        if not math.isinf(h) and h > INVALID_HEIGHT:
            vmap_z = h
    src["vmap"] = round(vmap_z, 3) if vmap_z is not None else None
    if vmap_z is not None:
        ground = vmap_z

    # 2) dynamic GO models (rubble, deployed bridges) - state/phase gated.
    dyn_hit, dyn_z, dyn_guid, dyn_name = overlay.ground_below(
        phasemask, x, y, z_above, DYNAMIC_CROSSING_PROBE_DIST)
    src["dynamic"] = round(dyn_z, 3) if dyn_hit else None
    src["dynamic_go"] = dyn_guid if dyn_hit else None
    if dyn_hit and (ground is None or dyn_z > ground):
        ground = dyn_z

    # 3) ADT heightmap, gated to the probe window (server terrain fallback).
    grid_z = resolver.get_grid_height(x, y)
    grid_ok = (grid_z > INVALID_HEIGHT and grid_z <= z_above
               and (z_above - grid_z) <= DYNAMIC_CROSSING_PROBE_DIST)
    src["grid"] = round(grid_z, 3) if grid_z > INVALID_HEIGHT else None
    src["grid_used"] = bool(grid_ok)
    if grid_ok and (ground is None or grid_z > ground):
        ground = grid_z

    return ground, src


def _refine(resolver, overlay, phasemask: int,
            points: List[Tuple[float, float, float]]) -> List[Tuple[float, float, float]]:
    """Two bisection passes inserting the real surface where a chord cuts it.

    Mirrors the server's refinement loop. ``points`` are (x, y, ground) tuples.
    """
    refined = list(points)
    for _pass in range(DYNAMIC_CROSSING_REFINE_PASSES):
        nxt: List[Tuple[float, float, float]] = []
        for i in range(len(refined) - 1):
            nxt.append(refined[i])
            a = refined[i]
            b = refined[i + 1]
            if abs(b[2] - a[2]) <= DYNAMIC_CROSSING_REFINE_STEP:
                continue
            mx = (a[0] + b[0]) * 0.5
            my = (a[1] + b[1]) * 0.5
            chord = (a[2] + b[2]) * 0.5
            ground, _src = _probe_ground(
                resolver, overlay, phasemask, mx, my,
                max(a[2], b[2]) + Z_OFFSET_FIND_HEIGHT)
            if (ground is not None
                    and abs(ground - chord) > DYNAMIC_CROSSING_REFINE_EPS
                    and abs(ground - chord) < DYNAMIC_CROSSING_MAX_STEP):
                nxt.append((mx, my, ground))
        nxt.append(refined[-1])
        refined = nxt
    return refined


def validate_dynamic_crossing(resolver, overlay, start: Tuple[float, float, float],
                              end: Tuple[float, float, float], mode: int = 2,
                              max_distance: float = 60.0,
                              collision_height: float = 2.0,
                              phasemask: int = 1,
                              refine: bool = True,
                              sample_step: Optional[float] = None,
                              max_step_up: Optional[float] = None,
                              max_step_down: Optional[float] = None,
                              max_slope_deg: Optional[float] = None,
                              los_height: Optional[float] = None) -> Dict[str, Any]:
    """Validate a straight-line crossing; returns a report dict.

    ``resolver`` is a :class:`MapResolver` (static terrain/vmap), ``overlay`` a
    :class:`DynamicObjectOverlay` (dynamic GO collision). Mirrors the server's
    sample loop: the first failing sample rejects the whole route. On success the
    report also carries the refined ``points`` the server would install as the path.

    Traversal tuning (all default to the server's current parity behaviour):
      - ``sample_step``: horizontal sample spacing (default ``DYNAMIC_CROSSING_STEP``).
      - ``max_step_up`` / ``max_step_down``: largest ground rise / fall between
        samples. The server uses one symmetric ``DYNAMIC_CROSSING_MAX_STEP``; the
        client instead lifts over ledges up to its step-up height and steps down
        freely, so these can be raised / made asymmetric.
      - ``max_slope_deg``: when set, a segment whose ground gradient exceeds this
        angle is only allowed if its rise/fall fits ``max_step_*`` (a step-up),
        mirroring the client's slope-vs-ledge distinction.
    """
    step = DYNAMIC_CROSSING_STEP if sample_step is None else float(sample_step)
    step_up = DYNAMIC_CROSSING_MAX_STEP if max_step_up is None else float(max_step_up)
    step_down = (DYNAMIC_CROSSING_MAX_STEP if max_step_down is None
                 else float(max_step_down))
    slope_lim = max_slope_deg
    report: Dict[str, Any] = {
        "mode": mode,
        "mode_name": MODE_NAMES.get(mode, f"UNKNOWN({mode})"),
        "start": [round(c, 3) for c in start],
        "end": [round(c, 3) for c in end],
        "accepted": False,
        "reason": None,
        "dist_2d": None,
        "sample_count": 0,
        "samples": [],
        "points": None,
        "point_count": 0,
    }

    if mode == 0:
        report["reason"] = "mode 0: dynamic crossing disabled"
        return report

    dx = end[0] - start[0]
    dy = end[1] - start[1]
    dist2d = math.sqrt(dx * dx + dy * dy)
    report["dist_2d"] = round(dist2d, 3)
    if dist2d < DYNAMIC_CROSSING_STEP or dist2d > max_distance:
        report["reason"] = (f"distance {dist2d:.2f} yd outside "
                            f"[{DYNAMIC_CROSSING_STEP}, {max_distance}]")
        return report

    sample_count = int(math.ceil(dist2d / step))
    report["sample_count"] = sample_count
    report["sample_step"] = step

    half_body = collision_height * 0.5
    # True horizontal run between consecutive samples (<= step; the last is shorter).
    seg_run = dist2d / sample_count if sample_count else step

    prev_ground: Optional[float] = None
    prev_pos: Optional[Tuple[float, float, float]] = None
    samples: List[Dict[str, Any]] = []
    points: List[Tuple[float, float, float]] = []

    for i in range(sample_count + 1):
        t = min(1.0, i * step / dist2d)
        x = start[0] + dx * t
        y = start[1] + dy * t

        # Probe down from just above the last accepted ground.
        z_above = (start[2] if i == 0 else prev_ground) + Z_OFFSET_FIND_HEIGHT

        ground, src = _probe_ground(resolver, overlay, phasemask, x, y, z_above)

        sample: Dict[str, Any] = {
            "i": i,
            "x": round(x, 2),
            "y": round(y, 2),
            "probe_z": round(z_above, 2),
            **src,
            "ground_z": round(ground, 3) if ground is not None else None,
        }

        if ground is None:
            sample["reject"] = "no ground within probe reach"
            samples.append(sample)
            report["reason"] = f"sample {i}: no ground within probe reach"
            break

        if i > 0:
            dz = ground - prev_ground
            rise = dz >= 0.0
            limit = step_up if rise else step_down
            # Client distinction: a gentle gradient is walked (slope_ok); a steeper
            # one is only passable as a ledge the capsule lifts over (step_ok). When
            # no slope limit is set, fall back to the pure step-height check.
            angle = math.degrees(math.atan2(abs(dz), seg_run))
            slope_ok = slope_lim is not None and angle <= slope_lim
            step_ok = abs(dz) <= limit
            if not (slope_ok or step_ok):
                sample["reject"] = (f"{'rise' if rise else 'fall'} {abs(dz):.2f} yd "
                                    f"({angle:.0f}deg) > {limit:.2f} "
                                    f"{'step' if rise else 'drop'} limit")
                samples.append(sample)
                report["reason"] = f"sample {i}: {sample['reject']}"
                break
            sample["dz"] = round(dz, 3)
            sample["angle_deg"] = round(angle, 1)

        if resolver.is_in_water(x, y, ground + half_body, collision_height):
            sample["reject"] = "liquid contact"
            samples.append(sample)
            report["reason"] = f"sample {i}: liquid contact"
            break

        if mode >= 2 and i > 0:
            # Obstacle ray sits `los_h` above the ground at each end. At half-body
            # height it false-rejects step-over-able rubble (a 1 yd chunk clips a
            # 1 yd ray); at step-up height it only catches geometry taller than the
            # unit can lift over - a true wall - matching the client, where a facet
            # below the step-up height is walked over, not blocked by.
            los_h = half_body if los_height is None else float(los_height)
            p1 = (prev_pos[0], prev_pos[1], prev_ground + los_h)
            p2 = (x, y, ground + los_h)
            static_blocked = not resolver.line_of_sight(*p1, *p2)
            dyn_blocked, blocker_guid = overlay.is_line_of_sight_blocked(phasemask, p1, p2)
            if static_blocked or dyn_blocked:
                sample["reject"] = ("static obstacle" if static_blocked else
                                    f"dynamic obstacle GO {blocker_guid}")
                samples.append(sample)
                report["reason"] = f"sample {i}: {sample['reject']}"
                break

        samples.append(sample)
        points.append((x, y, ground))
        prev_ground = ground
        prev_pos = (x, y, ground)

    report["samples"] = samples
    if len(samples) == sample_count + 1 and all("reject" not in s for s in samples):
        report["accepted"] = True
        report["reason"] = None
        if refine:
            refined = _refine(resolver, overlay, phasemask, points)
        else:
            refined = points
        report["points"] = [[round(c, 3) for c in p] for p in refined]
        report["point_count"] = len(refined)
    return report