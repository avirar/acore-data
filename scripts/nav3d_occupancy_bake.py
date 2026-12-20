#!/usr/bin/env python3
"""Bake exact Python Nav3D occupancy tiles for a map box.

Runs Nav3DSearch validity (air or swim) on every lattice point in the box
using a multiprocessing pool and writes one compressed ``.n3o`` tile.  The
offline search then uses array lookups instead of MapResolver/VMAP probes
for those cells.

Run:
  ACORE_DATA_PATH=~/azerothcore-wotlk/env/dist/bin \
    .venv/bin/python3 scripts/nav3d_occupancy_bake.py \
    --map 571 --box 7176 -736 780 7316 -456 1000 --cell 4 --medium air
"""
from __future__ import annotations

import argparse
import math
import multiprocessing as mp
import sys
import time
from functools import partial
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from core.terrain.nav3d_occupancy import (  # noqa: E402
    DEFAULT_TILE_DIR, save_tile, tile_filename,
)

_WORKER = None


def _init_worker(args: dict) -> None:
    global _WORKER
    from core.terrain.map_resolver import MapResolver
    from core.terrain.nav3d import Nav3DSearch
    resolver = MapResolver(args["map"])
    search = Nav3DSearch(
        resolver,
        cell_size=args["cell"],
        clearance=args["clearance"],
        margin=args["margin"],
        surface_slack=args["surface_slack"],
        wall_clearance=args["wall_clearance"],
        tiles_dir="",
    )
    _WORKER = (search, args["medium"])


def _bake_row(task):
    iz, iy, ix0, nx, cell, ox, oy, oz = task
    search, medium = _WORKER
    z = oz + iz * cell
    y = oy + iy * cell
    valid = search._air_valid if medium == "air" else search._swim_valid
    out = bytearray(nx)
    for ix in range(nx):
        out[ix] = 1 if valid((ox + ix * cell, y, z)) else 0
    return ((iz, iy, ix0), bytes(out))


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--map", type=int, required=True)
    ap.add_argument("--box", nargs=6, type=float, required=True,
                    metavar=("MINX", "MINY", "MINZ", "MAXX", "MAXY", "MAXZ"))
    ap.add_argument("--cell", type=float, default=4.0)
    ap.add_argument("--medium", choices=["air", "swim"], default="air")
    ap.add_argument("--clearance", type=float, default=0.5)
    ap.add_argument("--margin", type=float, default=0.25)
    ap.add_argument("--surface-slack", type=float, default=0.5)
    ap.add_argument("--wall-clearance", type=float, default=1.0)
    ap.add_argument("--out-dir", default=str(DEFAULT_TILE_DIR))
    ap.add_argument("--workers", type=int, default=max(1, (mp.cpu_count() or 2) - 1))
    args = ap.parse_args()

    minx, miny, minz, maxx, maxy, maxz = args.box
    cell = args.cell
    ix0, iy0, iz0 = (math.floor(v / cell) for v in (minx, miny, minz))
    ix1, iy1, iz1 = (math.floor(v / cell) for v in (maxx, maxy, maxz))
    if ix1 < ix0:
        ix0, ix1 = ix1, ix0
    if iy1 < iy0:
        iy0, iy1 = iy1, iy0
    if iz1 < iz0:
        iz0, iz1 = iz1, iz0
    nx, ny, nz = ix1 - ix0 + 1, iy1 - iy0 + 1, iz1 - iz0 + 1
    ox, oy, oz = ix0 * cell, iy0 * cell, iz0 * cell
    total = nx * ny * nz
    print(f"map {args.map} {args.medium}: {nx}x{ny}x{nz} = {total} cells "
          f"cell={cell} origin=({ox},{oy},{oz}) workers={args.workers}")

    init = {
        "map": args.map, "medium": args.medium, "cell": cell,
        "clearance": args.clearance, "margin": args.margin,
        "surface_slack": args.surface_slack,
        "wall_clearance": args.wall_clearance,
    }
    tasks = [(iz, iy, ix0, nx, cell, ox, oy, oz)
             for iz in range(nz) for iy in range(ny)]
    bits = bytearray(total)
    started = time.monotonic()
    done = 0
    with mp.Pool(args.workers, initializer=_init_worker, initargs=(init,)) as pool:
        for (iz, iy, ix0), row in pool.imap_unordered(_bake_row, tasks, chunksize=1):
            base = (iz * ny + iy) * nx
            bits[base:base + nx] = row
            done += 1
            if done % max(1, len(tasks) // 10) == 0:
                elapsed = time.monotonic() - started
                print(f"  {done}/{len(tasks)} rows ({elapsed:.1f}s)", flush=True)
    valid_count = sum(bits)
    header = {
        "map_id": args.map, "medium": args.medium, "cell": cell,
        "clearance": args.clearance, "margin": args.margin,
        "surface_slack": args.surface_slack,
        "wall_clearance": args.wall_clearance,
        "origin": [ox, oy, oz], "size": [nx, ny, nz],
    }
    out_dir = Path(args.out_dir)
    path = out_dir / tile_filename(args.map, args.medium, cell, (ox, oy, oz), (nx, ny, nz))
    save_tile(path, header, bits)
    print(f"wrote {path} ({valid_count}/{total} valid, "
          f"{time.monotonic() - started:.1f}s, {path.stat().st_size} bytes)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
