"""Offline tests for core.terrain.nav3d against a synthetic heightfield.

Run: .venv/bin/python3 -m pytest tests/test_nav3d.py -q
No AzerothCore install needed: the resolver is a fake floor/liquid field.
"""

import math
import os
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from core.terrain.nav3d import Nav3DSearch
from core.terrain.nav3d_occupancy import (OccupancySet, OccupancyTile,
                                          save_tile, tile_filename)


class FakeLiquid:
    def __init__(self, status, level):
        self.status = status
        self.level = level


class FakeResolver:
    """Flat floor at z=0 with a ridge at x in [10, 14] rising to z=20.
    Liquid surface at z=10 everywhere (swim tests use the open basin)."""

    def get_height(self, x, y, z, check_vmap=True, max_search_dist=50.0):
        floor = 20.0 if 10.0 <= x <= 14.0 else 0.0
        return floor if floor <= z + max_search_dist else -200000.0

    def get_liquid_data(self, x, y, z, collision_height=2.03128):
        if z <= 10.0:
            return FakeLiquid(0x08, 10.0)  # UNDER_WATER
        return FakeLiquid(0x01, 10.0)      # ABOVE_WATER


def _clearance_ok(points, resolver, clearance=0.5):
    return all(p[2] - resolver.get_height(p[0], p[1], p[2]) >= clearance
               for p in points[1:-1])


class TestNav3D(unittest.TestCase):
    def setUp(self):
        self.res = FakeResolver()
        self.search = Nav3DSearch(self.res, cell_size=2.0)

    def test_air_direct_over_flat_ground(self):
        r = self.search.find_path((0.0, 0.0, 2.0), (8.0, 0.0, 2.0), "air")
        self.assertTrue(r.ok, r.error)
        self.assertTrue(r.direct)
        self.assertEqual(r.points, [(0.0, 0.0, 2.0), (8.0, 0.0, 2.0)])

    def test_air_over_ridge_requires_detour(self):
        # Straight line at z=2 clips the 20yd ridge; search must climb.
        r = self.search.find_path((0.0, 0.0, 2.0), (30.0, 0.0, 2.0), "air")
        self.assertTrue(r.ok, r.error)
        self.assertFalse(r.direct)
        self.assertGreater(max(p[2] for p in r.points), 20.5)
        self.assertTrue(_clearance_ok(r.points, self.res), r.points)
        self.assertLess(abs(r.points[-1][2] - 2.0), 1e-9)

    def test_swim_direct(self):
        r = self.search.find_path((0.0, 0.0, 8.0), (8.0, 0.0, 8.0), "swim")
        self.assertTrue(r.ok, r.error)
        self.assertTrue(r.direct)

    def test_swim_rejects_above_surface(self):
        r = self.search.find_path((0.0, 0.0, 12.0), (20.0, 0.0, 12.0), "swim")
        self.assertFalse(r.ok)

    def test_unknown_medium(self):
        self.assertFalse(self.search.find_path((0, 0, 2), (1, 1, 2), "walk").ok)

    def test_cell_size_bounds(self):
        with self.assertRaises(ValueError):
            Nav3DSearch(self.res, cell_size=9.0)

    def test_occupancy_tile_roundtrip_and_lookup(self):
        with tempfile.TemporaryDirectory() as tmp:
            origin = (0.0, 0.0, 0.0)
            size = (5, 4, 3)
            nx, ny, nz = size
            bits = bytearray(nx * ny * nz)
            # Mark one cell at lattice index (2, 1, 1).
            bits[(1 * ny + 1) * nx + 2] = 1
            header = {
                "map_id": 123, "medium": "air", "cell": 2.0,
                "clearance": 0.5, "margin": 0.25, "surface_slack": 0.5,
                "wall_clearance": 1.0, "origin": list(origin), "size": list(size),
            }
            path = Path(tmp) / tile_filename(123, "air", 2.0, origin, size)
            save_tile(path, header, bits)
            tile = OccupancyTile.load(path)
            self.assertIsNotNone(tile)
            self.assertTrue(tile.lookup(4.0, 2.0, 2.0))
            self.assertFalse(tile.lookup(0.0, 0.0, 0.0))
            # Off-lattice points must stay unknown (fall back to VMAP).
            self.assertIsNone(tile.lookup(4.5, 2.0, 2.0))
            self.assertIsNone(tile.lookup(100.0, 0.0, 0.0))
            occ = OccupancySet(123, "air", 2.0, 0.5, 0.25, 0.5, 1.0, tile_dir=Path(tmp))
            self.assertTrue(occ.lookup(4.0, 2.0, 2.0))
            self.assertIsNone(occ.lookup(4.5, 2.0, 2.0))

    def test_search_matches_with_prebaked_tile(self):
        with tempfile.TemporaryDirectory() as tmp:
            # Bake the exact validity of the synthetic open-air lattice box.
            cell = 2.0
            origin = (-2.0, -2.0, 0.0)
            size = (20, 8, 8)
            nx, ny, nz = size
            plain = Nav3DSearch(self.res, cell_size=cell, tiles_dir="")
            bits = bytearray(nx * ny * nz)
            for iz in range(nz):
                for iy in range(ny):
                    for ix in range(nx):
                        p = (origin[0] + ix * cell, origin[1] + iy * cell,
                             origin[2] + iz * cell)
                        if plain._air_valid(p):
                            bits[(iz * ny + iy) * nx + ix] = 1
            header = {
                "map_id": 123, "medium": "air", "cell": cell,
                "clearance": 0.5, "margin": 0.25, "surface_slack": 0.5,
                "wall_clearance": 1.0, "origin": list(origin), "size": list(size),
            }
            save_tile(Path(tmp) / tile_filename(123, "air", cell, origin, size),
                      header, bits)

            class MappedResolver(FakeResolver):
                map_id = 123

            res = MappedResolver()
            expect = Nav3DSearch(res, cell_size=cell, tiles_dir="").find_path(
                (0.0, 0.0, 4.0), (30.0, 0.0, 4.0), "air")
            got = Nav3DSearch(res, cell_size=cell, tiles_dir=Path(tmp)).find_path(
                (0.0, 0.0, 4.0), (30.0, 0.0, 4.0), "air")
            self.assertTrue(got.ok, got.error)
            self.assertEqual(got.points, expect.points)
            self.assertEqual(got.expanded, expect.expanded)


if __name__ == "__main__":
    unittest.main()
