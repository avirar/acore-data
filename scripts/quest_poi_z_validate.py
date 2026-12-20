#!/usr/bin/env python3
"""Validate and rerank baked quest POI Z candidates.

Every `playerbots_quest_poi_z` row is checked against the map collision
mesh at its POI point `(X, Y, Z)`:

* the Z must sit on the real floor (within 2.5 yd of the floor below),
* the point must be open navigable space (Nav3D validity: floor clearance,
  >=2.5 yd headroom, 0.5 yd wall probes, cave/rock enclosure check),
* `WalkablePoints` are filtered to samples that pass the same checks.

Invalid rows get `NavmeshOk=0` (excluded by QuestPoiZStore::LookupAll).
Rows are re-ranked per (QuestId, PoiIdx, MapIdx, MapId): valid first, then
confidence, headroom (open floor beats a ceiling ledge), navmesh poly
count, trigger evidence, then Z. Also reports POI groups with no valid
candidate left.

Run:
  ACORE_DATA_PATH=~/azerothcore-wotlk/env/dist/bin \
    .venv/bin/python3 scripts/quest_poi_z_validate.py --workers 16 --apply
"""
from __future__ import annotations

import argparse
import csv
import math
import multiprocessing as mp
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

_WORKER = None


def _init_worker():
    global _WORKER
    from core.terrain.map_resolver import MapResolver
    from core.terrain.nav3d import Nav3DSearch
    _WORKER = {"res": {}, "search": {}, "MapResolver": MapResolver, "Nav3DSearch": Nav3DSearch}


def _get(map_id):
    res = _WORKER["res"].get(map_id)
    if res is None:
        res = _WORKER["MapResolver"](map_id)
        _WORKER["res"][map_id] = res
        _WORKER["search"][map_id] = _WORKER["Nav3DSearch"](
            res, cell_size=4.0, clearance=0.5, margin=0.25, wall_clearance=0.5)
    return res, _WORKER["search"][map_id]


def _parse_walkable(text):
    pts = []
    for part in (text or "").split(";"):
        f = part.split(",")
        if len(f) == 3:
            try:
                pts.append((float(f[0]), float(f[1]), float(f[2])))
            except ValueError:
                pass
    return pts


def _point_ok(res, search, x, y, z):
    """Snap a candidate to the real floor at its XY, then check open space.

    quest_poi_points XY are often outline vertices and the baked navmesh Z
    can come from a slope or another level of the same XY (e.g. quest 9048
    XY floor 145 vs baked Z 224). The floor below the baked Z is the
    navigable surface at that XY; candidates buried below a floor or with
    no open space/wall clearance/ceiling are rejected.

    Returns (snapped_z, headroom) or None.
    """
    try:
        floor = res.get_height(x, y, z + 5.0, True, 50.0)
        if floor <= -100000.0:
            # No floor at/below the candidate Z at this XY within 50 yd:
            # it belongs to some other XY/level (a cliff above a cave or a
            # lower chamber below it). Do not snap up to the surface.
            return None
        if not search._air_valid((x, y, floor + 0.5)):
            return None
        ceiling = search._ceiling_z(x, y, floor + 0.5)
        headroom = 50.0 if math.isinf(ceiling) else ceiling - floor
        if headroom < 2.5:
            return None
        return round(floor, 2), round(headroom, 2)
    except Exception:
        return None


