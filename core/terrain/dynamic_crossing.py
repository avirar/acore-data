"""Offline port of ``PathGenerator::TryDynamicCrossing`` (core: Pathfinder.DynamicCrossing).

When the baked navmesh has no connected route (runtime-deployed bridges,
trapdoors, ramps that are game objects), the server validates a straight-line
route against the dynamic collision the client walks on. This module mirrors
``src/server/game/Movement/MovementGenerators/PathGenerator.cpp`` sample-for-sample:

* ground probe 6 yd below a point 2 yd above the last accepted ground
  (static vmap tree + state/phase-gated GO models, ground = highest valid hit);
* step discontinuity limit 1 yd between samples (0.5 yd spacing);
* liquid contact rejection;
* mode 2: body-ray obstacle check (static vmap LOS + dynamic GO LOS).

The validator only ever runs where navmesh routing already failed, and a
rejected crossing changes nothing - exactly like the server hook.
"""

from __future__ import annotations

import math
from typing import Any, Dict, List, Optional, Tuple

from core.terrain.map_resolver import Z_OFFSET_FIND_HEIGHT

# Constants mirrored from PathGenerator.cpp (anonymous namespace).
DYNAMIC_CROSSING_STEP = 0.5          # horizontal sample spacing, yards
DYNAMIC_CROSSING_PROBE_DIST = 6.0    # ground probe reach below its start, yards
DYNAMIC_CROSSING_MAX_STEP = 1.0      # largest ground delta between samples, yards

MODE_NAMES = {
    0: "disabled",
    1: "ground/step/liquid validation",
    2: "validation + obstacle rays",
}


def validate_dynamic_crossing(resolver, overlay, start: Tuple[float, float, float],
                              end: Tuple[float, float, float], mode: int = 2,
                              max_distance: float = 60.0,
                              collision_height: float = 2.0,
                              phasemask: int = 1) -> Dict[str, Any]:
    """Validate a straight-line crossing; returns a report dict.

    ``resolver`` is a :class:`MapResolver` (static terrain/vmap), ``overlay`` a
    :class:`DynamicObjectOverlay` (dynamic GO collision). Mirrors the server's
    sample loop: the first failing sample rejects the whole route.
    """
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

    sample_count = int(math.ceil(dist2d / DYNAMIC_CROSSING_STEP))
    report["sample_count"] = sample_count

    half_body = collision_height * 0.5
    tree = resolver._tree()  # precise vmap tree (no ADT grid fallback, like the server hook)
    if tree is None:
        report["reason"] = "no vmap tree for map"
        return report

    prev_ground: Optional[float] = None
    prev_pos: Optional[Tuple[float, float, float]] = None
    samples: List[Dict[str, Any]] = []

    for i in range(sample_count + 1):
        t = min(1.0, i * DYNAMIC_CROSSING_STEP / dist2d)
        x = start[0] + dx * t
        y = start[1] + dy * t

        # Probe down from just above the last accepted ground.
        z_above = (start[2] if i == 0 else prev_ground) + Z_OFFSET_FIND_HEIGHT

        tree.ensure_tiles_for_point(x, y)
        static_z = tree.get_height(x, y, z_above, DYNAMIC_CROSSING_PROBE_DIST)
        static_hit = not math.isinf(static_z)

        dyn_hit, dyn_z, dyn_guid, dyn_name = overlay.ground_below(
            phasemask, x, y, z_above, DYNAMIC_CROSSING_PROBE_DIST)

        ground: Optional[float] = None
        if static_hit:
            ground = static_z
        if dyn_hit and (ground is None or dyn_z > ground):
            ground = dyn_z

        sample: Dict[str, Any] = {
            "i": i,
            "x": round(x, 2),
            "y": round(y, 2),
            "probe_z": round(z_above, 2),
            "static_z": round(static_z, 3) if static_hit else None,
            "dynamic_z": round(dyn_z, 3) if dyn_hit else None,
            "dynamic_go": dyn_guid if dyn_hit else None,
            "dynamic_model": dyn_name if dyn_hit else None,
            "ground_z": round(ground, 3) if ground is not None else None,
        }

        if ground is None:
            sample["reject"] = "no ground within probe reach"
            samples.append(sample)
            report["reason"] = f"sample {i}: no ground within probe reach"
            break

        if i > 0 and abs(ground - prev_ground) > DYNAMIC_CROSSING_MAX_STEP:
            sample["reject"] = (f"step {abs(ground - prev_ground):.2f} yd "
                                f"> {DYNAMIC_CROSSING_MAX_STEP}")
            samples.append(sample)
            report["reason"] = f"sample {i}: {sample['reject']}"
            break

        if resolver.is_in_water(x, y, ground + half_body, collision_height):
            sample["reject"] = "liquid contact"
            samples.append(sample)
            report["reason"] = f"sample {i}: liquid contact"
            break

        if mode >= 2 and i > 0:
            p1 = (prev_pos[0], prev_pos[1], prev_ground + half_body)
            p2 = (x, y, ground + half_body)
            static_blocked = not resolver.line_of_sight(*p1, *p2)
            dyn_blocked, blocker_guid = overlay.is_line_of_sight_blocked(phasemask, p1, p2)
            if static_blocked or dyn_blocked:
                sample["reject"] = ("static obstacle" if static_blocked else
                                    f"dynamic obstacle GO {blocker_guid}")
                samples.append(sample)
                report["reason"] = f"sample {i}: {sample['reject']}"
                break

        samples.append(sample)
        prev_ground = ground
        prev_pos = (x, y, ground)

    report["samples"] = samples
    if len(samples) == sample_count + 1 and all("reject" not in s for s in samples):
        report["accepted"] = True
        report["reason"] = None
    return report
