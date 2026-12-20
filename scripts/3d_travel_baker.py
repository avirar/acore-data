#!/usr/bin/env python3
"""Bake pre-baked 3D travel-node paths (swim + free flight) offline.

Reads `playerbots_travelnode` from acore_playerbots, pairs each node with
its K nearest neighbours on the same map (plus flight-master pairs when
given), runs the volumetric Nav3D A* in core/terrain/nav3d.py, and writes:

  --out-dir/<date>_playerbots_travelnode_3d.sql   CREATE TABLE + INSERTs
  --out-dir/<date>_playerbots_travelnode_3d.json  same data, for the viewer
  --out-dir/<date>_playerbots_travelnode_3d.csv   per-pair report

This is the offline counterpart of the C++ startup walk-link generation
and of the uncommitted `src/tools/nav3d_travel_baker` referenced by the
combo/travel-poi-nav3d SQL. Nothing is applied to the database: review
the SQL, then drop it into data/sql/playerbots/updates/ in mod-playerbots.

Run:  .venv/bin/python3 scripts/3d_travel_baker.py --map 0 --k 4
      .venv/bin/python3 scripts/3d_travel_baker.py --map 0 --from 123 --to 456 --medium air
"""
from __future__ import annotations

import argparse
import csv
import json
import math
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from core.api import sql  # noqa: E402
from core.terrain.map_resolver import MapResolver  # noqa: E402
from core.terrain.nav3d import Nav3DSearch  # noqa: E402

TYPE_SWIM = 7
TYPE_FREE_FLIGHT = 8


def load_nodes(map_id: int | None) -> list[dict]:
    q = "SELECT id, name, map_id, x, y, z FROM playerbots_travelnode"
    if map_id is not None:
        q += f" WHERE map_id = {int(map_id)}"
    return sql(q, db="acore_playerbots")


def candidate_pairs(nodes: list[dict], k: int) -> list[tuple[dict, dict]]:
    """Nearest-K pairs per node on the same map (2D distance, like fDist)."""
    by_map: dict[int, list[dict]] = {}
    for n in nodes:
        by_map.setdefault(n["map_id"], []).append(n)
    pairs: set[tuple[int, int]] = set()
    for group in by_map.values():
        for a in group:
            nearest = sorted(
                (math.hypot(a["x"] - b["x"], a["y"] - b["y"]), b["id"], b)
                for b in group if b["id"] != a["id"])[:k]
            for _, bid, b in nearest:
                pairs.add((min(a["id"], bid), max(a["id"], bid)))
    by_id = {n["id"]: n for n in nodes}
    return [(by_id[i], by_id[j]) for i, j in sorted(pairs)]


def bake_pair(resolver: MapResolver, a: dict, b: dict, medium: str,
              cell_size: float, clearance: float) -> dict:
    search = Nav3DSearch(resolver, cell_size=cell_size, clearance=clearance)
    result = search.find_path((a["x"], a["y"], a["z"]), (b["x"], b["y"], b["z"]), medium)
    return {
        "from": a["id"], "to": b["id"], "map": a["map_id"], "medium": medium,
        "ok": result.ok, "direct": result.direct, "points": result.points,
        "distance": round(result.distance, 2), "expanded": result.expanded,
        "error": result.error,
    }


def _sql_str(s: str) -> str:
    return "'" + str(s).replace("'", "''") + "'"


