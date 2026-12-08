"""Synthesize the Wintergrasp fortress gameobjects for offline collision testing.

The fortress walls/towers/gates are spawned at runtime by BattlefieldWG
(``SpawnGameObject(WGGameObjectBuilding[i].entry, ...)``) - they are NOT rows in
the ``gameobject`` table, so the dynamic overlay never sees them from a plain DB
load. This module reconstructs them from the ``WGGameObjectBuilding`` spawn table
in ``BattlefieldWG.h`` and wires each into a gameobject row the overlay can load.

Destruction swaps the model: an intact ``Wg_Wall01.wmo`` becomes the rubble
``Wg_Wall01D.wmo`` (display 7874), a tower ``Wg_Tower01`` -> ``Wg_Tower01D``, a
gate ``Wg_Gate01`` -> ``Wg_Gate01D``. The "D" suffix is the retail convention; we
resolve the destroyed displayId by matching that model name in
``GameObjectModels.dtree`` rather than trusting the template's damaged field.
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

# Source of the spawn table (read-only reference).
_HEADER = Path("/root/azerothcore-wotlk/src/server/game/Battlefield/Zones/BattlefieldWG.h")

# entry -> (x, y, z, orientation, wg_type_name). Parsed from WGGameObjectBuilding[].
_Row = Tuple[int, float, float, float, float, str]

# Regex for: { 190219, 3749, 5371.46f, 3047.47f, 407.571f, 3.14159f, BATTLEFIELD_WG_OBJECTTYPE_WALL, 0, 0 },
_LINE = re.compile(
    r"""\{\s*(?P<entry>\d+),\s*(?P<ws>\d+),\s*"""
    r"""(?P<x>-?\d+(?:\.\d+)?)f?,\s*(?P<y>-?\d+(?:\.\d+)?)f?,\s*"""
    r"""(?P<z>-?\d+(?:\.\d+)?)f?,\s*(?P<o>-?\d+(?:\.\d+)?)f?,\s*"""
    r"""BATTLEFIELD_WG_OBJECTTYPE_(?P<type>\w+)\s*,"""
)


def parse_spawn_table(header: Optional[Path] = None) -> List[_Row]:
    """Parse WGGameObjectBuilding[] entries -> [(entry, x, y, z, o, type), ...]."""
    header = header or _HEADER
    text = header.read_text(encoding="utf-8", errors="replace")
    # Only the WGGameObjectBuilding array body.
    m = re.search(r"WGGameObjectBuilding\[WG_MAX_OBJ\]\s*=\s*\{(.*?)\n\};", text, re.S)
    if not m:
        raise ValueError("WGGameObjectBuilding array not found in header")
    body = m.group(1)
    rows: List[_Row] = []
    for lm in _LINE.finditer(body):
        rows.append((
            int(lm.group("entry")),
            float(lm.group("x")), float(lm.group("y")), float(lm.group("z")),
            float(lm.group("o")),
            lm.group("type"),
        ))
    return rows


def _intact_display_ids(entries: List[int]) -> Dict[int, int]:
    from core.api import sql
    fmt = ",".join(str(e) for e in entries)
    rows = sql(f"SELECT entry, displayId FROM gameobject_template WHERE entry IN ({fmt})")
    return {int(r["entry"]): int(r["displayId"]) for r in rows}


def _destroyed_display_by_name() -> Dict[str, int]:
    """model-name (lowercased, e.g. 'wg_wall01d.wmo') -> displayId."""
    from core.terrain.dynamic_objects import parse_gameobject_models
    models = parse_gameobject_models()
    out: Dict[str, int] = {}
    for disp, (_iswmo, name, _lo, _hi) in models.items():
        out[name.lower()] = disp
    return out


def resolve_destroyed_display(intact_display: int,
                              by_name: Dict[str, int]) -> Optional[int]:
    """Intact Wg_Wall01 -> destroyed Wg_Wall01D display, via model-name convention."""
    from core.terrain.dynamic_objects import parse_gameobject_models
    models = parse_gameobject_models()
    entry = models.get(intact_display)
    if not entry:
        return None
    _iswmo, name, _lo, _hi = entry
    stem, ext = (name.rsplit(".", 1) + [""])[:2] if "." in name else (name, "")
    # Wg_Wall01.wmo -> Wg_Wall01D.wmo ; Wg_Tower01.wmo -> Wg_Tower01D.wmo
    destroyed_name = f"{stem}D.{ext}" if ext else f"{stem}D"
    return by_name.get(destroyed_name.lower())


def build_fortress_rows(state: str = "destroyed",
                        entries: Optional[List[int]] = None) -> List[Dict[str, Any]]:
    """Reconstruct fortress gameobject rows for the dynamic overlay.

    ``state``:
      - ``"intact"``    : walls/towers use their intact display, collision on.
      - ``"destroyed"`` : walls/towers/gates use the "D" rubble display, collision on.
      - ``"absent"``    : walls removed entirely (open field) - collision off.

    Returns gameobject rows shaped like ``load_map_gameobjects`` output:
    ``{guid, id, position_x/y/z, orientation, state, phaseMask, displayId, type, name}``.
    """
    rows = parse_spawn_table()
    if entries is not None:
        wanted = set(entries)
        rows = [r for r in rows if r[0] in wanted]

    entry_list = [r[0] for r in rows]
    intact = _intact_display_ids(entry_list)
    by_name = _destroyed_display_by_name()

    out: List[Dict[str, Any]] = []
    guid = 900000  # synthetic guid space, well above live spawns
    for entry, x, y, z, o, wg_type in rows:
        disp = intact.get(entry)
        if disp is None:
            continue
        if state == "destroyed":
            ddisp = resolve_destroyed_display(disp, by_name)
            if ddisp is not None:
                disp = ddisp
        # Collision gating: READY(1) enables collision for non-transport GOs.
        # "absent" -> state ACTIVE(0) so the overlay drops it.
        go_state = 0 if state == "absent" else 1
        out.append({
            "guid": guid,
            "id": entry,
            "position_x": x, "position_y": y, "position_z": z,
            "orientation": o,
            "state": go_state,
            "phaseMask": 1,
            "displayId": disp,
            "type": 33,  # DESTRUCTIBLE_BUILDING
            "name": f"WG fortress {wg_type} {entry}",
        })
        guid += 1
    return out


def fortress_breach_reference() -> Dict[str, Any]:
    """The breach wall (entry 190374) and its neighbours, for test anchoring."""
    return {
        "breach_wall": {"entry": 190374, "x": 5162.27, "y": 2883.04, "z": 410.256,
                        "o": 1.57952, "intact_display": 7877, "destroyed_display": 7874},
        "sw_keep_tower": {"entry": 190373, "x": 5163.76, "y": 2932.23, "z": 409.19},
        "se_keep_tower": {"entry": 190377, "x": 5166.4, "y": 2748.37, "z": 409.188},
        "fortress_gate": {"entry": 190375, "x": 5162.99, "y": 2841.23, "z": 410.162},
    }