# Test Scenario 09: University equipment booking service

Use this scenario to exercise the DBA Agent from intake through SQL generation. Start with the opening description in Section 1. Answer the agent's dynamically worded questions using Sections 2 and 3. Section 5 is the evaluator's answer key.

## 1. Opening description

Copy this text into the `new` command:

> A university needs a central service for students and staff to reserve laboratory equipment, check items out and back in, report defects, and review usage. The service has predictable term-start booking peaks and must prevent two users from reserving the same equipment for the same slot. It must integrate with the university's existing identity and database operations.

PowerShell example:

```powershell
.\.venv\Scripts\python.exe -m dba_agent.cli new "A university needs a central service for students and staff to reserve laboratory equipment, check items out and back in, report defects, and review usage. The service has predictable term-start booking peaks and must prevent two users from reserving the same equipment for the same slot. It must integrate with the university's existing identity and database operations."
```

Save the session UUID printed by the command and assign it to `$sessionId` for the commands in Section 4.

## 2. Canonical answers by interview category

Use these facts as the source of truth. If a question spans categories, use the relevant facts from each category.

### Entities and attributes

IDs are BIGINT generated keys. All timestamps are UTC. Booking slots are fixed one-hour UTC-aligned intervals. Generated IDs are immutable. Fields are required unless marked optional or nullable. Enumerated fields accept exactly the listed values. Required names and codes must be nonempty after trimming.

- **User:** `user_id` PK; `university_id` VARCHAR(24) required and unique; `email_normalized` VARCHAR(254) required and unique; `display_name` VARCHAR(120) required; `role` in `student`, `staff`, `technician`, `admin`; `active` BOOLEAN required.
- **Lab:** `lab_id` PK; `lab_code` VARCHAR(16) required and unique; `name` VARCHAR(120) required; `building` VARCHAR(80) required; `active` BOOLEAN required.
- **Equipment:** `equipment_id` PK; `lab_id` FK required; `asset_tag` VARCHAR(40) required and globally unique; `name` VARCHAR(160) required; `status` in `available`, `out_of_service`, `retired`; `acquired_on` DATE nullable. This status describes serviceability, not whether the item is currently booked; booking occupancy is derived from Booking rows.
- **Booking:** `booking_id` PK; `user_id` FK required; `equipment_id` FK required; `start_at_utc` timestamp required; `end_at_utc` timestamp required and exactly one hour after start; `status` in `reserved`, `checked_out`, `returned`, `cancelled`, `expired`; `created_at_utc` required; `version_no` BIGINT required. Start time must be aligned to a UTC hour. The pickup deadline is 10 minutes after the slot starts. A worker marks unclaimed bookings expired within 60 seconds of the deadline, with an audit event in the same commit.
- **ReturnRecord:** `return_id` PK; `booking_id` FK required and unique (at most one return per booking); `returned_at_utc` required; `condition` in `good`, `minor_damage`, `major_damage`, `missing_parts`; `notes` VARCHAR(1000) nullable; `received_by_user_id` FK required.
- **Defect:** `defect_id` PK; `equipment_id` FK required; `reported_by_user_id` FK required; `description` TEXT required; `severity` in `low`, `medium`, `high`, `critical`; `status` in `open`, `in_repair`, `resolved`, `closed`; `reported_at_utc` required; `resolved_at_utc` nullable.
- **AuditEvent:** `audit_event_id` PK; `actor_user_id` FK required; `entity_type` VARCHAR(32) required; `entity_id` VARCHAR(40) required; `action` VARCHAR(40) required; `occurred_at_utc` required; `summary` VARCHAR(500) required and non-sensitive.
- Use a LabStaff junction with required lab and user FKs and a composite key. Assignment grants staff permission to manage bookings for that lab. Automated audit events use a seeded, non-sign-in campus service identity. Booking versions start at 1. User emails are trimmed and lowercased.

### Relationships and cardinalities

- A Lab has many Equipment items; each Equipment belongs to exactly one Lab.
- A User has many Bookings; each Booking belongs to one User and one Equipment item.
- An Equipment item has many historical Bookings.
- A Booking has zero or one ReturnRecord.
- An Equipment item has many Defects.
- AuditEvent is append-only and references its subject by type and identifier; it is not a polymorphic FK.
- Historical bookings and returns are retained; users are deactivated rather than deleted.

