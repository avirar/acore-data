# AGENTS.md — working notes for agents editing acore-data

## What this repo is

An MCP server (JSON-RPC over stdio) that wraps an AzerothCore (WotLK 3.3.5)
data universe for LLM agents: DBC binary files, the C++ struct definitions
(`DBCfmt.h` / `DBCStructure.h`), and live SQL tables (`acore_world`,
`acore_characters`, `acore_auth`, `acore_playerbots`). The registry
(`datastore_registry.json`) is the cross-reference: every datastore carries
`c_struct`, `dbc_file`, `sql_table`, `store_variable` and per-field
`sql_column` mappings, so an agent can enter from any angle (C field name,
DBC file, SQL table, store variable) and traverse to the others.

## Hard rules

- Run everything with `.venv/bin/python3` (has `pymysql`). The system
  `python3` has no `pymysql` — the server falls back to a `mysql` CLI
  subprocess (it now interpolates params and honors `MYSQL_PWD`, so it
  works, but it is slower and the test harness uses the venv).
- **Windows**: the venv lives at `.venv\Scripts\python.exe` (create with
  `python -m venv .venv`; `setup.sh` is the POSIX twin). Dot-source the
  machine-local `env.local.ps1` (gitignored; contains DB creds + all the
  `ACORE_*`/`DB_*`/`PLAYERBOTS_ROOT`/`ACORE_SRC_ROOT` overrides for the
  `C:\GIT\azerothcore-wotlk` checkout). The Windows checkout has no
  worldserver.conf, so explicit `DB_*` vars are required (auto-detection
  cannot work). Client data (dbc/maps/vmaps/mmaps) lands in
  `C:\GIT\azerothcore-wotlk\env\dist\bin` via `./acore.sh client-data`
  (Git Bash) — same layout as Linux. `test_helpers` skips the chmod-000
  inaccessible-parent test on Windows (mode bits are no-ops there).
  Deleting a stray file literally named `nul` needs the `\\?\` long-path
  prefix (e.g. PowerShell `Remove-Item -LiteralPath '\\?\C:\...\nul'`).
- `DB_*` env vars auto-detect from
  `/root/azerothcore-wotlk/env/dist/etc/worldserver.conf` when unset
  (`ACORE_WORLDSERVER_CONF` overrides the conf location, checked first).
  Auto-detection parses all three `*DatabaseInfo` lines (Login/World/
  Character): World is the base connection, differing Login/Character lines
   become per-DB credential overrides (shared-DB topologies, e.g. a realm
   machine whose `acore_auth` lives on another host in the LAN reaches
   its shared auth DB this way). `acore_playerbots` is not
  in worldserver.conf and rides the base (world) connection. Explicit
  `DB_*` env vars still disable auto-detection entirely (single connection
  for all DBs) — but per-DB env overrides `DB_AUTH_*` / `DB_CHAR_*`
  (`_HOST/_PORT/_USER/_PASSWORD/_NAME`) work on top of ANY base config and
  have the highest precedence (env > conf auto-detect > base, merged
  per-key), so explicit-config topologies can still route acore_auth /
  acore_characters to a different host.
- DBC path: `/root/azerothcore-wotlk/env/dist/bin/dbc`; format file
  (single source of format strings):
  `/root/azerothcore-wotlk/src/server/shared/DataStores/DBCfmt.h`.
- Never rewrite `datastore_registry.json` wholesale with re-sorted keys —
  editors must preserve structure; make surgical edits (see
  `scripts/update_*.py` conventions).
- `.pi/extensions/acore-data.ts` is the pi bridge (pi loads it
  automatically; it spawns `server.py` over stdio JSON-RPC). It must NOT
  hardcode paths or credentials — it inherits the environment and the server
  self-configures (DBC defaults + DB creds from `worldserver.conf`). The
  project root is auto-located: `ACORE_DATA_ROOT` env → pi's cwd → the
  extension's own symlink-resolved location (the global
  `~/.pi/agent/extensions/acore-data.ts` symlink) → `~/acore-data`, each
  validated by the presence of `server.py`. Override with `ACORE_DATA_ROOT`.

## Scripting / bulk work

- For bulk local work (census, coverage, joins over thousands of rows) use
  `core/api.py` (`open_store`, `sql`) - NOT ad-hoc DBC loaders. See
  `docs/scripting.md`. Always run scripts with `.venv/bin/python3`.
- `refs` reverse-scans annotated SQL **and DBC** sources, so prefer it over
  guessing cross-links. If a reverse lookup comes up empty or wrong, check the
  field annotation first (`Store.entry["fields"][...]["references"]`).
- Known-wrong annotations get fixed in `generators/patch_known_refs.py`
  (currently TalentEntry.RankID[] -> SpellEntry, ItemSetEntry.spells[] ->
  SpellEntry, items_to_triggerspell[] = counts). Re-run it whenever a
  regeneration reintroduces the old name-similarity heuristics, then
  `generators/generate_referenced_by.py`.

## Tool semantics (post rework, branch fix/mcp-ergonomics)

- `query` returns **flat `{name: value}` rows** by default. `id`/`row_index`
  lookups → one object (or a specific error if missing/filtered out);
  `filter`/unconstrained → list capped by `limit` (100). Locale arrays
  (`name[0..15]`) collapse to a scalar or, if multiple non-empty slots, a
  list of values.
- `annotate=true` restores the legacy per-field arrays (index/type/sql_column/
  source). `hints=true` adds `field_references`/`referenced_by`. `links=true`
  adds `metadata.links` (one-hop relation map, capped 25 rows × ~15 entries,
  built on `core.type_resolver.resolve_type_fields`).
- Unknown argument names and unknown `fields` are **hard errors with
  difflib suggestions** — do not reintroduce silent argument/field ignoring.
- Every response is one line of JSON-RPC; MCP-level `isError` is set on tool
  failures; `notifications/*` get no response; the client `protocolVersion`
  is echoed.
- DBC + SQL overlay merge (`_merge_dbc_sql`): overlay wins when present and
  applies the same field projection (`_project_overlay_fields` maps registry
  C names onto live slot-suffixed columns, e.g. `EffectTriggerSpell` →
  `EffectTriggerSpell_1`), compaction and single-record shaping. Errors
  report per source (`DBC Spell.dbc: ... | SQL overlay spell_dbc: ...`).

## Composed tools (8 of the 13) — opt-in inputs, clean degradation

Beyond `query`/`lookup`/`list`/`sql`/`terrain`, eight read-only composed
tools answer recurring multi-step questions in one call (each has an
integration test class; the exact tool set is asserted by `test_list_tools`):

- `spawns(entry, map_id, area_id, limit)` — creature_spawn + location info;
  multi-map entries return all maps (names resolved DBC-first, SQL `map`
  table fallback).
- `dbversion()` — no-arg server state: core version (fork marker), ACDB
  version, per-DB `updates` state, pending `updates_include` rows, playerbots
  flag. The "what server am I talking to?" gate.
- `travel(map_id, mode, node, from, to)` — playerbots travel-graph tool:
  `stats` (nodes/edges/points), `node` (details + neighbours), `path`
  (decoded from `playerbots_travelnode_path`, verification against the
  vmap-aware server floor via `MapResolver` — degrades gracefully when
  terrain data is absent).
- `encounter(entry|instance|map_id)` — instance/map rollup: top creatures
  (level, rank, loot), gameobjects, instance metadata. Real AzerothCore loot
  table is `creature_loot_template`; backtick `rank` (MySQL 8 reserved word);
  `gameobject` FK is `id` (not `entry`); `instance_template` PK is `map`.
- `explain(name, id)` — agent-friendly digest of one record: summary,
  key_fields (capped 20), relations, overlay-overridden fields, source
  provenance. Reuses the query pipeline (`server.args` swap + `query_tools`).
- `config(key|search)` — mod-playerbots conf index: `playerbots.conf.dist`
  (888 settings → default + line) + the C++ `GetOption` call sites that read
  each key (384 refs), one cached pass. `PLAYERBOTS_ROOT` override.
- `enums(enum, value, member, search)` — C++ enum decoder: `core/enum_index.py`
  scans the source tree once (~1,044 enums / 17.7k members) and resolves
  magic numbers (`Mechanics 17 → MECHANIC_POLYMORPH`). `ACORE_SRC_ROOT`
  override.
- `refs(name, id, source, limit)` — data-level reverse lookup: which rows in
  other SQL tables reference a record, using the registry's `referenced_by`
  metadata (e.g. `refs(name='Spell', id=40230)` lists the items/enchants/
  procs that use that spell). For item targets, loot sources (creature/GO/
  skinning/etc. loot tables) are resolved both directly (`Item=id` with
  `Reference=0`) and indirectly through shared `reference_loot_template`
  entries (`Reference=…`). Reports matches, scanned-empty tables, and
  skipped (DBC-backed) sources.

The mod-playerbots and C++ source trees are OPTIONAL: absence of either is a
clean per-tool error (naming the env var to set), never a server failure —
the registry/DB/DBC path is independent.

**Module naming gotcha**: `core/enums.py` is the pre-existing lookup
dictionary module (GO_TYPE_NAMES etc., imported by `core.type_resolver`);
the source-scanning index is `core/enum_index.py`. Do not merge/rename.

## Terrain / pathfinding semantics (server parity)

`tools/terrain.py` is a port of the worldserver's own terrain stack — keep it
aligned with the AzerothCore sources rather than with convenience shortcuts.

- `position` mirrors `.gps`: `terrain_z` = ADT grid height, `floor_z` =
  `WorldObject::GetMapHeight` (vmap raycast with 50y search, ADT fallback),
  area/zone via `Map::GetAreaId` + `WMOAreaTable`, liquid via
  `Map::GetLiquidData` (WMO liquid first, ADT liquid fallback), outdoors via
  `GetFullTerrainStatusForPosition`. Dynamic game-object/transport collision
  is NOT statically reproducible and is called out in the response metadata.
- `pathfind` is a `PathGenerator` port: `smooth` (default = `.mmap path`),
  `straight` (`.mmap path true`), `raycast` (`.mmap path ray`); `normalize`
  applies `UpdateAllowedPositionZ` with a player-like collision profile.
  Default caps are unlimited — the server caps at 1024 A* nodes and
  74 polys (148 with `MOD_PLAYERBOTS`); pass `max_nodes`/`max_polys`/
  `max_points` to reproduce partial server paths. Unreachable endpoints make
  an uncapped A* exhaust the reachable component (can take minutes).
- `area_map` renders an obstacle-aware SVG of a region from the navmesh
  (`core/terrain/area_map.py`, DB-free renderer): height-bucketed poly fills,
  off-mesh connections as dotted lines, creature/GO/trigger points resolved
  via the `encounter`-style template joins (rank/level/GO type + xyz on a
  second label line), plus `pathfind` polylines and `los` rays. Frame is
  north-up (+X = north, +Y = west); pass `z` in multi-floor instances (poly
  avg-z ± `z_band` filter). Writes only to the explicit `out` path (default
  under `<tempdir>/acore-area-maps/`) — the only acore-data tool that writes
  a file.
- Two mmap tile frames exist: **file names** use world grid coords
  `{map}{gx:02}{gy:02}.mmtile`, while the Detour mesh header `x/y` are derived
  from `dtNavMeshParams.orig` (`dtNavMesh::calcTileLoc`). `detour/navmesh.py`
  indexes one to the other by reading tile headers (never assume they match).
  VMap tile files are `{map}_{gy}_{gx}.vmtile` (Y first).
- VMap collision data uses the mirrored internal representation
  (`x' = mid - x`, `y' = mid - y`, mid ≈ 17066.67) and model files are
  `<spawn.name>.vmo`; spawn names may carry trailing NULs (truncate like
  `fopen` does). `StaticMapTree::getHeight` raycasts only loaded tiles, so
  `vmap/tree.py` loads the containing tile + neighbours on demand.
- `map_reader.py` mirrors `GridTerrainData` exactly: v9 (129²) + v8 (128²)
  height grids with triangle interpolation, the holes bitmask, the flat 16×16
  area map indexed `x*16+y`, and liquid entry/flag grids with
  `LiquidType`/`AreaTable` overrides.
- The main `{map}.mmap` file is a raw 28-byte `dtNavMeshParams` (orig,
  tileWidth/Height, maxTiles, maxPolys) — no magic/version header.
- Detour on-disk polygon `neis` are 1-based internal indices or
  `DT_EXT_LINK | side` (sides 0/2/4/6 = +x/+z/-x/-z); off-mesh records are
  36-byte `dtOffMeshConnection` structs.
- Manual parity checks (a GM client on the same install): run `.gps` next to
  `terrain position` and `.mmap path` (plus `.mmap path true` / `.mmap path
  ray`) next to `terrain pathfind` with the same coordinates; the smooth path
  points, floor Z and area/zone ids should agree (dynamic objects/transports
  excepted). Golden fixtures recorded in TestTerrainTool cover the
  Stormwind/Searing Gorge cases automatically.

- `core/terrain/navmesh_overlay.py` + `scripts/wg_navmesh_overlay_baker.py`: query-time
  overlay splice for per-state crossings over breached Wintergrasp structures. Bridging
  criterion is endpoint SIDES of the wall line, not the straight-line crossing point: a
  legal breach route curves (enter at the gap, walk inside, exit at the next gap), so the
  straight line usually misses the breached span. The baker emits the deterministic patch
  table (json for the viewer, SQL body for the core `navmesh_overlay_patch` table).
  Caveat from 2026-12-08 validation: overlay results are only as good as the deployed
  navmesh bake — check bake provenance and sample walkable polys along structure
  centerlines before blaming the splice. Root cause found: the AC `mmaps_generator`
  never parsed the bake yaml's `objectInjections`, so every bake lacked the runtime-spawned
  fortress walls entirely (base legs wandered through "holes" that were the missing walls).
  Conventions for injecting/rebaking: see `.agents/plans/wg-navmesh-overlay/PLAN.md`
  (round 2) in the core repo.
- Dynamic-object navmesh prior art (survey 2026-12-26, clones + `FINDINGS.md` in
  `~/nas/aviroth-testrealm-data/navmesh-dynamic-objects-research/`): only TrinityCore
  `master`/`cata_classic` rebuilds mmap tiles at runtime (`DynamicMMapTileBuilder`) for
  destructible buildings/trapdoors/phaseable/siegeable MOs; cMaNGOS/vMaNGOS pre-bake
  per-displayId transport navmeshes; everything else is static mmaps. No AzerothCore port
  exists (the feature is absent from TC 3.3.5/`wotlk_classic`, AC's base, and AC lacks its
  prerequisites — see the porting checklist in `FINDINGS.md`).

## Gotchas

- Live `*_dbc` overlay tables (`spell_dbc`, `map_dbc`, `item_dbc`…) use the
  original WotLK SQL column style (`EffectTriggerSpell_1`,
  `MapName_Lang_enUS`…), not the C++ field names. `map_dbc` and `item_dbc`
  are empty in the live DB; `spell_dbc` has a few thousand rows.
- The DBC set is a reduced WotLK extraction: Map id 571 = "Northrend",
  id 0 = "Eastern Kingdoms"; not every high spell/item id exists in DBC
  (ids may only live in the SQL overlay — e.g. spell 4051).
 - **Registry audit** — `scripts/audit_registry.py` is the health gate. Run
   `.venv/bin/python3 scripts/audit_registry.py --db` (add `--json out.json`
   for machine output). **Exit code**: non-zero (1) when any structural
   signal (dangling_refs, duplicate_identifiers, missing_data_source,
   dbc_index_drift, sql_column_drift, coverage_gap) is non-zero — CI
   (`.github/workflows/ci.yml`) relies on this without `--db`. The accepted
   residuals (type_as_name, missing_cross_refs, optional_table_absent) never
    fail the run. Checks: dangling_refs, duplicate_identifiers (two
  fields with the identical full name), type_as_name, missing_data_source,
  dbc_index_drift (registry index past the DBC/format field_count),
  sql_column_drift (field's sql_column absent from the live table — full
  uncapped columns, array/family and dbc_backed sparse-overlay skipped,
  cross-DB tables resolved), missing_cross_refs (heuristic FK gap),
  coverage_gap (live tables in any DB with no registry entry — curated-out
  tables are listed in the script's `curated_out` set), and
  optional_table_absent (informational: a registered `acore_playerbots`
  table missing from this install — expected on installs without
  mod-playerbots, never a structural failure). As of this branch all
  structural signals are 0 except ~3 legit `string` column names and
  ~300 low-confidence missing_cross_refs (PKs/enum ids/guids
  intentionally left un-annotated).
- The registry's `sql_column` values are aligned to the **live AzerothCore**
  schema, not vanilla WotLK. Several tables were restructured (e.g.
  `quest_template` `Level`→`QuestLevel`, `Details`→`QuestDescription`,
  `CompletedText`→`QuestCompletionLog`; `creature_template` uses
  `difficulty_entry_1`; `spell_target_position` `TargetX`→`PositionX`).
  Fields whose column was dropped in this build carry `sql_column: None`
  (kept as C++ members, not DB-projectable).
- Registry quirks are allowed but audited by `tests/test_regression.py`
  (`TestRegistryAudit`): duplicate real field-identifier names per entry are
  **not** allowed (the old Spell idx 115/116 swap is fixed — 115 =
  `EffectMiscValueB[2]`, 116 = `EffectTriggerSpell[0]`, per DBCStructure.h;
  see `test_spell_effect_indices_match_dbc_structure`).
- `core/formats.py` parses `DBCfmt.h` with a tolerant regex (const/constexpr
  variants, line-wrapped, string-concatenated literals) — 114 formats
  expected.
- Baseline vs. post-change output sizes:
  `python3 scripts/capture_output_sizes.py <dir>` and `--compare
  <before> <after>`; pre-rework capture lives in `/tmp/opencode/baseline`
  (146,882 bytes across 9 scenarios).

## Tests

- `tests/test_helpers.py` — 51 fast unit tests (no DB), incl. enum-index
  parser coverage, per-DB credential precedence, overlay projection,
  worldserver.conf auto-detection, and terrain parser checks (navmesh
  params, tile frames, vmap spawns/BIH, WorldModel raycast — the terrain
  ones skip when the client data is absent, so CI still runs clean).
- `tests/test_smoke.py` — 3 boot smoke tests (DB-free; spawn `server.py`
  in degraded asset-less mode and assert the MCP protocol answers —
  the "stranger clones the repo" path).
- `tests/test_regression.py` — 29 tests, the rework's contract (shape,
  strictness, links, protocol, registry audit, format parser). Requires
  live DBC + MySQL (install-local).
- `tests/test_integration.py` — 123 tests (live DB + DBC; each test spawns
  the server via subprocess and needs ~10 s). One test class per tool, incl.
  TestTerrainTool (server-parity heights/position/pathfinding), TestConfigTool
  and TestEnumsTool (skip gracefully when the mod-playerbots / azerothcore
  source trees are absent) and `test_list_tools` (asserts the exact tool set —
  update it when adding a tool).
- CI (`.github/workflows/ci.yml`) runs only the DB-free gate on
  Python 3.10/3.12/3.13: `test_helpers` + `test_smoke` + the structural
  registry audit. `test_regression` / `test_integration` need a live
  install and stay install-local.
- No `npm`/build step; no lint config. Run all suites with:
  `.venv/bin/python3 -m pytest tests/ -q` (or the standalone runners).

## Change process

- Committed per logical area on feature branches with short imperative
  messages (`fix(query): …`, `feat(spawns): …`, `feat(enums): …`).
  **Branch discipline: `git checkout -b feat/x master` BEFORE editing** — a
  commit accidentally made on master once had to be reconstructed
  (`git branch feat/x <sha> && git reset --hard <pre-branch-tip>`).
- After changing tool output: re-run `tests/test_regression.py` and capture
  a new `capture_output_sizes.py` run; compare against the baseline dir.
- After changing `datastore_registry.json`: run the audit gate
  `.venv/bin/python3 scripts/audit_registry.py --db` and confirm the
  structural signals stay 0. `scripts/archive/fix_registry_phase_[a-f].py` are the
  one-off migrations that brought the registry to that state (dangling refs,
  type-as-name, missing data sources, SpellEntry 115/116 swap, curated
  cross-refs, sql_column drift, phantom DBC fields, type-as-name residue), and
  `scripts/archive/update_registry_hygiene.py` registers the live-but-unregistered
  tables found by the coverage audit (playerbots_bis_gear, updates/updates_include,
  version, rbac_*). All are idempotent no-ops once applied.
