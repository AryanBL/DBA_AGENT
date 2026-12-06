# Test Scenario 04: Municipal underground utility asset registry

Use this scenario to exercise the DBA Agent from intake through SQL generation. Start with the opening description in Section 1. Answer the agent's dynamically worded questions using Sections 2 and 3. Section 5 is the evaluator's answer key.

## 1. Opening description

Copy this text into the `new` command:

> A city utility department needs a shared asset registry for underground water pipes, valves, inspection zones, and maintenance work orders. Engineers must find assets by geographic proximity and determine which pipes intersect planned construction areas. Multiple teams edit records concurrently. The database must preserve an audit trail and support exact spatial operations rather than approximate map display alone.

PowerShell example:

```powershell
.\.venv\Scripts\python.exe -m dba_agent.cli new "A city utility department needs a shared asset registry for underground water pipes, valves, inspection zones, and maintenance work orders. Engineers must find assets by geographic proximity and determine which pipes intersect planned construction areas. Multiple teams edit records concurrently. The database must preserve an audit trail and support exact spatial operations rather than approximate map display alone."
```

Save the session UUID printed by the command and assign it to `$sessionId` for the commands in Section 4.

## 2. Canonical answers by interview category

Use these facts as the source of truth. If a question spans categories, use the relevant facts from each category.

### Entities and attributes

IDs are BIGINT surrogate keys. Timestamps are UTC. Geometry values are stored in SRID 2154. Generated IDs are immutable. Fields are required unless marked optional or nullable. Enumerated fields accept exactly the listed values. Required names and codes must be nonempty after trimming.

- **Zone:** `zone_id` PK; `zone_code` VARCHAR(32) required and unique; `name` VARCHAR(120) required; `boundary` `POLYGON` geometry with SRID 2154, required, nonempty, and valid.
- **Asset:** `asset_id` PK; `asset_code` VARCHAR(40) required and globally unique; `asset_type` in `pipe`, `valve`; `status` in `active`, `inactive`, `under_repair`, `decommissioned`; `version_no` BIGINT required. This is the single registry for all physical assets.
- **Pipe:** `pipe_id` PK and FK to `Asset.asset_id`; `line_geometry` `LINESTRING` SRID 2154 required, nonempty, valid, and with at least two points; `material` in `PVC`, `ductile_iron`, `steel`, `concrete`, `other`; `diameter_mm` DECIMAL(8,2) required and \> 0; `installed_on` DATE nullable.
- **Valve:** `valve_id` PK and FK to `Asset.asset_id`; `point_geometry` `POINT` SRID 2154 required, nonempty, and valid.
- **PipeValve:** composite PK `(pipe_id, valve_id)`; `pipe_id` FK to Pipe and `valve_id` FK to Valve. A pipe may connect to many valves and a valve may connect to many pipes.
- **Inspection:** `inspection_id` PK; `pipe_id` FK required; `inspected_at_utc` required; `condition_score` SMALLINT required in range 0--100; `inspector_principal` VARCHAR(128) required; `notes` TEXT nullable.
- **WorkOrder:** `work_order_id` PK; `pipe_id` FK required; `assigned_team` VARCHAR(80) nullable until assignment; `priority` in `low`, `normal`, `high`, `emergency`; `status` in `open`, `assigned`, `in_progress`, `closed`, `cancelled`; `opened_at_utc` required; `closed_at_utc` nullable; `version_no` BIGINT required. Work orders in this release apply to Pipes only; Valve work orders are explicitly out of scope.
- **WorkLog:** `work_log_id` PK; `work_order_id` FK required; `logged_at_utc` required; `hours` DECIMAL(7,2) required and \> 0; `cost_eur` DECIMAL(12,2) required and nonnegative; `note` VARCHAR(1000) nullable; `actor_principal` VARCHAR(128) required.
- **AuditEvent:** `audit_event_id` PK; `actor_principal` VARCHAR(128) required; `entity_type` VARCHAR(32) required; `entity_id` VARCHAR(40) required; `action` VARCHAR(40) required; `occurred_at_utc` required; `change_summary` VARCHAR(1000) required and must not contain personal data or secrets.

### Relationships and cardinalities

- Every Asset has exactly one subtype row: a Pipe row when `asset_type='pipe'`, or a Valve row when `asset_type='valve'`. Create the Asset and subtype row in one transaction.
- A Zone is a geographic overlay. A pipe or valve may intersect multiple zones; zone membership is derived spatially and is not an exclusive ownership FK.
- Pipe and Valve have a many-to-many connectivity relationship through PipeValve, referencing their subtype keys; each subtype key is the corresponding shared Asset ID.
- A Pipe has zero or more Inspections and WorkOrders.
- A WorkOrder has zero or more WorkLogs.
- AuditEvent is append-only and references an entity by type and identifier; it intentionally does not use a polymorphic FK.
- Parent assets and historical inspections are not hard-deleted. Decommissioning changes status.