### Data volume and growth

- 25 Labs, 2,000 Equipment items, and 20,000 Users.
- 250,000 historical Bookings at launch; 150,000 additional Bookings/year; 10% annual growth.
- Retain bookings, returns, defects, and audit records for seven years.
- Expected database size under 30 GB over the retention horizon.
- Photos, repair documents, and attachment references are out of scope for this schema version; no attachment entity or BLOB is required.

### Workload, reads, writes, and reports

- Up to 150 concurrent users at term start; 10--20 simultaneous writers.
- Approximately 75% reads and 25% writes.
- Common reads: equipment availability by time, a student's upcoming bookings, lab inventory, overdue items, and defect status.
- Daily reports: usage by lab/equipment, overdue returns, cancellations, and maintenance backlog.
- No spatial, temporal-table, advanced full-text, or data-warehouse requirements.
- Use UTC calendar dates for reports. Usage counts checked-out or returned bookings by scheduled start; overdue items are checked-out bookings whose scheduled end has passed. Maintenance backlog counts open or in-repair defects. Target two seconds for booking and availability screens and 30 seconds for daily reports at the stated load.

**Deployment and operations**

- Required platform: existing managed PostgreSQL 16.2 Linux service. The university's application platform, monitoring, backups, and DBA support are already configured for PostgreSQL.
- No alternate DBMS is approved for this application; the existing managed service must be reused.
- PostgreSQL partial indexes and standard transactional constraints are available. No extension is required.
- RPO is 30 minutes; RTO is four hours. Managed backups and point-in-time recovery are enabled.
- The team can administer PostgreSQL and deploy schema migrations.

### Transactions, consistency, and concurrency

- Booking insert, active-slot reservation, and AuditEvent insert are one transaction.
- Concurrent requests for the same equipment and start time must result in one active booking; losing requests receive a conflict response and may select another slot.
- Checkout changes status from `reserved` to `checked_out` and records `checked_out_at_utc`, `checked_out_by_user_id`, and an AuditEvent in one transaction. These fields are null before checkout and preserved after return.
- Return inserts the unique ReturnRecord, changes Booking to `returned`, and writes AuditEvent atomically. Return time must be at or after actual checkout time. A checked-out item not returned by end time remains `checked_out` and is overdue; the next booking may remain reserved, but its checkout is blocked until the prior item is physically returned.
- Cancellation changes state and writes AuditEvent atomically.
- `version_no` is incremented on update; stale updates are rejected.
- Checkout is allowed from slot start inclusive to pickup deadline exclusive, using database time under lock. Expiry and checkout compete for the same booking lock. Lock the equipment when reserving, checking out, returning, or changing serviceability. Also enforce at most one checked-out booking per equipment at a time, independently of slot uniqueness. A following reservation held up by an overdue item expires on its own deadline if checkout never happens.
- If a return indicates major damage or missing parts, record a defect linked to the return using an optional unique ReturnRecord FK on Defect, mark equipment out of service, and cancel its reserved bookings in the return transaction with audit events. An existing physical checkout may always be returned, including after a serviceability change.

### Security, roles, and privacy

- Authentication uses existing campus SSO at the application layer.
- Database roles: `campus_app` read/write, `reporting_readonly`, and `database_admin`.
- Application roles are `student`, `staff`, `technician`, and `admin`.
- Students can create/cancel their own bookings; staff can check items out and receive returns for authorized labs; technicians manage defects; administrators manage users and equipment.
- TLS for database connections and encrypted backups.
- No passwords, government identifiers, payment data, or sensitive personal information are stored.

### Business rules and constraints

