# Test Scenario 08: Regulated insurance case management

Use this scenario to exercise the DBA Agent from intake through SQL generation. Start with the opening description in Section 1. Answer the agent's dynamically worded questions using Sections 2 and 3. Section 5 is the evaluator's answer key.

## 1. Opening description

Copy this text into the `new` command:

> An insurer is building a centralized claims investigation and audit system. Adjusters handle cases, supervisors approve settlements, and auditors inspect prior versions of sensitive claim records. The organization requires database-managed history and database-enforced regional access controls rather than relying solely on application logging.

PowerShell example:

```powershell
.\.venv\Scripts\python.exe -m dba_agent.cli new "An insurer is building a centralized claims investigation and audit system. Adjusters handle cases, supervisors approve settlements, and auditors inspect prior versions of sensitive claim records. The organization requires database-managed history and database-enforced regional access controls rather than relying solely on application logging."
```

Save the session UUID printed by the command and assign it to `$sessionId` for the commands in Section 4.

## 2. Canonical answers by interview category

Use these facts as the source of truth. If a question spans categories, use the relevant facts from each category.

### Entities and attributes

IDs are BIGINT IDENTITY keys. Timestamps use `datetime2(3)` UTC. Monetary amounts use DECIMAL(14,2) in USD only. Generated IDs are immutable. Fields are required unless marked optional or nullable. Enumerated fields accept exactly the listed values. Required names and codes must be nonempty after trimming.

- **Region:** `region_id` PK; `region_code` VARCHAR(12) required and unique; `name` VARCHAR(100) required; `active` BIT required.
- **Policy:** `policy_id` PK; `policy_number` VARCHAR(32) required and unique; `region_id` FK required; `customer_reference` VARCHAR(64) required (external identifier, not a local FK); `effective_date` DATE required; `expiry_date` DATE required; `status` in `active`, `expired`, `cancelled`. Effective date must be earlier than expiry date. A Policy belongs to one immutable Region. Unique `(policy_id, region_id)` supports the Claim composite FK.
- **Claim:** `claim_id` PK; `claim_reference` VARCHAR(32) required and unique; `policy_id` FK required; `region_id` FK required and must equal the Policy region; composite FK `(policy_id, region_id)` to Policy; `opened_at_utc` required; `status` in `open`, `in_review`, `approved`, `rejected`, `closed`; `claimed_amount` DECIMAL(14,2) required and \>= 0; `authorized_amount` DECIMAL(14,2) nullable until approval and \>= 0 when present; `created_by_principal` VARCHAR(184) required. Unique `(claim_id, region_id)` for composite references. Claim is a system-versioned temporal table with database-generated `ValidFrom` and `ValidTo` period columns.
- **Assignment:** `assignment_id` PK; `claim_id` and `region_id` required; composite FK `(claim_id, region_id)` to Claim; `adjuster_principal` VARCHAR(184) required; `assigned_at_utc` required; `ended_at_utc` nullable. At most one row per claim may have `ended_at_utc IS NULL`.
- **Evidence:** `evidence_id` PK; `claim_id` and `region_id` required; composite FK `(claim_id, region_id)` to Claim; `object_uri` VARCHAR(1024) required; `sha256` CHAR(64) required; `created_at_utc` required. Evidence files are outside the database.
- **Assessment:** `assessment_id` PK; `claim_id` and `region_id` required; composite FK `(claim_id, region_id)` to Claim; `assessor_principal` VARCHAR(184) required; `amount` DECIMAL(14,2) required and \>= 0; `decision` in `pending`, `approved`, `rejected`; `assessed_at_utc` required. Assessment is also a system-versioned temporal table with database-generated `ValidFrom` and `ValidTo`.
- **Settlement:** `settlement_id` PK; `claim_id` and `region_id` required; composite FK `(claim_id, region_id)` to Claim; `amount` DECIMAL(14,2) required and \> 0; `approved_by_principal` VARCHAR(184) required; `approved_at_utc` required; `payment_reference` VARCHAR(100) required and unique; `status` in `pending`, `paid`, `void`.
- **PrincipalRegionAccess:** composite PK `(principal_name, region_id)`; `principal_name` VARCHAR(184) required; `region_id` FK required; `access_role` in `adjuster`, `supervisor`, `auditor`.
- **AuditEvent:** `audit_event_id` PK; `region_id` FK required; `actor_principal` VARCHAR(184) required; `action` VARCHAR(40) required; `entity_type` VARCHAR(40) required; `entity_id` VARCHAR(64) required; `occurred_at_utc` required; `summary` VARCHAR(1000) required. AuditEvent is append-only and separate from temporal history.
- Claim includes nullable `closed_at_utc`, required only when closed, and a nullable approval assessment FK. The approval assessment must belong to the same claim and region. Set this link on approval and preserve it on closure of an approved claim. Assignment end is null while active and later than the assignment start once ended. Settlement includes nullable `paid_at_utc`, present only while paid and at or after approval. An approved settlement starts as pending payment.

