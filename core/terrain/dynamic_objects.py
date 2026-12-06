"""Dynamic (game object) collision overlay - port of the server's DynamicMapTree.

The server splits collision into a static part (vmap geometry + baked mmap
navmesh) and a dynamic part (``GameObjectModel`` instances built from the same
.vmo files, gated by GO state and phase). Path routing consults only the static
part - the gap ``Pathfinder.DynamicCrossing`` fills in core. This module
reproduces the dynamic half offline.

Server semantics reproduced (src/common/Collision/Models/GameObjectModel.cpp,
src/common/Collision/DynamicTree.cpp, GameObject.cpp ``GameObjectModelOwnerImpl``):

* Model lookup: ``GameObjectModels.dtree`` maps displayId ->
  (isWmo, model name, local-space bounds); the geometry is ``<vmaps>/<name>.vmo``.
* Gating: the model's effective phasemask is the GO's phaseMask only when
  ``state == GO_STATE_READY`` (1) or the GO is a transport (type 11/15);
  otherwise 0 - collision inactive, every query rejects.
* Ray transform (``GameObjectModel::intersectRay``): the world-space ray goes
  to model space as ``inv_rot * (origin - pos) * inv_scale`` with
  ``rot = Rz(orientation)``; distances scale by ``inv_scale``. A rotated,
  scaled AABB (``iBound``) precheck runs first.
"""

from __future__ import annotations

import math
import struct
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional, Tuple

from core.terrain.coords import get_data_paths
from core.terrain.vmap.math3d import (
    Vec3,
    mat3_from_euler_zyx,
    mat3_inverse,
    mat3_vec,
    ray_intersection_time_aabb,
    v_mad,
    v_sub,
    v_mul,
)
from core.terrain.vmap.world_model import (
    MOD_M2,
    MOD_WORLDSPAWN,
    VMAP_MAGIC,
    WorldModelStore,
)

# GO states (SharedDefines.h GameObjectStates); only READY enables collision.
GO_STATE_ACTIVE = 0
GO_STATE_READY = 1
GO_STATE_ACTIVE_ALTERNATIVE = 2

# GameObject::IsTransport(): type 11 (TRANSPORT) or 15 (MO_TRANSPORT).
TRANSPORT_GO_TYPES = frozenset({11, 15})

_MODEL_LIST_CACHE: Dict[str, Dict[int, Tuple[bool, str, Vec3, Vec3]]] = {}


def parse_gameobject_models(dtree_path: Optional[str] = None) -> Dict[int, Tuple[bool, str, Vec3, Vec3]]:
    """Parse ``vmaps/GameObjectModels.dtree`` (port of LoadGameObjectModelList).

    Returns ``{displayId: (is_wmo, name, bound_lo, bound_hi)}`` with bounds in
    model-local space. Layout: magic[8] then records of
    u32 displayId, u8 isWmo, u32 name_length, name bytes, 2 x Vector3.
    """
    if dtree_path is None:
        dtree_path = str(get_data_paths()["vmaps"] / "GameObjectModels.dtree")
    cached = _MODEL_LIST_CACHE.get(dtree_path)
    if cached is not None:
        return cached

    data = Path(dtree_path).read_bytes()
    if data[:8] != VMAP_MAGIC:
        raise ValueError(f"{dtree_path}: bad magic {data[:8]!r}, expected {VMAP_MAGIC!r}")

    models: Dict[int, Tuple[bool, str, Vec3, Vec3]] = {}
    off = 8
    n = len(data)
    while off + 4 + 1 + 4 + 24 <= n:
        (display_id,) = struct.unpack_from("<I", data, off)
        off += 4
        (is_wmo,) = struct.unpack_from("<B", data, off)
        off += 1
        (name_length,) = struct.unpack_from("<I", data, off)
        off += 4
        if off + name_length + 24 > n:
            break
        name = data[off:off + name_length].decode("utf-8", "replace")
        off += name_length
        lo = struct.unpack_from("<3f", data, off)
        off += 12
        hi = struct.unpack_from("<3f", data, off)
        off += 12
        models[display_id] = (bool(is_wmo), name, lo, hi)

    _MODEL_LIST_CACHE[dtree_path] = models
    return models


