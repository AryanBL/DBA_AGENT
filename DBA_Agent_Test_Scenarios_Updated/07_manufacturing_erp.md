# Test Scenario 07: Manufacturing ERP integration

Use this scenario to exercise the DBA Agent from intake through SQL generation. Start with the opening description in Section 1. Answer the agent's dynamically worded questions using Sections 2 and 3. Section 5 is the evaluator's answer key.

## 1. Opening description

Copy this text into the `new` command:

> A manufacturer is adding a quality-control and production-traceability subsystem to its existing enterprise ERP. Production batches, component lots, inspection results, nonconformance records, and corrective actions must integrate with purchasing and manufacturing records. The company requires reliable transactions, centralized identity, and compatibility with its existing reporting and database operations.

PowerShell example:

```powershell
.\.venv\Scripts\python.exe -m dba_agent.cli new "A manufacturer is adding a quality-control and production-traceability subsystem to its existing enterprise ERP. Production batches, component lots, inspection results, nonconformance records, and corrective actions must integrate with purchasing and manufacturing records. The company requires reliable transactions, centralized identity, and compatibility with its existing reporting and database operations."
```

Save the session UUID printed by the command and assign it to `$sessionId` for the commands in Section 4.

## 2. Canonical answers by interview category

Use these facts as the source of truth. If a question spans categories, use the relevant facts from each category.

### Entities and attributes

IDs are BIGINT IDENTITY keys unless a composite key is stated. Timestamps use `datetime2(3)` in UTC. Quantities use DECIMAL(18,3); measured values use DECIMAL(18,6). Generated IDs are immutable. Fields are required unless marked optional or nullable. Enumerated fields accept exactly the listed values. Required names and codes must be nonempty after trimming.

