#!/usr/bin/env python3
"""Generate the mmaps_generator default-state structural gameobject injection file.

The generator bakes static world vmaps into mmaps. Navigation-relevant game objects spawned
from the world database are not part of those vmaps, so the default navmesh misses walls,
gates, platforms, and trapdoors unless they are injected as default-state geometry.

This tool queries ``acore_world.gameobject``/``gameobject_template`` and matches the same
inclusion rules as the server's runtime dynamic navmesh rebuild:

  * GO template types: 33 (destructible building), 35 (trapdoor), 0 (door).
  * Default collision state: ``gameobject.state == GO_STATE_READY`` (1); open doors and
    inactive trapdoors are not baked (their default navmesh is open).
  * Type 0 doors are included only when the model's rotated world AABB max dimension is at
    least 4 yards (large gates/platforms/floors/elevators; small doors stay on query-time
    collision handling and avoid pointless runtime rebuilds).
  * The display model must exist in ``GameObjectModels.dtree`` and its ``.vmo`` file must
    exist under ``vmaps/``.
  * Duplicate phase spawn rows at the same transform are emitted once.

Scripted/spawned structures that are not world DB spawns (e.g. Wintergrasp fortress pieces)
remain explicit ``objectInjections`` entries in ``mmaps-config.yaml``.

Output is deterministic YAML suitable for
``mmaps_generator/mmaps-config.yaml``'s ``defaultObjectInjectionsFile``.

Run:
  .venv/bin/python3 scripts/mmaps_default_object_injections.py
"""
from __future__ import annotations

import argparse
import json
import math
import os
import struct
import sys
from collections import Counter, defaultdict
from pathlib import Path
from typing import Dict, List, Tuple

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from core.api import sql
from core.terrain.coords import get_data_paths

VMAP_MAGIC = b"VMAP_4.8"
STRUCTURAL_TYPES = (0, 33, 35)
GO_TYPE_DOOR = 0
GO_STATE_READY = 1
LARGE_DOOR_MIN_EXTENT_YARDS = 4.0


def parse_gameobject_models(dtree_path: Path) -> Dict[int, Tuple[bool, str, Tuple[float, float, float], Tuple[float, float, float]]]:
    """Parse vmaps/GameObjectModels.dtree (mirrors LoadGameObjectModelList)."""
    data = dtree_path.read_bytes()
    if data[:8] != VMAP_MAGIC:
        raise ValueError(f"{dtree_path}: bad magic {data[:8]!r}, expected {VMAP_MAGIC!r}")

    models = {}
    off = 8
    n = len(data)
    while off + 4 + 1 + 4 <= n:
        (display_id,) = struct.unpack_from("<I", data, off)
        off += 4
        (is_wmo,) = struct.unpack_from("<B", data, off)
        off += 1
        (name_length,) = struct.unpack_from("<I", data, off)
        off += 4
        if off + name_length + 24 > n:
            break
        name = data[off:off + name_length].decode("utf-8", "replace").rstrip("\x00")
        off += name_length
        lo = struct.unpack_from("<3f", data, off)
        off += 12
        hi = struct.unpack_from("<3f", data, off)
        off += 12
        models[display_id] = (bool(is_wmo), name, lo, hi)
    return models


def rotated_bounds_extent(lo: Tuple[float, float, float], hi: Tuple[float, float, float],
                          yaw: float, scale: float) -> float:
    """Max extent of the yaw-rotated, scaled local AABB (matches GameObjectModel bounds)."""
    ex = abs((hi[0] - lo[0]) * scale)
    ey = abs((hi[1] - lo[1]) * scale)
    ez = abs((hi[2] - lo[2]) * scale)
    c = abs(math.cos(yaw))
    s = abs(math.sin(yaw))
    rx = c * ex + s * ey
    ry = s * ex + c * ey
    return max(rx, ry, ez)