def write_sql(records: list[dict], path: Path, date: str) -> None:
    lines = [
        f"-- 3D travel-node paths baked {date} by scripts/3d_travel_baker.py.",
        "-- Pre-baked swim/free-flight paths. Not part of the 2D travel graph:",
        "-- a node pair can have a walk path and a 3D path at the same time.",
        "-- Review before installing; do not apply over the walk-link regen.",
        "",
        "CREATE TABLE IF NOT EXISTS `playerbots_travelnode_link3d` (",
        "`node_id` mediumint(8) NOT NULL, `to_node_id` mediumint(8) NOT NULL,",
        "`type` tinyint(3) NOT NULL, `distance` float NOT NULL DEFAULT 0,",
        "`swim_distance` float NOT NULL DEFAULT 0, `extra_cost` float NOT NULL DEFAULT 0,",
        "`calculated` tinyint(1) NOT NULL DEFAULT 0,",
        "PRIMARY KEY (`node_id`,`to_node_id`,`type`)) ENGINE=MyISAM DEFAULT CHARSET=utf8 ROW_FORMAT=FIXED;",
        "",
        "CREATE TABLE IF NOT EXISTS `playerbots_travelnode_path3d` (",
        "`node_id` mediumint(8) NOT NULL, `to_node_id` mediumint(8) NOT NULL,",
        "`type` tinyint(3) NOT NULL, `nr` mediumint(8) NOT NULL, `map_id` mediumint(8) NOT NULL,",
        "`x` float NOT NULL, `y` float NOT NULL, `z` float NOT NULL,",
        "PRIMARY KEY (`node_id`,`to_node_id`,`type`,`nr`)) ENGINE=MyISAM DEFAULT CHARSET=utf8 ROW_FORMAT=FIXED;",
        "",
    ]
    for rec in records:
        if not rec["ok"]:
            continue
        t = TYPE_SWIM if rec["medium"] == "swim" else TYPE_FREE_FLIGHT
        for a, b in ((rec["from"], rec["to"]), (rec["to"], rec["from"])):
            pts = rec["points"] if (a, b) == (rec["from"], rec["to"]) else rec["points"][::-1]
            lines.append(
                f"INSERT INTO `playerbots_travelnode_link3d` VALUES "
                f"({a},{b},{t},{rec['distance']},0,0,1);")
            for nr, (x, y, z) in enumerate(pts):
                lines.append(
                    f"INSERT INTO `playerbots_travelnode_path3d` VALUES "
                    f"({a},{b},{t},{nr},{rec['map']},{x:.2f},{y:.2f},{z:.2f});")
    path.write_text("\n".join(lines) + "\n")


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--map", type=int, help="restrict to one map id")
    ap.add_argument("--from", dest="frm", type=int, help="single pair: from node")
    ap.add_argument("--to", type=int, help="single pair: to node")
    ap.add_argument("--medium", choices=["air", "swim", "both"], default="both")
    ap.add_argument("--k", type=int, default=4, help="nearest-K neighbours per node")
    ap.add_argument("--cell", type=float, default=2.0)
    ap.add_argument("--clearance", type=float, default=0.5)
    ap.add_argument("--out-dir", default="data/3d_travel_baker")
    ap.add_argument("--date", default="2026_12_20")
    args = ap.parse_args()

    mediums = ["air", "swim"] if args.medium == "both" else [args.medium]
    if args.frm is not None and args.to is not None:
        rows = load_nodes(args.map)
        by_id = {n["id"]: n for n in rows}
        if args.frm not in by_id or args.to not in by_id:
            print(f"node {args.frm} or {args.to} not found", file=sys.stderr)
            return 1
        pairs = [(by_id[args.frm], by_id[args.to])]
    else:
        nodes = load_nodes(args.map)
        if not nodes:
            print("no travel nodes loaded", file=sys.stderr)
            return 1
        pairs = candidate_pairs(nodes, args.k)
    print(f"{len(pairs)} candidate pairs, mediums={mediums}")

    records = []
    for a, b in pairs:
        resolver = MapResolver(a["map_id"])
        for medium in mediums:
            rec = bake_pair(resolver, a, b, medium, args.cell, args.clearance)
            records.append(rec)
            print(f"{a['id']}->{b['id']} {medium}: "
                  f"{'OK' if rec['ok'] else 'FAIL'} pts={len(rec['points'])} "
                  f"dist={rec['distance']} expanded={rec['expanded']} {rec['error']}")
    out = Path(args.out_dir)
    out.mkdir(parents=True, exist_ok=True)
    (out / f"{args.date}_playerbots_travelnode_3d.json").write_text(
        json.dumps(records, indent=1))
    with open(out / f"{args.date}_playerbots_travelnode_3d.csv", "w", newline="") as fh:
        w = csv.DictWriter(fh, fieldnames=["from", "to", "map", "medium", "ok",
                                           "direct", "distance", "expanded", "error"])
        w.writeheader()
        for rec in records:
            w.writerow({k: rec[k] for k in w.fieldnames})
    write_sql(records, out / f"{args.date}_playerbots_travelnode_3d.sql", args.date)
    print(f"wrote {len(records)} records to {out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