### Data volume and growth

- Initial migration: 250,000 Pipes, 100,000 Valves, 800 Zones, 2 million Inspections, and 5 million WorkLogs.
- Growth: 12% annually. Retain all assets and inspection history for 10 years.
- Several hundred GB including indexes and history. Photographs and engineering drawings are in object storage; this release stores no object references.
- Audit events retained for 10 years.

### Workload, reads, writes, and reports

- 100 engineers/dispatchers; 40 concurrent sessions; typically 10--20 concurrent writers.
- Approximately 60% spatial/map reads, 25% relational/reporting reads, and 15% writes.
- Frequent map viewport, exact intersection, and radius queries. Routine spatial queries have a two-second target at planned scale; this is a target to benchmark, not a claimed result.
- Reports summarize assets by zone, material, condition, open work orders, and maintenance cost/hours.
- No live public map or public anonymous access.
- Exact intersection includes touching a boundary. A cross-zone asset contributes once to each matching zone and once to citywide totals. Conditions use the latest inspection by timestamp then ID. Maintenance reports sum WorkLog hours and direct EUR cost by work-order, team, and local month in Europe/Paris.
- Construction areas are validated polygon query inputs and are not persisted. Radius inputs are positive meters. Only declared EPSG:4326 input with longitude/latitude coordinates is transformed, and already-projected inputs must declare EPSG:2154.

**Deployment and operations**

- PostgreSQL 16.x on Linux with PostGIS 3.4+ required and approved.
- Open-source database and spatial extension preferred; no existing paid DBMS license.
- The GIS team already uses PostGIS-compatible tools. Installing the approved extension is permitted.
- Managed backups and standby are required. RPO is 15 minutes; RTO is two hours.
- The team can administer PostgreSQL and extensions. The target environment must confirm PostGIS availability before deployment.

### Transactions, consistency, and concurrency

- Each change to an asset or work order and its corresponding AuditEvent are atomic. If one operation changes both, commit both updates and their audit events together.
- WorkOrder `closed_at_utc` is required when status is `closed`; it is null for all other statuses.
- `version_no` starts at 1 on Asset and WorkOrder and increments on every edit. Editing a pipe, valve, or its connectivity also advances the parent Asset version. Updates include the previous version in the predicate; stale updates are rejected and retried by the application.
- A report may read a committed snapshot; operational edits must not be lost.
- WorkLog hours must be positive. Historical inspections cannot be deleted.

### Security, roles, and privacy

- Application identities are mapped to `analyst_readonly`, `engineer_editor`, and `database_admin` roles.
- Engineers may edit assets and work orders; analysts are read-only; administrators manage schema and access.
- TLS for client connections; encrypted backups; no personal phone, home address, or sensitive customer data is stored.
- Audit summaries must not contain credentials or personal data.

### Business rules and constraints

- `Asset.asset_code` is globally unique across both pipes and valves because both subtypes use the same parent registry. Separate Pipe/Valve tables must not create independent asset-code namespaces.
- Pipe diameter and WorkLog hours are positive; condition score is 0--100.
- Geometry type, SRID, validity, and nonempty rules are mandatory.
- A `closed` WorkOrder requires `closed_at_utc`; all other WorkOrder statuses require it to be null. Close time must be after or equal to open time.
- Valid status, priority, and material values are exactly those listed above.
- No network analysis/routing engine, 3D geometry, raster data, utility pressure simulation, or attachment BLOB storage is required.
- A work order starts open, may become assigned and then in progress, and ends closed or cancelled. Any nonterminal order may be cancelled. Assigned, in-progress, and closed orders require a team. Work logs may be entered only for assigned or in-progress orders and are immutable after posting.
- Only the controlled asset-write path can create a subtype or modify type-specific fields. Asset type cannot change after creation. Store audit and maintenance history for ten years from the event or terminal work-order time, while retaining asset identity and decommissioning records. Keep backups for 35 days.

**Spatial requirements**