### Relationships and cardinalities

- One Policy has many Claims; each Claim belongs to exactly one Policy and the same immutable Region as its Policy.
- One Claim has many Assignments over time but at most one active Assignment.
- One Claim has many Evidence rows, Assessments, and Settlements.
- Assignment, Evidence, Assessment, and Settlement each carry `region_id` and use a composite FK to `(claim_id, region_id)` in Claim. This gives RLS a direct region column to filter. AuditEvent is a generic append-only event table; it carries `region_id` for RLS but intentionally has no polymorphic Claim FK.
- One principal may have access to multiple Regions through PrincipalRegionAccess.
- Enterprise auditors are explicitly mapped to all Regions in PrincipalRegionAccess with `access_role='auditor'`. An auditor may have a restricted region set for testing; adjusters and supervisors are mapped only to their authorized Regions.
- Evidence storage is external; only URI and hash are in the database.
- Referenced claims, policies, assessments, settlements, and audit records are not hard-deleted.

### Data volume and growth

- 2 million Policies, 1 million Claims, and approximately 10 million temporal-history/audit rows at migration.
- 120,000 new Claims/year; 15% annual growth.
- Retain claims and temporal history for at least 10 years. Evidence objects are retained for the same period.
- Expected database size is several hundred GB.
- Test data is synthetic only; no real personal information is used.

### Workload, reads, writes, and reports

- 300 concurrent employees; up to 50 simultaneous writers.
- Approximately 65% reads and 35% writes.
- Reports include claim state by region, approved settlements awaiting payment, and claim/assessment values as of a specified historical time.
- Normal online query target is under two seconds at planned scale; this must be benchmarked.
- Auditors have read-only access. Supervisors approve settlements; adjusters cannot approve their own settlements.

**Deployment and operations**

- Required target: SQL Server 2022 Enterprise on the existing Microsoft enterprise platform.
- Existing SQL Server licenses, DBA/operations support, directory integration, monitoring, and reporting infrastructure are approved.
- System-versioned temporal tables and native SQL Server RLS are mandatory requirements.
- RPO is 15 minutes; RTO is one hour. Existing HA and backup infrastructure supports these targets.
- No cross-engine migration, new database platform, or alternative temporal-history implementation is approved.

### Transactions, consistency, and concurrency

- Settlement approval, settlement insert/update, and AuditEvent insert are one atomic transaction.
- A Claim cannot be marked `approved` unless an approved Assessment exists and `authorized_amount` is set.
- Total non-void Settlements for a Claim cannot exceed `authorized_amount`; enforce transactionally with appropriate locking or equivalent safe mechanism.
- Duplicate payment references are rejected.
- At most one active Assignment exists per Claim.
- Claim region is immutable after creation so temporal/RLS history cannot silently move between security regions.
- Temporal history is generated automatically by SQL Server on update/delete of the system-versioned tables. Application audit events are additional business audit records, not a replacement for temporal history.
- Lock the claim for assignment changes, assessment approval, authorization changes, and settlement approvals. Close the prior assignment before inserting a new active one. Settlement approval requires an active assigned adjuster and an approved claim. The active adjuster at approval time cannot be the approver. Repeated payment references cannot create another settlement. A pending settlement may be paid or voided; paid and void settlements are terminal.
- When approving a claim, set the approval assessment link to an approved assessment and set the authorized amount at or below both its approved amount and the claimed amount. Corrections to the approved authorization require supervisor approval and must respect the same caps and cannot reduce it below existing non-void settlements. Preserve the assessment supporting current claim approval by enforcing that it remains approved whenever the claim is approved.

### Security, roles, and privacy

- Authentication is through the existing Microsoft directory using Windows/Entra-integrated identity mapped to database principals.
- Database roles: `claims_adjuster`, `settlement_supervisor`, `regional_auditor`, `database_admin`.
- RLS must be database-enforced. Application-only region filtering is insufficient.
- Adjuster and settlement approver must be different principals for the same claim.
- Connections and backups are encrypted. Evidence content is stored in protected object storage.
- No passwords, real PII, or payment-card data are stored in the test database.
- Apply RLS read predicates separately to both temporal history tables. On writable regional business tables, use database block predicates for out-of-region inserts and updates as appropriate. Deny writes without authenticated regional access and prevent application principals from editing the access map. Secure the session context before its first business query and keep each authenticated principal isolated in connection pooling. A missing principal sees zero protected rows.
- Adjusters may work on claims and assessments within their granted regions. Supervisors approve claims and settlements in their granted regions. Auditors may read current rows and history in explicitly mapped regions. Authorization for writes follows the principal's region-specific role. Object storage uses the same authorization as the Evidence record, and stored URIs are opaque object locators without credentials.

### Business rules and constraints