def _check_chunk(rows):
    out = []
    for r in rows:
        map_id = int(r["MapId"])
        try:
            res, search = _get(map_id)
        except Exception:
            out.append((r["Id"], 0, None, 0.0, ""))
            continue
        x, y, z = r["X"], r["Y"], float(r["Z"])
        if x is None or y is None:
            out.append((r["Id"], 0, None, 0.0, ""))
            continue
        res_ok = _point_ok(res, search, float(x), float(y), z)
        valid_pts = []
        for (wx, wy, wz) in _parse_walkable(r.get("WalkablePoints")):
            wp = _point_ok(res, search, wx, wy, wz)
            if wp is not None:
                valid_pts.append(f"{wx:.1f},{wy:.1f},{wp[0]:.1f}")
        if res_ok is None:
            out.append((r["Id"], 0, None, 0.0, ""))
        else:
            out.append((r["Id"], 1, res_ok[0], res_ok[1], ";".join(valid_pts)))
    return out


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--workers", type=int, default=8)
    ap.add_argument("--apply", action="store_true")
    ap.add_argument("--out", default="data/quest_poi_z_validate")
    args = ap.parse_args()

    from core.api import sql, _db

    rows = sql("SELECT Id, QuestId, PoiIdx, PointIdx, MapId, Z, Confidence, Evidence, NavmeshOk, "
               "WalkablePoints, `Rank` FROM playerbots_quest_poi_z", db="acore_playerbots")
    print(f"rows: {len(rows)}", flush=True)

    # Joining on multiple duplicates: take the lexicographically first XY per key.
    pts = {}
    for p in sql("SELECT QuestID, Idx1, Idx2, X, Y FROM quest_poi_points", db="acore_world"):
        key = (p["QuestID"], p["Idx1"], p["Idx2"])
        if key not in pts:
            pts[key] = (p["X"], p["Y"])
    work = []
    missing_xy = 0
    for r in rows:
        xy = pts.get((r["QuestId"], r["PoiIdx"], r["PointIdx"]))
        if xy is None:
            missing_xy += 1
            xy = (None, None)
        r["X"], r["Y"] = xy
        work.append(r)
    print(f"missing XY: {missing_xy}", flush=True)

    chunks = [work[i:i + 500] for i in range(0, len(work), 500)]
    results = []
    with mp.Pool(args.workers, initializer=_init_worker) as pool:
        for i, res in enumerate(pool.imap_unordered(_check_chunk, chunks)):
            results.extend(res)
            if (i + 1) % 40 == 0:
                print(f"checked {min((i + 1) * 500, len(work))}/{len(work)}", flush=True)
    print("valid:", sum(1 for r in results if r[1]), "invalid:", sum(1 for r in results if not r[1]), flush=True)

    by_id = {r["Id"]: r for r in rows}
    # Merge validation and rerank per group: valid first, confidence, headroom, navmesh poly count, trigger, Z.
    groups = {}
    for rid, ok, snap_z, headroom, walk in results:
        r = by_id[rid]
        ev = r["Evidence"] or ""
        m_nav = re.search(r"navmesh=(\d+)", ev)
        nav = int(m_nav.group(1)) if m_nav else 0
        m_spawn = re.search(r"spawns=(\d+)", ev)
        spawn = int(m_spawn.group(1)) if m_spawn else 0
        r["NewConfidence"] = min(100, int(r["Confidence"] or 0) + min(6, spawn))
        trigger = 1 if "trigger" in ev else 0
        key = (r["QuestId"], r["PoiIdx"], r["PointIdx"], r["MapId"])
        groups.setdefault(key, []).append((rid, ok, snap_z, headroom, walk, r, nav, trigger))
    updates = []
    uncovered = []
    for key, items in groups.items():
        items.sort(key=lambda t: (-t[1], -int(t[5]["NewConfidence"] or 0), -t[3], -t[6], -t[7], (t[2] or t[5]["Z"])))
        if not any(t[1] for t in items):
            uncovered.append(key)
        for rank, (rid, ok, snap_z, headroom, walk, r, nav, trigger) in enumerate(items, start=1):
            walk_out = walk if ok else ""
            z_out = snap_z if ok else float(r["Z"])
            if (int(r["NavmeshOk"]), r["WalkablePoints"] or "", int(r["Rank"]), float(r["Z"]),
                    int(r["Confidence"] or 0)) != (ok, walk_out, rank, z_out, r["NewConfidence"]):
                updates.append((ok, float(r["Z"]) if not ok else z_out, rank, walk_out,
                                r["NewConfidence"], rid))
    print(f"updates: {len(updates)}; POI points with no valid candidate: {len(uncovered)}", flush=True)

    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    with open(out / "invalid_candidates.csv", "w", newline="") as fh:
        w = csv.writer(fh)
        w.writerow(["Id", "QuestId", "PoiIdx", "PointIdx", "MapId", "X", "Y", "Z", "Evidence"])
        for rid, ok, snap_z, headroom, walk in results:
            if not ok:
                r = by_id[rid]
                w.writerow([rid, r["QuestId"], r["PoiIdx"], r["PointIdx"], r["MapId"],
                            r["X"], r["Y"], r["Z"], r["Evidence"]])
    with open(out / "uncovered_poi_points.csv", "w", newline="") as fh:
        w = csv.writer(fh)
        w.writerow(["QuestId", "PoiIdx", "PointIdx", "MapId"])
        w.writerows(uncovered)

    if args.apply:
        conn = _db()._get_connection("acore_playerbots")
        cur = conn.cursor()
        cur.execute("START TRANSACTION")
        cur.executemany("UPDATE playerbots_quest_poi_z SET NavmeshOk=%s, Z=%s, `Rank`=%s, "
                        "WalkablePoints=%s, Confidence=%s WHERE Id=%s", updates)
        conn.commit()
        cur.close()
        print("applied", len(updates), "updates", flush=True)
    print("wrote", out, flush=True)


if __name__ == "__main__":
    main()