def load_map_gameobjects(map_id: int) -> List[Dict[str, Any]]:
    """Load gameobject rows for a map, joined with template (displayId, type, name)."""
    from core.api import sql

    rows = sql(
        "SELECT g.guid, g.id, g.position_x, g.position_y, g.position_z, "
        "g.orientation, g.state, g.phaseMask, t.displayId, t.type, t.name "
        "FROM gameobject g JOIN gameobject_template t ON t.entry = g.id "
        f"WHERE g.map = {int(map_id)}"
    )
    return rows


class DynamicGameObject:
    """One game object with its collision model, mirroring GameObjectModel state."""

    __slots__ = (
        "guid", "template_id", "display_id", "name", "go_type", "position",
        "orientation", "state", "phase_mask", "scale", "model_name", "is_wmo",
        "bound_lo", "bound_hi", "rot", "inv_rot", "inv_scale", "world_bound_lo",
        "world_bound_hi", "collision_override", "_store", "_model",
    )

    def __init__(self, row: Dict[str, Any], models: Dict[int, Tuple[bool, str, Vec3, Vec3]],
                 store: WorldModelStore):
        self.guid = int(row["guid"])
        self.template_id = int(row["id"])
        self.display_id = int(row["displayId"])
        self.go_type = int(row["type"])
        self.name = row.get("name") or ""
        self.position: Vec3 = (float(row["position_x"]), float(row["position_y"]),
                               float(row["position_z"]))
        self.orientation = float(row["orientation"])
        self.state = int(row["state"])
        self.phase_mask = int(row["phaseMask"])
        self.scale = 1.0
        self.collision_override: Optional[bool] = None
        self._store = store
        self._model: Optional[Any] = None

        entry = models.get(self.display_id)
        if entry is None:
            self.model_name = None
            self.is_wmo = False
            self.bound_lo = self.bound_hi = None
            self.rot = self.inv_rot = None
            self.inv_scale = 1.0
            self.world_bound_lo = self.world_bound_hi = None
            return

        self.is_wmo, self.model_name, bound_lo, bound_hi = entry
        self.rot = mat3_from_euler_zyx(self.orientation, 0.0, 0.0)
        self.inv_rot = mat3_inverse(self.rot)
        self.inv_scale = 1.0 / self.scale

        # Server iBound: scale local bounds, rotate 8 corners, translate by pos.
        scaled_lo = tuple(c * self.scale for c in bound_lo)
        scaled_hi = tuple(c * self.scale for c in bound_hi)
        corners = [
            mat3_vec(self.rot, (
                scaled_lo[0] if not (i & 1) else scaled_hi[0],
                scaled_lo[1] if not (i & 2) else scaled_hi[1],
                scaled_lo[2] if not (i & 4) else scaled_hi[2],
            ))
            for i in range(8)
        ]
        self.world_bound_lo = tuple(
            min(c[a] for c in corners) + self.position[a] for a in range(3))
        self.world_bound_hi = tuple(
            max(c[a] for c in corners) + self.position[a] for a in range(3))

    @property
    def model(self):
        if self._model is None and self.model_name is not None:
            self._model = self._store.acquire(
                self.model_name, MOD_WORLDSPAWN if self.is_wmo else MOD_M2)
        return self._model

    @property
    def has_collision(self) -> bool:
        """Server gating: explicit override wins; else collision active only
        for READY state or transports (destructibles additionally flip it via
        EnableCollision - simulate with set_collision_overrides)."""
        if self.collision_override is not None:
            return self.collision_override and self.model is not None
        return (self.state == GO_STATE_READY or self.go_type in TRANSPORT_GO_TYPES) \
            and self.model is not None

    def effective_phase_mask(self) -> int:
        return self.phase_mask if self.has_collision else 0


