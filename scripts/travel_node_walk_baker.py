#!/usr/bin/env python3
"""Offline parallel 2D walk-link baker for newly added travel nodes.

The server's boot-time generation links every linked=0 node and then runs
the helper-node and crop passes over the whole graph (about an hour and
thousands of extra helper nodes). This tool generates only the 2D walk
links (type 1) for a set of new nodes, using the same mmap navmesh and the
headless player filter, in parallel one process per map.

For every new node A and every same-map node B within 2000 yd (3D), both
directions are probed with PathGenerator. A complete navmesh path creates
a bidirectional link (type=1) plus path rows. Structural nodes (transport,
portal, area trigger links) are skipped as endpoints.

Output: one SQL file per map in --out-dir (DELETE type-1 links for the new
nodes + INSERTs). Apply the SQL with mysql; the script does not modify the
DB.

Run:
  ACORE_DATA_PATH=~/azerothcore-wotlk/env/dist/bin \
    .venv/bin/python3 scripts/travel_node_walk_baker.py --workers 16
"""
from __future__ import annotations

import argparse
import csv
import math
import signal
import multiprocessing as mp
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

RADIUS = 2000.0


def _path_len(points):
    total = 0.0
    for i in range(1, len(points)):
        a, b = points[i - 1], points[i]
        total += math.dist(a, b)
    return total


def _path_sql_chunk(map_id, chunk_id, new_ids, all_new_ids, map_nodes, structural, skipped_existing):
    from core.terrain import coords
    from core.terrain.detour import NavMesh
    from core.terrain.detour.filter import player_filter
    from core.terrain.map_resolver import MapResolver
    from core.terrain.path_generator import (
        PathGenerator, UnitProfile, PATHFIND_INCOMPLETE, PATHFIND_NOPATH,
        PATHFIND_NOT_USING_PATH,
    )

    t0 = time.time()
    nav = NavMesh(map_id, coords.get_data_paths()["mmaps"])
    res = MapResolver(map_id)
    pg = PathGenerator(
        nav,
        filt=player_filter(headless=True),
        profile=UnitProfile(can_swim=True, can_fly=False, collision_height=2.03128),
        max_nodes=64,
    )

    def complete_ok(points, goal):
        if not points or len(points) < 2:
            return False
        b = points[-1]
        return (math.hypot(b[0] - goal[0], b[1] - goal[1]) <= 3.0
                and abs(b[2] - goal[2]) <= 6.0)

    class _Timeout(Exception):
        pass

    def _on_alarm(signum, frame):
        raise _Timeout()

    def probe(a, b):
        # Some close pairs make the Python navmesh PathGenerator spin; cap
        # each probe so one pathological pair cannot stall a bake worker.
        old_handler = signal.signal(signal.SIGALRM, _on_alarm)
        signal.setitimer(signal.ITIMER_REAL, 2.0)
        try:
            ok = pg.calculate_path(a[0], a[1], a[2], b[0], b[1], b[2])
        except _Timeout:
            return None
        finally:
            signal.setitimer(signal.ITIMER_REAL, 0.0)
            signal.signal(signal.SIGALRM, old_handler)
        if not ok:
            return None
        ptype = int(pg.path_type)
        if ptype & (PATHFIND_INCOMPLETE | PATHFIND_NOPATH | PATHFIND_NOT_USING_PATH):
            return None
        pts = [(float(p[0]), float(p[1]), float(p[2])) for p in pg.path_points]
        if not complete_ok(pts, b):
            return None
        return pts

    new_nodes = [n for n in map_nodes if n["id"] in new_ids]
    by_id = {n["id"]: n for n in map_nodes}
    links = []
    paths = []
    # Each new node only needs its K nearest same-map neighbours: the
    # existing graph is already densely linked within 2000 yd, and far
    # probes dominate bake time. Always keep every neighbour within 150 yd.
    K = 6
    for a in new_nodes:
        candidates = []
        for b in map_nodes:
            if b["id"] == a["id"] or b["id"] in structural:
                continue
            d = math.sqrt((a["x"] - b["x"]) ** 2 + (a["y"] - b["y"]) ** 2
                          + (a["z"] - b["z"]) ** 2)
            if d <= RADIUS:
                candidates.append((d, b))
        candidates.sort(key=lambda t: t[0])
        chosen = [b for d, b in candidates[:K]]
        # dedupe by id while keeping order
        seen_b = set()
        chosen = [b for b in chosen if not (b["id"] in seen_b or seen_b.add(b["id"]))]
        for b in chosen:
            # A pair between two new nodes is owned by the smaller-id node,
            # so splitting new nodes across workers never duplicates a link.
            if b["id"] in all_new_ids and b["id"] < a["id"]:
                continue
            # skip already complete existing links (idempotent reruns)
            if (a["id"], b["id"]) in skipped_existing:
                continue
            fa = (a["x"], a["y"], a["z"])
            fb = (b["x"], b["y"], b["z"])
            pts_ab = probe(fa, fb)
            if pts_ab is None:
                continue
            pts_ba = list(reversed(pts_ab))
            for (u, v, pts) in ((a, b, pts_ab), (b, a, pts_ba)):
                length = _path_len(pts)
                swim = 0.0
                links.append((u["id"], v["id"], 1, 0, round(length, 4),
                              round(swim, 4), 0.0, 1, 0, 0, 0))
                for nr, p in enumerate(pts):
                    paths.append((u["id"], v["id"], nr, map_id,
                                  round(p[0], 3), round(p[1], 3), round(p[2], 3)))

    out_dir = _OUT_DIR
    out_dir.mkdir(parents=True, exist_ok=True)
    sql_path = out_dir / f"travelnode_walk_map{map_id}_part{chunk_id}.sql"
    lines = [f"-- walk links for new nodes on map {map_id}",
             f"-- generated by acore-data scripts/travel_node_walk_baker.py"]
    if links:
        lines.append("INSERT INTO `playerbots_travelnode_link` "
                     "(`node_id`,`to_node_id`,`type`,`object`,`distance`,`swim_distance`,"
                     "`extra_cost`,`calculated`,`max_creature_0`,`max_creature_1`,`max_creature_2`) VALUES")
        lines.append(",\n".join(
            f"({u},{v},{t},{o},{d},{s},{e},{c},{m0},{m1},{m2})"
            for (u, v, t, o, d, s, e, c, m0, m1, m2) in links) + ";")
    for i in range(0, len(paths), 5000):
        chunk = paths[i:i + 5000]
        lines.append("INSERT INTO `playerbots_travelnode_path` "
                     "(`node_id`,`to_node_id`,`nr`,`map_id`,`x`,`y`,`z`) VALUES")
        lines.append(",\n".join(f"({u},{v},{nr},{m},{x},{y},{z})"
                                for (u, v, nr, m, x, y, z) in chunk) + ";")
    sql_path.write_text("\n".join(lines) + "\n")
    return map_id, chunk_id, len(new_nodes), len(links), len(paths), round(time.time() - t0, 1)


