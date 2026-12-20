#!/usr/bin/env python3
"""Generate travel-node additions from baked quest POI Z points.

The travel graph covers NPC hubs (innkeepers, flight masters, spirit
healers), bosses, transports and portals, but not ordinary quest
objectives inside caves/WMO interiors (e.g. Uldis GO 192181). A bot
heading to such a POI must otherwise fall back to expensive 3D A*.

This script reads `acore_playerbots.playerbots_quest_poi_z` (best-ranked
row per QuestId/PoiIdx/MapId) and emits candidate nodes where:

* the POI is interior/underground (below the terrain surface in a WMO
  cave, not outdoors, or inside a VMAP model),
* no existing travel node is within `--min-dist` yards (default 200;
  tighter spacing keeps local 3D A* fallback short),
* candidates are clustered on a 50 yd grid (one node per cluster,
  preferring the highest confidence/first-ranked POI point).

Output: SQL update for `data/sql/playerbots/updates/` (INSERTs into
playerbots_travelnode with linked=0 so the normal generator links them)
plus a CSV report. Nothing is applied to the database.

Run:
  ACORE_DATA_PATH=~/azerothcore-wotlk/env/dist/bin \
    .venv/bin/python3 scripts/travel_node_poi_additions.py --dry-run
"""
from __future__ import annotations

import argparse
import csv
import math
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from core.api import sql  # noqa: E402
from core.terrain.map_resolver import MapResolver  # noqa: E402
from core.terrain.nav3d import Nav3DSearch  # noqa: E402

BUCKET = 200.0


class NodeIndex:
    """Spatial bucket index of existing travel nodes by map."""

    def __init__(self, nodes):
        self.maps = {}
        for n in nodes:
            self.maps.setdefault(int(n["map_id"]), {}).setdefault(
                self._key(n["x"], n["y"]), []).append(n)

    @staticmethod
    def _key(x, y):
        return (int(math.floor(x / BUCKET)), int(math.floor(y / BUCKET)))

    def within(self, map_id, x, y, z, dist, max_dz=25.0):
        # A node on another floor (e.g. the cliff above a cave) does not
        # cover the point: require the same vertical level band.
        buckets = self.maps.get(map_id)
        if not buckets:
            return False
        bx, by = self._key(x, y)
        reach = int(math.ceil(dist / BUCKET))
        for dx in range(-reach, reach + 1):
            for dy in range(-reach, reach + 1):
                for n in buckets.get((bx + dx, by + dy), ()):
                    if abs(n["z"] - z) > max_dz:
                        continue
                    if math.hypot(n["x"] - x, n["y"] - y) <= dist:
                        return True
        return False

    def add(self, map_id, x, y, z):
        self.maps.setdefault(map_id, {}).setdefault(
            self._key(x, y), []).append({"x": x, "y": y, "z": z})


def _walkable_points(text):
    out = []
    for part in (text or "").split(";"):
        f = part.split(",")
        if len(f) == 3:
            try:
                out.append((float(f[0]), float(f[1]), float(f[2])))
            except ValueError:
                pass
    return out


def is_interior(res: MapResolver, x, y, z) -> bool:
    """True when the point is in a cave/WMO interior, not open outdoors."""
    try:
        gh = res.get_grid_height(x, y)
        if gh > -100000.0 and z < gh - 10.0:
            return True  # below the terrain surface (cave/tunnel)
        status = res.get_full_terrain_status(x, y, z)
        if not status.outdoors:
            return True
        tree = res._tree()
        if tree is not None:
            from core.terrain.vmap.tree import to_internal
            tree.ensure_tiles_for_point(x, y, radius=1)
            if tree.get_location_info(to_internal(x, y, z)) is not None:
                return True
    except Exception:
        return False
    return False


def load_poi_rows():
    """All candidate rows grouped by (QuestId, PoiIdx, MapId).

    Every ranked row contributes its walkable points: the best-ranked
    candidate can be a ledge near the ceiling (e.g. quest 12998 rank 1 at
    z=823) while the objective floor is a lower-ranked candidate (rank 2,
    z=792). The caller scores candidates by clearance.
    """
    rows = sql("""
        SELECT z.QuestId, z.PoiIdx, z.PointIdx, z.MapId, z.Z, z.`Rank` AS rk,
               z.Confidence, z.WalkablePoints, p.X, p.Y
        FROM acore_playerbots.playerbots_quest_poi_z z
        LEFT JOIN acore_world.quest_poi_points p
          ON p.QuestID = z.QuestId AND p.Idx1 = z.PoiIdx AND p.Idx2 = z.PointIdx
        ORDER BY z.QuestId, z.PoiIdx, z.MapId, z.`Rank`, z.Confidence DESC, z.Id
    """, db="acore_world")
    groups = {}
    for r in rows:
        key = (r["QuestId"], r["PoiIdx"], r["MapId"])
        groups.setdefault(key, []).append(r)
    return groups