class DynamicObjectOverlay:
    """State/phase-gated set of GO collision models with DynamicMapTree-style queries."""

    def __init__(self, vmaps_path: Optional[str] = None,
                 dtree_path: Optional[str] = None,
                 gameobjects: Optional[Iterable[Dict[str, Any]]] = None):
        if vmaps_path is None:
            vmaps_path = str(get_data_paths()["vmaps"])
        self._store = WorldModelStore(vmaps_path)
        self._models = parse_gameobject_models(dtree_path)
        self._gos: Dict[int, DynamicGameObject] = {}
        self._skipped: List[Dict[str, Any]] = []
        self._state_overrides: Dict[int, int] = {}
        self._collision_overrides: Dict[int, bool] = {}
        self._active_cache: Dict[int, List[DynamicGameObject]] = {}
        if gameobjects:
            self.set_gameobjects(gameobjects)

    # ---- setup ----

    def set_gameobjects(self, rows: Iterable[Dict[str, Any]]) -> None:
        self._gos = {}
        self._skipped: List[Dict[str, Any]] = []
        for row in rows:
            go = DynamicGameObject(row, self._models, self._store)
            if go.model_name is None:
                # displayId not in GameObjectModels.dtree: server CreateModel fails too.
                self._skipped.append({"guid": go.guid, "template_id": go.template_id,
                                      "name": go.name, "display_id": go.display_id})
            else:
                self._gos[go.guid] = go
        self._active_cache.clear()

    def set_state_overrides(self, overrides: Dict[int, int]) -> None:
        """Simulate script-set states, e.g. {65631: 2, 65632: 1} for Gundrak phases."""
        self._state_overrides = {int(g): int(s) for g, s in overrides.items()}
        for guid, state in self._state_overrides.items():
            go = self._gos.get(guid)
            if go is not None:
                go.state = state
        self._active_cache.clear()

    def set_collision_overrides(self, overrides: Dict[int, bool]) -> None:
        """Force per-GO collision on/off, independent of the state rule.

        Destructible buildings (type 33) keep goState READY while damaged but
        get ``EnableCollision(false)`` when destroyed - the server's model mask
        is the truth, so simulate it explicitly.
        """
        self._collision_overrides = {int(g): bool(v) for g, v in overrides.items()}
        for go in self._gos.values():
            go.collision_override = self._collision_overrides.get(go.guid)
        self._active_cache.clear()

    def gameobject(self, guid: int) -> Optional[DynamicGameObject]:
        return self._gos.get(guid)

    def skipped_displays(self) -> List[Dict[str, Any]]:
        """Map GOs whose displayId is missing from GameObjectModels.dtree (no collision)."""
        return list(self._skipped)

    # ---- queries (world coordinates) ----

    def _active(self, phasemask: int) -> List[DynamicGameObject]:
        cached = self._active_cache.get(phasemask)
        if cached is None:
            cached = [go for go in self._gos.values()
                      if go.effective_phase_mask() & phasemask]
            self._active_cache[phasemask] = cached
        return cached

    def _intersect_go(self, go: DynamicGameObject, origin: Vec3, direction: Vec3,
                      max_dist: float, stop_at_first_hit: bool) -> Tuple[bool, float]:
        """Port of GameObjectModel::intersectRay (AABB precheck + model-space ray)."""
        model = go.model
        if model is None:
            return False, max_dist
        time = ray_intersection_time_aabb(origin, direction,
                                          go.world_bound_lo, go.world_bound_hi)
        if math.isinf(time):
            return False, max_dist
        p = v_mul(mat3_vec(go.inv_rot, v_sub(origin, go.position)), go.inv_scale)
        mod_dir = mat3_vec(go.inv_rot, direction)
        distance = max_dist * go.inv_scale
        hit, distance = model.intersect_ray(p, mod_dir, distance, stop_at_first_hit, False)
        if hit:
            distance *= go.scale
        return hit, distance

    def object_hit_pos(self, phasemask: int, p1: Vec3, p2: Vec3
                       ) -> Tuple[bool, Optional[Vec3], float, Optional[int]]:
        """Port of DynamicMapTree::GetIntersectionTime: nearest hit along the ray.

        Returns ``(hit, point, dist, guid)``; on a miss ``(False, None, inf, None)``.
        """
        dx, dy, dz = (p2[a] - p1[a] for a in range(3))
        max_dist = math.sqrt(dx * dx + dy * dy + dz * dz)
        if max_dist < 1e-10:
            return False, None, math.inf, None
        direction = (dx / max_dist, dy / max_dist, dz / max_dist)

        best_dist = math.inf
        best_guid: Optional[int] = None
        for go in self._active(phasemask):
            hit, dist = self._intersect_go(go, p1, direction, max_dist, False)
            if hit and dist < best_dist:
                best_dist = dist
                best_guid = go.guid
        if best_guid is None:
            return False, None, math.inf, None
        point = v_mad(p1, direction, best_dist)
        return True, point, best_dist, best_guid

    def is_line_of_sight_blocked(self, phasemask: int, p1: Vec3, p2: Vec3
                                 ) -> Tuple[bool, Optional[int]]:
        """Dynamic obstacle check: any active GO intersecting the ray blocks it."""
        for go in self._active(phasemask):
            hit, _ = self._intersect_go(go, p1, _unit(p1, p2), v_length_safe(p1, p2), True)
            if hit:
                return True, go.guid
        return False, None

    def ground_below(self, phasemask: int, x: float, y: float, z_above: float,
                     max_dist: float) -> Tuple[bool, float, Optional[int], Optional[str]]:
        """Convenience: first dynamic hit below (x, y, z_above) within max_dist.

        Returns ``(hit, z, guid, model_name)``.
        """
        hit, point, _, guid = self.object_hit_pos(
            phasemask, (x, y, z_above), (x, y, z_above - max_dist))
        if not hit or point is None or guid is None:
            return False, math.inf, None, None
        go = self._gos.get(guid)
        return True, point[2], guid, go.name if go else None

    def describe(self, phasemask: int = 1) -> List[Dict[str, Any]]:
        """Per-GO report: state, gating, model, active for the given phasemask."""
        out = []
        for go in sorted(self._gos.values(), key=lambda g: g.guid):
            out.append({
                "guid": go.guid,
                "template_id": go.template_id,
                "name": go.name,
                "display_id": go.display_id,
                "model": go.model_name,
                "go_type": go.go_type,
                "state": go.state,
                "state_name": _state_name(go.state),
                "phase_mask": go.phase_mask,
                "collision_active": go.has_collision,
                "active_for_phasemask": bool(go.effective_phase_mask() & phasemask),
                "position": [round(c, 3) for c in go.position],
                "orientation": round(go.orientation, 4),
            })
        return out


def _unit(p1: Vec3, p2: Vec3) -> Vec3:
    dx, dy, dz = (p2[a] - p1[a] for a in range(3))
    length = math.sqrt(dx * dx + dy * dy + dz * dz)
    if length < 1e-10:
        return (0.0, 0.0, -1.0)
    return (dx / length, dy / length, dz / length)


def v_length_safe(p1: Vec3, p2: Vec3) -> float:
    return math.sqrt(sum((p2[a] - p1[a]) ** 2 for a in range(3)))


def _state_name(state: int) -> str:
    return {
        GO_STATE_ACTIVE: "ACTIVE",
        GO_STATE_READY: "READY",
        GO_STATE_ACTIVE_ALTERNATIVE: "ACTIVE_ALTERNATIVE",
    }.get(state, f"UNKNOWN({state})")