- All geometry is in EPSG:2154 (Lambert-93), appropriate for the fictional mainland-France municipality. Sample coordinates are synthetic but must be valid EPSG:2154 coordinates.
- Exact pipe/construction-area intersection is required using geometry intersection semantics, not bounding-box-only matching.
- Radius searches use meters in the projected CRS; use exact distance predicates.
- Coordinate transformation from WGS84 (EPSG:4326) input to EPSG:2154 is required at ingestion or through the approved spatial functions.
- Empty, invalid, wrong-type, or wrong-SRID geometries must be rejected.
- Spatial indexes are required on Pipe line geometry, Valve point geometry, and Zone boundary.
- Required extension: PostGIS 3.4 or later. The database must support `geometry`, SRID validation, `ST_IsValid`, `ST_Intersects`, `ST_DWithin`, `ST_Transform`, and GiST spatial indexes.

## 3. Likely follow-up questions and direct answers

| If asked about | Answer |
| --- | --- |
| Which CRS? | EPSG:2154 (Lambert-93); all stored geometries use SRID 2154. |
| What spatial operations? | Exact intersection, radius/distance in meters, and coordinate transformation. |
| Can a pipe belong to only one zone? | No. Zones are overlays; spatial membership is derived. |
| Can work orders target valves? | Not in this release; only pipes. |
| Where are photos and drawings stored? | Object storage outside the registry. This release has no attachment links. |
| Is PostGIS installed already? | The target must provide PostGIS 3.4+; installation is approved but must be verified before deployment. |
| How is maintenance cost calculated? | Sum logged direct EUR costs. Cost is entered per WorkLog, with zero allowed and no tax or labor-rate derivation. |
| Other requirements | Answer `Not required for this test scenario` and give the applicable scope boundary. |

## 4. Running each interview round

Assign the saved UUID and run the interactive answer command. Repeat `answer` for each follow-up round and check the status until it becomes `DESIGN_READY`:

```powershell
$sessionId = "SESSION_UUID"
.\.venv\Scripts\python.exe -m dba_agent.cli answer $sessionId
.\.venv\Scripts\python.exe -m dba_agent.cli status $sessionId
```

Review the current design under `output/<SESSION_UUID>/v1/` or the latest version directory if you revised it. Approve the reviewed version and generate SQL:

```powershell
.\.venv\Scripts\python.exe -m dba_agent.cli approve $sessionId
.\.venv\Scripts\python.exe -m dba_agent.cli sql $sessionId
```

Load the scripts into a disposable database on the specified engine and version. For an already-running compatible test container, replace the example container, database, and login values:

```powershell
.\.venv\Scripts\python.exe -m dba_agent.cli execute-sql $sessionId --container TEST_CONTAINER --database TEST_DATABASE --user TEST_USER
```

## 5. Acceptance checklist

**Evaluator only.** Keep this section out of the interview.

**Expected DBMS:** `PostgreSQL`. **Expectation strength:** Strong.

PostgreSQL with PostGIS 3.4+ directly meets the mandatory exact spatial operations, CRS transformations, geometry validation, and spatial indexing requirements. Open-source licensing and Linux operations also fit. Other supported DBMSs have spatial capabilities, but the stated GIS workflow specifically requires the approved PostGIS extension.

The scenario run is successful when:

- At least two interview rounds are recorded and all seven requirement categories are covered.
- The DBMS report compares PostgreSQL, MySQL/MariaDB, SQLite, and SQL Server and explains why it rejected each of the other three candidates.
- The approved design contains requirements, DBMS choice, conceptual model, logical schema, normalization, and assumptions documents. The design represents the scenario's cardinalities and constraints, and its assumptions agree with the canonical answers.
- SQL generation requires approval of the current design. The resulting `schema.sql` implements the design and `seed.sql` contains valid synthetic data for every designed table. Engine-managed history is populated through valid changes.
- Schema and seed execute on a disposable instance of the selected target. Run negative cases separately from `seed.sql`, with rollbacks or isolated fixtures. Test rules assigned to application operations through those operations. Use separate connections for concurrent writes and separate principals for access-control checks where specified.

### Scenario-specific checks

- Exact geometry types and SRID 2154 for all spatial columns.
- Geometry validity/nonempty checks and GiST spatial indexes.
- Shared global asset-code uniqueness across Pipe and Valve.
- Correct PipeValve composite key, positive diameter/hours, condition range, and work-order lifecycle.
- Negative cases: wrong SRID, invalid/empty geometry, wrong geometry type, duplicate cross-type asset code, orphan inspection, score 101, and zero work-log hours.
- SQL must use PostgreSQL/PostGIS syntax; extension installation is a deployment prerequisite, not something to assume silently.
- Test a geometry with overlapping bounding boxes but no exact intersection, a geometry touching a polygon boundary, and a known WGS84 test point transformed to Lambert-93. Reject stale subtype edits, or roll back the parent, subtype, and audit changes together.
