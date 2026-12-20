"""Offline tests for core.terrain.nav3d against a synthetic heightfield.

Run: .venv/bin/python3 -m pytest tests/test_nav3d.py -q
No AzerothCore install needed: the resolver is a fake floor/liquid field.
"""

import math
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from core.terrain.nav3d import Nav3DSearch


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
            Nav3DSearch(self.res, cell_size=5.0)


if __name__ == "__main__":
    unittest.main()