- **Plant:** `plant_id` PK; `plant_code` VARCHAR(12) required and unique; `name` VARCHAR(120) required; `active` BIT required.
- **ProductMirror:** `product_id` PK; `erp_product_id` BIGINT required and unique; `item_code` VARCHAR(40) required and unique; `description` VARCHAR(200) required; `active` BIT required. This is a locally synchronized reference snapshot from ERP.
- **Component:** `component_id` PK; `erp_component_id` BIGINT required and unique; `component_code` VARCHAR(40) required and unique; `description` VARCHAR(200) required; `unit_of_measure` VARCHAR(12) required; `active` BIT required.
- **Supplier:** `supplier_id` PK; `erp_supplier_id` BIGINT required and unique; `supplier_code` VARCHAR(32) required and unique; `name` VARCHAR(160) required.
- **ComponentLot:** `component_lot_id` PK; `component_id` FK required; `supplier_id` FK required; `supplier_lot_code` VARCHAR(64) required; `received_at_utc` required; `quantity_received` DECIMAL(18,3) required and \> 0; `quantity_remaining` DECIMAL(18,3) required and \>= 0 and \<= quantity_received; unique `(supplier_id, component_id, supplier_lot_code)`.
- **ProductTestRequirement:** composite PK `(product_id, test_code)`; `product_id` FK required; `test_code` VARCHAR(40) required; `lower_limit` and `upper_limit` DECIMAL(18,6) required with lower \<= upper; `is_mandatory` BIT required. Every Product has at least one mandatory test requirement.
- **ProductionBatch:** `batch_id` PK; `batch_code` VARCHAR(48) required and unique; `product_id` FK required; `plant_id` FK required; `planned_quantity` DECIMAL(18,3) required and \> 0; `actual_quantity` DECIMAL(18,3) required and positive on release, optional and nonnegative on rejection, null in all earlier states; `started_at_utc` nullable while `planned`, required for `running`, `held`, `released`, or `rejected`; `completed_at_utc` required for `released` or `rejected` and null otherwise; `status` in `planned`, `running`, `held`, `released`, `rejected`; `row_version` ROWVERSION; unique `(batch_id, product_id)` for composite references.
- **BatchConsumption:** composite PK `(batch_id, component_lot_id)`; both FKs required; `quantity_consumed` DECIMAL(18,3) required and \> 0.
- **QualityTest:** `quality_test_id` PK; `batch_id` and `product_id` required; composite FK `(batch_id, product_id)` to ProductionBatch; composite FK `(product_id, test_code)` to ProductTestRequirement, and composite FK `(batch_id, test_code)` to BatchTestRequirement; `test_code` VARCHAR(40) required; `measured_value` DECIMAL(18,6) required for `pass`/`fail` and nullable only for `invalid`; `lower_limit` and `upper_limit` are snapshots copied from BatchTestRequirement; `result` in `pass`, `fail`, `invalid`; `tested_at_utc` required; unique `(batch_id, test_code)` and unique `(quality_test_id, batch_id)` for the Nonconformance composite FK. `pass` means measured value is within inclusive limits; `fail` means outside; `invalid` means the instrument/test was rejected and cannot count as passed.
- **EmployeeRef:** `employee_ref_id` PK; `ad_object_sid` VARCHAR(184) required and unique; `display_name` VARCHAR(120) required; `role` in `operator`, `quality_engineer`, `auditor`; `active` BIT required. Authentication remains in Active Directory.
- **Nonconformance:** `nonconformance_id` PK; `batch_id` FK required; `quality_test_id` nullable; when present, composite FK `(quality_test_id, batch_id)` references a QualityTest from the same batch; `severity` in `minor`, `major`, `critical`; `status` in `open`, `contained`, `closed`; `description` VARCHAR(2000) required; `created_at_utc` required.
- **CorrectiveAction:** `action_id` PK; `nonconformance_id` FK required; `assigned_employee_ref_id` FK required; `due_at_utc` required; `completed_at_utc` nullable; `status` in `open`, `in_progress`, `completed`, `cancelled`. `completed` requires completion timestamp.
- **AuditEvent:** `audit_event_id` PK; `employee_ref_id` FK required; `occurred_at_utc` required; `action` VARCHAR(40) required; `entity_type` VARCHAR(40) required; `entity_id` VARCHAR(64) required; `summary` VARCHAR(1000) required and non-sensitive.
- **BatchTestRequirement.** Composite key `(batch_id, test_code)`, required product and composite references to the batch/product and product/test, exact lower and upper limit snapshots, and mandatory flag snapshot. Requirement codes referenced by a snapshot remain available for history.
- **BatchDocument.** Generated ID, required batch FK, object key up to 1024 characters, required UTC created timestamp, and unique batch/object key pair. Use nonsecret object keys. The ProductionBatch row has a finishing EmployeeRef FK, required in terminal states and null otherwise.

### Relationships and cardinalities

- One Plant has many ProductionBatches.
- One ProductMirror has many ProductionBatches.
- One Component has many ComponentLots; one Supplier supplies many ComponentLots.
- ProductionBatches and ComponentLots have a many-to-many relationship through BatchConsumption.
- One Product has many ProductTestRequirements. Each ProductionBatch snapshots the test requirements in effect for its Product at start. Each snapshotted requirement can have at most one current QualityTest result per batch. One ProductionBatch has many QualityTests and Nonconformances.
- A Nonconformance may reference zero or one QualityTest from the same batch and has many CorrectiveActions.
- One EmployeeRef may be assigned many CorrectiveActions and create many AuditEvents.
- ERP product/component/supplier IDs are mirrored locally and synchronized from ERP. They are not live cross-database foreign keys.
- Employee identity is mapped from Active Directory SID; passwords are never stored.

### Data volume and growth

- Three plants, 1,500 users, 400,000 historical batches, and 12 million historical QualityTests.
- New activity: 2,000 batches/day and 30,000 tests/day; 15% annual growth.
- Retain batches, tests, nonconformances, actions, and audit history for 12 years.
- Database is several hundred GB. Large attachments and instrument files remain in document/object storage. The database stores object keys only.

### Workload, reads, writes, and reports