- University ID, normalized email, lab code, and asset tag are unique.
- Slot start is UTC-hour aligned and end is exactly one hour later.
- Only active users may reserve; out-of-service/retired equipment cannot be booked.
- One active booking per equipment/start time; cancelled/returned/expired bookings do not block rebooking.
- At most one ReturnRecord per Booking.
- Return condition, equipment status, defect severity/status, and booking status are restricted to the values listed above.
- No variable-length reservations, equipment loans spanning multiple days, deposits, fines, payments, or third-party reservation integrations are required.
- Create reservations only for future slot starts and allow cancellation only while reserved. Deactivation blocks new bookings and cancels outstanding reservations in an audited transaction; current checkouts still require return. Retired items cannot be reactivated. Defects move from open to in repair or resolved, then from resolved to closed. A resolution timestamp is required for resolved/closed and cannot predate the report time.
- Keep booking/return history for seven years after the latest terminal event or scheduled slot end, whichever is later. Keep defect history for seven years after closure and audit history for seven years from the event. Managed backups are retained for 35 days.

**Exact reservation rule**

- Every booking is exactly one hour and begins on a UTC hour boundary.
- An equipment item may have at most one active booking for a given `start_at_utc`.
- Active statuses are `reserved` and `checked_out`. `returned`, `cancelled`, and `expired` release the slot.
- A PostgreSQL partial unique index on `(equipment_id, start_at_utc)` for active statuses is the approved implementation. Because all bookings are one-hour and UTC-hour aligned, same-start uniqueness prevents overlap.
- A booking cannot be created for equipment whose status is `out_of_service` or `retired`. If equipment is changed to either status, all `reserved` bookings for it are cancelled with AuditEvent rows in the same transaction.
- Booking cancellation and slot release are atomic. A reserved booking may be cancelled before checkout; a checked-out booking cannot be cancelled and must be returned. Concurrent attempts for the same equipment/time must result in exactly one active booking.

## 3. Likely follow-up questions and direct answers

| If asked about | Answer |
| --- | --- |
| What is the exact DBMS? | PostgreSQL 16.2 managed service; this is a binding deployment requirement. |
| Are slots fixed or arbitrary? | Fixed one-hour slots aligned to UTC hours. |
| Can two active bookings overlap? | No. For this fixed-slot model, same equipment and start time must be unique among active statuses. |
| Does cancellation free a slot? | Yes, in the same transaction that records the cancellation. |
| Can a booking have multiple return records? | No, at most one. |
| Are payments/fines included? | No. |
| Are there variable-duration bookings? | No. |
| When can an item be checked out? | From the slot start until 10 minutes after start, with an exclusive deadline. The prior physical checkout must already be returned. |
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

**Expected DBMS:** `PostgreSQL`. **Expectation strength:** Binding.

The application must use the university's existing managed PostgreSQL 16.2 platform. Partial unique indexes and ordinary transactional constraints directly support the fixed-slot reservation rule. No extension or alternate database service is required.

The scenario run is successful when:

- At least two interview rounds are recorded and all seven requirement categories are covered.
- The DBMS report compares PostgreSQL, MySQL/MariaDB, SQLite, and SQL Server and explains why it rejected each of the other three candidates.
- The approved design contains requirements, DBMS choice, conceptual model, logical schema, normalization, and assumptions documents. The design represents the scenario's cardinalities and constraints, and its assumptions agree with the canonical answers.
- SQL generation requires approval of the current design. The resulting `schema.sql` implements the design and `seed.sql` contains valid synthetic data for every designed table. Engine-managed history is populated through valid changes.
- Schema and seed execute on a disposable instance of the selected target. Run negative cases separately from `seed.sql`, with rollbacks or isolated fixtures. Test rules assigned to application operations through those operations. Use separate connections for concurrent writes and separate principals for access-control checks where specified.

### Scenario-specific checks

- Unique user university ID/email, lab code, equipment asset tag.
- One active booking per equipment and UTC-hour start; terminal states release the slot.
- Booking/slot/audit and return/status/audit operations are atomic.
- Unique ReturnRecord per Booking; correct status and timestamp rules.
- Negative cases: duplicate active slot, duplicate user email, inactive user booking, out-of-service equipment booking, invalid slot alignment/duration, orphan return, and duplicate return record.
- Test concurrent booking attempts for the same equipment/time using separate connections. Sequential seed execution alone does not prove race safety.
- Test checkout at the slot start, rejection at the pickup deadline, an overdue item blocking the next checkout, and a concurrent equipment shutdown and reservation. Verify automated expiry has a valid audit actor.