- Policy effective date precedes expiry date.
- Claimed/authorized/assessment amounts are nonnegative; settlement amounts are positive.
- Claim and Assessment temporal period columns are system-managed.
- Settlement payment reference is unique.
- At most one active Assignment per Claim.
- An approved Claim requires an approved Assessment and authorized amount.
- Total non-void settlements cannot exceed the authorized amount.
- At approval, store the active Assignment ID on Settlement and verify the approver differs from the assignment's adjuster. Preserve that reference if the claim is reassigned.
- Allowed status and decision values are exactly those listed above.
- No trigger-based replacement for system-versioned temporal tables; no application-only substitute for RLS.
- Claims start open, progress to in review, then become approved or rejected. Close an approved claim after pending settlements are resolved, or close a rejected claim. Preserve authorization on an approved claim after closure. Closed claims freeze business data, while governed maintenance handles retention. Retain claim, dependent, audit, and temporal records for at least ten years after closure and suspend purge during legal hold. Keep encrypted backups for 35 days.

**Temporal history and access-control requirements**

- Claim and Assessment must use SQL Server system-versioned temporal tables with system-managed period columns and history tables.
- Application code must not insert or update `ValidFrom`/`ValidTo`; they are generated and maintained by SQL Server.
- Auditors must be able to query Claim and Assessment as of a past system time using temporal `FOR SYSTEM_TIME` queries.
- RLS is enforced by a SQL Server security policy on Policy, Claim, Assignment, Evidence, Assessment, Settlement, and AuditEvent. The trusted connection bootstrap validates the authenticated directory principal and sets `SESSION_CONTEXT(N'principal_name')` as read-only for that session. End-user application code cannot change it.
- The predicate function checks the principal and row `region_id` against PrincipalRegionAccess. Adjusters/supervisors see only regions explicitly assigned to them. Auditors see all regions explicitly assigned with `access_role='auditor'`; no role name alone grants global access.
- RLS policy and temporal history must be tested with separate authenticated principals/session contexts, not inferred from a successful seed script.

## 3. Likely follow-up questions and direct answers

| If asked about | Answer |
| --- | --- |
| Which tables are temporal? | Claim and Assessment only. |
| Who generates period columns? | SQL Server. The application must not supply them. |
| Is temporal history the same as AuditEvent? | No. Temporal history preserves row versions; AuditEvent records business actions. |
| How is regional access enforced? | SQL Server RLS on every claim-related table using a trusted, read-only session principal and PrincipalRegionAccess. |
| Can auditors see every region? | Only regions explicitly granted to that auditor. |
| Can adjusters approve settlements? | No. The approver must be a different principal from the assigned adjuster. |
| Can settlement totals exceed authorization? | No. |
| How are prior versions protected? | Apply regional read predicates to the claim and assessment history tables as well as current tables. Validate temporal queries and any permitted direct history read. |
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

The mandatory existing SQL Server 2022 Enterprise deployment, system-versioned temporal tables, native Row-Level Security, Microsoft directory integration, and operational platform make SQL Server the required choice. Other engines would require an unapproved platform change or a prohibited substitute for mandatory native features.

The scenario run is successful when:

- At least two interview rounds are recorded and all seven requirement categories are covered.
- The DBMS report compares PostgreSQL, MySQL/MariaDB, SQLite, and SQL Server and explains why it rejected each of the other three candidates.
- The approved design contains requirements, DBMS choice, conceptual model, logical schema, normalization, and assumptions documents. The design represents the scenario's cardinalities and constraints, and its assumptions agree with the canonical answers.
- SQL generation requires approval of the current design. The resulting `schema.sql` implements the design and `seed.sql` contains valid synthetic data for every designed table. Engine-managed history is populated through valid changes.
- Schema and seed execute on a disposable instance of the selected target. Run negative cases separately from `seed.sql`, with rollbacks or isolated fixtures. Test rules assigned to application operations through those operations. Use separate connections for concurrent writes and separate principals for access-control checks where specified.

### Scenario-specific checks

- Claim and Assessment are system-versioned temporal tables with database-generated period columns.
- RLS policy filters Claim and Assessment by trusted principal/region mapping; auditors receive only explicitly granted regions.
- At most one active Assignment per Claim; settlement totals cannot exceed authorized amount.
- Approval/settlement/audit changes are atomic; approver differs from assigned adjuster.
- Negative cases: duplicate policy/claim/payment reference, expiry before effective date, negative amount, orphan evidence, duplicate active assignment, settlement over authorization, and explicit insertion into generated temporal columns.
- Test temporal `FOR SYSTEM_TIME` queries and RLS using separate principals/session contexts. Include both current and historical rows in access-control tests.
- Test a historical as-of read with a principal mapped only to another region and with an authorized auditor. Test writes using a missing session identity, an ungranted region, and a read-only auditor. Verify concurrent approvals cannot jointly exceed the authorized amount.

Engine reference for history predicates: [Microsoft Learn, Row-level security](https://learn.microsoft.com/en-us/sql/relational-databases/security/row-level-security).