def fmt_float(value: float) -> str:
    if abs(value) < 0.0000005:
        value = 0.0
    text = f"{value:.6f}".rstrip("0").rstrip(".")
    return text if text and text != "-0" else "0"


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    default_src = os.environ.get("ACORE_SRC_ROOT", "/root/azerothcore-wotlk")
    parser.add_argument(
        "--output",
        default=str(Path(default_src) / "src/tools/mmaps_generator/mmaps-default-gameobjects.yaml"),
        help="output YAML path (default: ACORE_SRC_ROOT/src/tools/mmaps_generator/mmaps-default-gameobjects.yaml)",
    )
    parser.add_argument("--data-path", default=None,
                        help="client data directory containing vmaps/ (default: ACORE data path detection)")
    args = parser.parse_args()

    data_path = Path(args.data_path) if args.data_path else get_data_paths()["vmaps"].parent
    vmaps_dir = data_path / "vmaps"
    dtree_path = vmaps_dir / "GameObjectModels.dtree"
    models = parse_gameobject_models(dtree_path)

    rows = sql(
        "SELECT g.map, g.position_x, g.position_y, g.position_z, g.orientation, g.state, "
        "t.type, t.displayId, t.size "
        "FROM gameobject g JOIN gameobject_template t ON t.entry = g.id "
        "WHERE t.type IN (0, 33, 35)"
    )

    entries = {}
    skipped_missing_model = 0
    skipped_state = 0
    skipped_small_door = 0

    for row in rows:
        go_type = int(row["type"])
        state = int(row["state"])
        if state != GO_STATE_READY:
            skipped_state += 1
            continue

        display_id = int(row["displayId"])
        model = models.get(display_id)
        if model is None or not model[1]:
            skipped_missing_model += 1
            continue

        _is_wmo, name, lo, hi = model
        scale = float(row["size"] or 1.0)
        orientation = float(row["orientation"] or 0.0)
        if go_type == GO_TYPE_DOOR:
            if rotated_bounds_extent(lo, hi, orientation, scale) < LARGE_DOOR_MIN_EXTENT_YARDS:
                skipped_small_door += 1
                continue

        if not (vmaps_dir / f"{name}.vmo").exists():
            print(f"ERROR: missing model file for displayId {display_id}: {vmaps_dir / (name + '.vmo')}",
                  file=sys.stderr)
            return 1

        map_id = int(row["map"])
        x = round(float(row["position_x"]), 6) + 0.0
        y = round(float(row["position_y"]), 6) + 0.0
        z = round(float(row["position_z"]), 6) + 0.0
        o = round(orientation, 6) + 0.0
        scale = round(scale, 6)
        key = (map_id, name, x, y, z, o, scale)
        if key not in entries:
            entries[key] = {
                "mapId": map_id,
                "name": name,
                "x": x,
                "y": y,
                "z": z,
                "o": o,
                "scale": scale,
            }

    by_map: Dict[int, List[dict]] = defaultdict(list)
    for entry in entries.values():
        by_map[entry["mapId"]].append(entry)

    lines = [
        "# Generated by acore-data scripts/mmaps_default_object_injections.py -- do not edit by hand.",
        "# Default-state structural gameobjects (types 0 large doors/gates/platforms, 33 buildings,",
        "# 35 trapdoors) baked into world mmaps by mmaps_generator.",
        "objectInjections:",
    ]
    total = 0
    for map_id in sorted(by_map):
        map_entries = sorted(
            by_map[map_id],
            key=lambda e: (e["name"], e["x"], e["y"], e["z"], e["o"], e["scale"]),
        )
        lines.append(f"  - mapId: {map_id}")
        lines.append("    models:")
        for e in map_entries:
            total += 1
            lines.append(f"      - name: {json.dumps(e['name'])}")
            lines.append(f"        x: {fmt_float(e['x'])}")
            lines.append(f"        y: {fmt_float(e['y'])}")
            lines.append(f"        z: {fmt_float(e['z'])}")
            lines.append(f"        o: {fmt_float(e['o'])}")
            lines.append(f"        scale: {fmt_float(e['scale'])}")
    lines.append("")

    output = Path(args.output)
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text("\n".join(lines), encoding="utf-8")

    by_type = Counter()
    for row in rows:
        if int(row["state"]) != GO_STATE_READY:
            continue
        display_id = int(row["displayId"])
        model = models.get(display_id)
        if model is None or not model[1]:
            continue
        if int(row["type"]) == GO_TYPE_DOOR and rotated_bounds_extent(
                model[2], model[3], float(row["orientation"] or 0.0), float(row["size"] or 1.0)
        ) < LARGE_DOOR_MIN_EXTENT_YARDS:
            continue
        by_type[int(row["type"])] += 1

    print(f"Wrote {total} injections across {len(by_map)} maps to {output}")
    print(f"  skipped: state={skipped_state} missing_model={skipped_missing_model} small_door={skipped_small_door}")
    print(f"  per-type rows (before phase dedupe): {dict(sorted(by_type.items()))}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