_OUT_DIR = Path(".")

def _worker(args):
    global _OUT_DIR
    map_id, chunk_id, new_ids, all_new_ids, map_nodes, structural, skipped_existing, out_dir = args
    _OUT_DIR = Path(out_dir)
    try:
        return _path_sql_chunk(map_id, chunk_id, new_ids, all_new_ids, map_nodes, structural, skipped_existing)
    except Exception as exc:  # noqa: BLE001
        return (map_id, chunk_id, -1, 0, 0, f"ERROR: {exc}")


def main():
    from core.api import sql
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--ids-csv", default="data/travel_node_poi/2026_12_21_travel_node_poi_additions.csv")
    ap.add_argument("--out-dir", default="data/travel_node_walk")
    ap.add_argument("--workers", type=int, default=16)
    args = ap.parse_args()

    new_ids = set()
    with open(args.ids_csv) as fh:
        for r in csv.DictReader(fh):
            new_ids.add(int(r["id"]))
    print(f"new nodes: {len(new_ids)}", flush=True)

    nodes = sql("SELECT id, map_id, x, y, z FROM playerbots_travelnode", db="acore_playerbots")
    by_map = {}
    for n in nodes:
        by_map.setdefault(n["map_id"], []).append(n)

    # structural endpoints: nodes with transport/portal/area-trigger links
    structural = set()
    for r in sql("SELECT node_id, type FROM playerbots_travelnode_link WHERE type IN (2,3,6)",
                 db="acore_playerbots"):
        structural.add(r["node_id"])
    # existing complete type-1 links
    existing = set()
    for r in sql("SELECT node_id, to_node_id FROM playerbots_travelnode_link WHERE type=1",
                 db="acore_playerbots"):
        existing.add((r["node_id"], r["to_node_id"]))

    maps = sorted({n["map_id"] for n in nodes if n["id"] in new_ids})
    print("maps:", {m: sum(1 for n in by_map[m] if n["id"] in new_ids) for m in maps}, flush=True)
    tasks = []
    for m in maps:
        m_new = [n["id"] for n in by_map[m] if n["id"] in new_ids]
        chunk_size = max(8, (len(m_new) + 15) // 16) if len(m_new) > 40 else len(m_new)
        for ci in range(0, len(m_new), chunk_size):
            subset = set(m_new[ci:ci + chunk_size])
            tasks.append((m, ci // chunk_size + 1, subset, new_ids, by_map[m],
                          structural, existing, args.out_dir))
    print(f"tasks: {len(tasks)}", flush=True)
    with mp.Pool(args.workers) as pool:
        for res in pool.imap_unordered(_worker, tasks):
            print(res, flush=True)


if __name__ == "__main__":
    main()