- 200 concurrent application sessions; up to 40 simultaneous writers during shift changes.
- Frequent traceability queries from component lot to all batches and products that consumed it.
- 60% operational reads, 25% writes, 15% BI/reporting reads.
- Existing SSRS/Power BI reports use the same SQL Server primary instance. No separate reporting replica is required or included in this test.
- Traceability queries target under two seconds for common indexed paths; validate by benchmark after deployment.
- BI reports show first-pass test yield, open nonconformances, throughput by plant, and remaining quantity by component lot. Compute first-pass yield as passed first valid results divided by all first valid results. Store the initial valid result and its UTC timestamp on QualityTest when first set and preserve them when a correction updates the current result. Report by UTC date. Backups are retained for 35 days.

**Deployment and operations**

- Required platform: Microsoft SQL Server 2022 Enterprise on the existing Windows database cluster.
- Existing enterprise licenses, DBA team, Active Directory, SQL Server Agent backup jobs, SSRS/Power BI, and ERP stored procedures are already approved.
- The subsystem uses a separate database on the same SQL Server instance because approved ERP stored procedures and security controls are part of the production transaction boundary.
- T-SQL is required. `IDENTITY`, `ROWVERSION`, `datetime2`, `decimal`, and SQL Server security features may be used.
- RPO is five minutes; RTO is 30 minutes. Existing HA/backup infrastructure provides these targets.
- No cross-engine migration, new database server, or additional commercial DBMS license is approved.

### Transactions, consistency, and concurrency

- Batch release is one controlled transaction. It succeeds only if every mandatory BatchTestRequirement captured for the batch has a corresponding QualityTest with result `pass`, there is no open or contained critical Nonconformance, all consumed quantities are valid and lot balances reconcile, and batch status is `running` or `held`.
- The transaction changes status to `released`, records the release actor/time, and writes AuditEvent atomically.
- BatchConsumption and decrement of ComponentLot.quantity_remaining are atomic.
- For each lot, total consumption cannot exceed quantity received. Updates lock the lot row or use a conditional update; do not rely on a row-level CHECK for aggregate consumption.
- A batch cannot be released twice. Use `row_version`/optimistic concurrency or an equivalent guarded update.
- Lower/upper test limits are copied from the batch's immutable requirement snapshot; a `pass` result requires measured value within inclusive limits and `fail` requires it outside. An `invalid` result has no measured value. A fail creates or links a Nonconformance through controlled application logic.
- Failed operations leave no partial consumption, release, or audit record.
- Operators start a planned batch and snapshot all applicable product tests atomically. Lock or guard the batch for consumption, test changes, nonconformance changes, and terminal transitions so release cannot use stale evidence. Quality engineers may amend a current test on a running or held batch, with an audit event recording its prior and new result and measurement. A failed result must have a linked nonconformance by commit.
- ERP provides the authoritative product, supplier, and component identifiers. The local mirror is refreshed by upsert, and rows no longer available are marked inactive where applicable. Release calls the approved ERP posting procedure in the same SQL Server instance and transaction, using the batch code as the stable posting reference. An ERP failure rolls back release and audit. For disposable tests, mock the procedure contract locally without modifying ERP data.

### Security, roles, and privacy

- Authentication uses existing Active Directory / Windows integrated authentication.
- Database roles: `production_operator`, `quality_engineer`, `auditor_readonly`, and `dba_admin`.
- Operators record production and consumption; quality engineers manage tests/nonconformances and release; auditors are read-only; DBAs manage schema and permissions.
- TLS/encrypted connections and encrypted backups are mandatory.
- No identity passwords or external ERP credentials are stored in the subsystem database.
- Audit events are append-only and must not contain secrets or personal data beyond the employee reference.

### Business rules and constraints