def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--min-dist", type=float, default=200.0,
                    help="minimum distance to an existing travel node (yd)")
    ap.add_argument("--cluster", type=float, default=50.0,
                    help="dedupe cluster size (yd)")
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--out-dir", default="data/travel_node_poi")
    ap.add_argument("--date", default="2026_12_21")
    args = ap.parse_args()

    existing = sql("SELECT id, map_id, x, y, z FROM playerbots_travelnode",
                   db="acore_playerbots")
    index = NodeIndex(existing)
    nodes = sql("SELECT id, name, map_id, x, y, z FROM playerbots_travelnode",
                db="acore_playerbots")
    next_id = max(n["id"] for n in nodes) + 1

    poi_rows = load_poi_rows()
    print(f"POI groups: {len(poi_rows)}")
    resolvers = {}
    searchers = {}
    clusters = {}  # (map, cx, cy) -> candidate
    stats = {"no_xy": 0, "near_node": 0, "not_interior": 0, "invalid": 0,
             "candidate": 0, "clustered": 0}

    def candidate_score(map_id, res, x, y, z):
        """Clearance score for a floor point; None when unusable.

        A node must sit in open interior air with body clearance on all
        sides (Nav3D air validity, 1yd walls, ceiling 2.5yd) and is scored
        by headroom so the open cave floor beats a ledge near the ceiling.
        """
        search = searchers.get(map_id)
        if search is None:
            search = Nav3DSearch(res, cell_size=4.0)
            searchers[map_id] = search
        pz = z + 0.6
        if not search._air_valid((x, y, pz)):
            return None
        ceiling = search._ceiling_z(x, y, pz)
        headroom = 40.0 if math.isinf(ceiling) else min(ceiling - pz, 40.0)
        if headroom < 2.5:
            return None
        return headroom

    for key, group in poi_rows.items():
        map_id = int(key[2])
        res = resolvers.get(map_id)
        if res is None:
            try:
                res = MapResolver(map_id)
            except Exception:
                res = False
            resolvers[map_id] = res
        if res is False:
            continue
        best = None  # (score, confidence, -rank, x, y, z, row)
        any_points = False
        for r in group:
            pts = _walkable_points(r["WalkablePoints"])
            if not pts and r["X"] is not None:
                pts = [(float(r["X"]), float(r["Y"]), float(r["Z"]))]
            if not pts:
                stats["no_xy"] += 1
                continue
            any_points = True
            for (x, y, z) in pts:
                if index.within(map_id, x, y, z, args.min_dist):
                    stats["near_node"] += 1
                    continue
                if not is_interior(res, x, y, z):
                    stats["not_interior"] += 1
                    continue
                score = candidate_score(map_id, res, x, y, z)
                if score is None:
                    stats["invalid"] += 1
                    continue
                cand_key = (score, r["Confidence"] or 0, -(r["rk"] or 99))
                if best is None or cand_key > best[0]:
                    best = (cand_key, x, y, z, r)
        if best is None:
            continue
        stats["candidate"] += 1
        (score, conf, neg_rank), x, y, z, r = best
        cx, cy = int(math.floor(x / args.cluster)), int(math.floor(y / args.cluster))
        ckey = (map_id, cx, cy)
        cand = {"quest": r["QuestId"], "poi": r["PoiIdx"], "map": map_id,
                "x": x, "y": y, "z": z, "confidence": conf, "rank": -neg_rank,
                "score": round(score, 1)}
        prev = clusters.get(ckey)
        if prev is None:
            clusters[ckey] = cand
            stats["clustered"] += 1
        elif (cand["score"], cand["confidence"]) > (prev["score"], prev["confidence"]):
            clusters[ckey] = cand

    print(f"stats: {stats}; nodes to add: {len(clusters)}")
    by_map = {}
    for c in clusters.values():
        by_map[c["map"]] = by_map.get(c["map"], 0) + 1
    print("by map:", dict(sorted(by_map.items(), key=lambda kv: -kv[1])))

    out = Path(args.out_dir)
    out.mkdir(parents=True, exist_ok=True)
    rows = sorted(clusters.values(), key=lambda c: (c["map"], c["x"], c["y"]))
    with open(out / f"{args.date}_travel_node_poi_additions.csv", "w", newline="") as fh:
        w = csv.DictWriter(fh, fieldnames=["id", "map", "x", "y", "z", "quest", "poi", "confidence"])
        w.writeheader()
        for i, c in enumerate(rows):
            c["new_id"] = next_id + i
            w.writerow({"id": c["new_id"], "map": c["map"], "x": round(c["x"], 2),
                        "y": round(c["y"], 2), "z": round(c["z"], 2),
                        "quest": c["quest"], "poi": c["poi"], "confidence": c["confidence"]})
    sql_path = out / f"{args.date}_travel_node_poi_additions.sql"
    lines = [
        "-- Travel nodes for quest POI Z points in interior/underground spaces",
        f"-- (> {args.min_dist:.0f} yd from an existing node, {args.cluster:.0f} yd clusters).",
        "-- Generated by acore-data scripts/travel_node_poi_additions.py.",
        "-- linked=0: the server walk-link generation links them to nearby nodes.",
    ]
    for c in rows:
        x, y, z = round(c["x"], 2), round(c["y"], 2), round(c["z"], 2)
        name = f"Quest POI {c['quest']} node".replace("'", "''")
        lines.append(
            f"INSERT INTO `playerbots_travelnode` (`id`,`name`,`map_id`,`x`,`y`,`z`,`linked`) "
            f"VALUES ({c['new_id']}, '{name}', {c['map']}, {x}, {y}, {z}, 0);")
    sql_path.write_text("\n".join(lines) + "\n")
    print("wrote", sql_path, "and", out / f"{args.date}_travel_node_poi_additions.csv")


if __name__ == "__main__":
    main()