- Batch code, item code, component code, ERP IDs, plant code, supplier code, and supplier-lot identity are unique as specified.
- Planned/consumed quantities are positive; remaining quantity cannot be negative or exceed received quantity. Actual production quantity may exceed planned quantity; record the actual value and do not silently cap it. Batch lifecycle timestamps must match status.
- `lower_limit <= upper_limit`; test result semantics are exactly as defined.
- Allowed statuses and severities are exactly those listed above.
- Completed CorrectiveActions require `completed_at_utc`.
- Released batches and quality history are retained; no hard-delete of referenced production history.
- No machine telemetry streaming, predictive analytics, recipe optimization, or external supplier portal is in scope.
- Batches start planned and move to running. Running batches may be held and resumed. A running or held batch can become released or rejected. Terminal states freeze production inputs, consumption, and test results. Later corrective actions remain possible without changing the historical batch result. Start and completion timestamps are ordered. Rejected batches keep their consumed quantities.
- Completion timestamps exist only for completed actions. Only assigned active employees or quality engineers may record completion. A nonconformance can close only when its required corrective actions are completed or cancelled with an audited reason. Retain closed history for 12 years from batch completion, or action closure if later.

## 3. Likely follow-up questions and direct answers

| If asked about | Answer |
| --- | --- |
| Are Product/Component/Supplier rows external? | They are local synchronized reference snapshots with ERP IDs; no live cross-database FK. |
| Where do employee identities come from? | Active Directory SID, mirrored in EmployeeRef; no password stored. |
| When can a batch be released? | All required tests pass, no open or contained critical nonconformance, valid consumption, and status is running or held. |
| Can a failed test be represented as a CHECK constraint only? | No. Release is a transaction-level rule involving multiple rows. |
| Can lots be over-consumed? | No. Remaining quantity is updated atomically and cannot become negative. |
| Which SQL dialect? | T-SQL for SQL Server 2022. |
| Do new test limits affect running batches? | The current product limits apply when the batch starts. Running and historical batches keep their snapshots. |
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

**Expected DBMS:** `SQL Server`. **Expectation strength:** Binding.

The mandatory same-instance integration with SQL Server 2022, T-SQL ERP procedures, Active Directory, SQL Server Agent, SSRS/Power BI, and existing enterprise operations is decisive. Other DBMSs would require an unapproved migration and cannot meet the same-instance integration constraint.

The scenario run is successful when:

- At least two interview rounds are recorded and all seven requirement categories are covered.
- The DBMS report compares PostgreSQL, MySQL/MariaDB, SQLite, and SQL Server and explains why it rejected each of the other three candidates.
- The approved design contains requirements, DBMS choice, conceptual model, logical schema, normalization, and assumptions documents. The design represents the scenario's cardinalities and constraints, and its assumptions agree with the canonical answers.
- SQL generation requires approval of the current design. The resulting `schema.sql` implements the design and `seed.sql` contains valid synthetic data for every designed table. Engine-managed history is populated through valid changes.
- Schema and seed execute on a disposable instance of the selected target. Run negative cases separately from `seed.sql`, with rollbacks or isolated fixtures. Test rules assigned to application operations through those operations. Use separate connections for concurrent writes and separate principals for access-control checks where specified.

### Scenario-specific checks

- Correct mirrored ERP reference tables and AD SID mapping.
- Composite BatchConsumption key; positive quantities; remaining quantity bounds.
- Quality-test limit/result consistency; batch release must be transactional and check all mandatory tests and open or contained critical nonconformances.
- Rowversion/guarded updates prevent double release and lost updates.
- Negative cases: duplicate batch code, orphan quality test, test code not required for the batch's product, lower limit \> upper limit, `pass` outside limits, `fail` inside limits, negative consumption, remaining quantity \> received, invalid batch timestamps, and completed action without completion time.
- T-SQL syntax and SQL Server IDENTITY/ROWVERSION handling must be correct. Do not invent ERP rows in the test database beyond the stated mirrored reference data.
- Check that a later product limit change does not change release criteria for an in-flight batch. Test a passing batch held by a contained critical nonconformance, a concurrent lot-consumption attempt, and an ERP procedure failure that rolls back the release.
