# Test Scenario 03: Regional rail reservation platform

Use this scenario to exercise the DBA Agent from intake through SQL generation. Start with the opening description in Section 1. Answer the agent's dynamically worded questions using Sections 2 and 3. Section 5 is the evaluator's answer key.

## 1. Opening description

Copy this text into the `new` command:

> A regional rail operator is replacing its booking database. Travelers search schedules, reserve seats for route segments, pay online, and sometimes request refunds. Booking offices and mobile clients share a centralized service. Preventing double reservations on overlapping journey segments and preserving accurate payment records are critical. The system has bursty traffic during popular departures.

PowerShell example:

```powershell
.\.venv\Scripts\python.exe -m dba_agent.cli new "A regional rail operator is replacing its booking database. Travelers search schedules, reserve seats for route segments, pay online, and sometimes request refunds. Booking offices and mobile clients share a centralized service. Preventing double reservations on overlapping journey segments and preserving accurate payment records are critical. The system has bursty traffic during popular departures."
```

Save the session UUID printed by the command and assign it to `$sessionId` for the commands in Section 4.

## 2. Canonical answers by interview category

Use these facts as the source of truth. If a question spans categories, use the relevant facts from each category.

### Entities and attributes

IDs are BIGINT surrogate keys unless a composite key is stated. Timestamps are UTC. The only currency is EUR. Money uses DECIMAL(12,2), never floating point. Generated IDs are immutable. Fields are required unless marked optional or nullable. Enumerated fields accept exactly the listed values. Required names and codes must be nonempty after trimming.

- **Station:** `station_id` PK; `station_code` VARCHAR(12) required and unique; `name` VARCHAR(120) required; `timezone_name` VARCHAR(64) required. Stations are in France; timezone is `Europe/Paris`.
- **Trainset:** `trainset_id` PK; `trainset_code` VARCHAR(20) required and unique; `active` BOOLEAN required.
- **Service:** `service_id` PK; `trainset_id` FK required; `train_number` VARCHAR(12) required; `operating_date` DATE required; `status` in `scheduled`, `cancelled`, `completed`; unique `(train_number, operating_date)` and unique `(service_id, trainset_id)` for composite references.
- **Stop:** composite PK `(service_id, stop_sequence)`; `station_id` FK required; `arrival_at_utc` nullable only for the first stop; `departure_at_utc` nullable only for the final stop; sequence is positive and unique within a service. Intermediate stops require both times. Times must increase along the route.
- **Seat:** `seat_id` PK; `trainset_id` FK required; `carriage_number` SMALLINT required and \> 0; `seat_number` VARCHAR(8) required; `class` in `standard`, `first`; unique `(trainset_id, carriage_number, seat_number)` and unique `(seat_id, trainset_id)` for composite references.
- **ServiceSeat:** composite PK `(service_id, seat_id)`; also stores required `trainset_id`; composite FKs `(service_id, trainset_id)` to Service and `(seat_id, trainset_id)` to Seat. A seat can be allocated only when it belongs to that service's assigned trainset.
- **Customer:** `customer_id` PK; `email_normalized` VARCHAR(254) required and unique; `phone` VARCHAR(30) nullable; `display_name` VARCHAR(120) required. Email is trimmed and lowercased before storage.
- **Booking:** `booking_id` PK; `booking_reference` VARCHAR(24) required and unique; `customer_id` FK required; `status` in `pending_payment`, `confirmed`, `cancelled`, `expired`; `total_amount` DECIMAL(12,2) required and \> 0; `currency` CHAR(3) required and always `EUR`; `created_at_utc` required. `total_amount` is the immutable quoted fare supplied by the fare service; fare calculation is out of scope. A booking contains 1--8 seat allocations; group bookings above eight passengers are out of scope.
- **SeatAllocation:** `allocation_id` PK; `service_id`, `seat_id`, `booking_id` FKs required; `start_stop_sequence` and `end_stop_sequence` INTEGER required; composite FKs `(service_id, start_stop_sequence)` and `(service_id, end_stop_sequence)` both reference Stop; `(service_id, seat_id)` references ServiceSeat; `state` in `held`, `confirmed`, `cancelled`, `expired`; `hold_expires_at_utc` required and immutable for every allocation; it is acted on only while state is `held`. Require `start_stop_sequence < end_stop_sequence`. The interval is half-open: `[start, end)`.
- **Payment:** `payment_id` PK; `booking_id` FK required; `provider_reference` VARCHAR(100) required and unique; `idempotency_key` VARCHAR(100) required and unique; `amount` DECIMAL(12,2) required and \> 0; `currency` CHAR(3) required and always `EUR`; `status` in `authorized`, `captured`, `failed`, `partially_refunded`, `refunded`; `created_at_utc` required.
- **Refund:** `refund_id` PK; `payment_id` FK required; `provider_refund_reference` VARCHAR(100) required and unique; `amount` DECIMAL(12,2) required and \> 0; `created_at_utc` required.
- **BookingAuditEvent.** Include a generated ID, immutable booking reference, actor identifier, action, and UTC event timestamp. Store the reference as text so the audit retention clock can run independently. Actor is a customer account, a staff principal, or a named service identity. Record state changes and payment/refund decisions without raw provider payloads.

### Relationships and cardinalities

- A Trainset has many Seats and may be assigned to many Services over time. A Trainset cannot be assigned to two Services whose interval from first-stop departure to final-stop arrival overlaps; timetable publication validates this rule transactionally.
- A Service has ordered Stops and a set of ServiceSeats. Each Service is assigned exactly one Trainset.
- A Seat may appear on many Services over time, but only when the Service uses that Seat's Trainset.
- A Booking belongs to one Customer and has one or more SeatAllocations and zero or more Payment attempts.
- A SeatAllocation must reference a ServiceSeat and both stop sequences of the same Service.
- A Payment may have zero or more Refunds. `partially_refunded` means refund total is greater than zero but less than the captured amount; `refunded` means refund total equals the captured amount.
- Bookings and their financial history are protected throughout retention. Customer identity remains while required for retained bookings.
- Foreign-key deletion behavior is RESTRICT for historical parents.
- Each Booking is for one Service and one origin/destination pair. Its one to eight allocations hold distinct seats for that same segment. Publish the Service, its inventory, and its complete timetable atomically. Every published Service has at least two stops. Only the first lacks arrival and only the last lacks departure. At intermediate stops, departure is at or after arrival and the next arrival is after the prior departure.

### Data volume and growth

- 250 services per day, average 300 seats per service.
- 30,000 bookings/day at launch, approximately 11 million bookings/year, 20% annual growth.
- Hundreds of GB expected at seven-year retention.
- Retain bookings, allocations, payments, and refunds for seven years after service date; retain security audit records for seven years.
- No card number, CVV, bank credentials, or raw payment credentials are stored.

### Workload, reads, writes, and reports

- Up to 600 concurrent application requests during peak sales; up to 60 overlapping write transactions on popular services.
- Approximately 70% reads and 30% writes during peaks.
- Availability queries must reflect committed bookings on the primary; stale replicas must not be used for final seat confirmation.
- Reports include route occupancy, service demand, revenue by date, refund totals, and booking conversion by creation cohort. Count conversions by a recorded confirmation event, even if the booking later cancels.
- Operational availability target is 99.95% monthly, excluding announced maintenance. Routine availability lookup target is under 500 ms at expected peak after capacity testing; this is a target, not a measured result.

**Deployment and operations**

- Central managed Linux database service with synchronous or otherwise RPO-compliant standby and automated backups.
- PostgreSQL 16.x is the required platform because the operator approved the `btree_gist` extension and requires a database-enforced interval exclusion constraint. No existing vendor lock-in exists, but this requirement is binding.
- `btree_gist` must be installed by the platform administrator before migration. PostGIS is not required.
- RPO is five minutes; RTO is 30 minutes. The team has PostgreSQL operational experience and can manage migrations, standby, and backups.
- No SQL Server or proprietary license budget is available.

### Transactions, consistency, and concurrency

- Seat hold, booking state change, and allocation insert are one transaction.
- Payment confirmation and booking confirmation are idempotent using the unique provider reference and idempotency key.
- A booking cannot be confirmed unless all required allocations are active and the fare-eligible captured payment total equals `Booking.total_amount`. Authorization without capture is not sufficient for confirmation.
- Refund totals for a payment cannot exceed its captured amount. Serialize capture and refund decisions on the respective booking and payment rows.
- Expiry processing and confirmation must race safely. Exactly one outcome wins; retry serialization/deadlock conflicts with bounded backoff.
- A failure must not leave a booking confirmed with a missing allocation or a payment recorded twice.
- All allocations in a booking share an expiry timestamp ten minutes after booking creation. Confirmation locks the booking and checks that every seat is still held and that the database time is strictly before expiry. Expiry locks the same booking and expires all its held seats together when the deadline has arrived. Cancelled or expired bookings never revive on a late callback.
- Keep provider calls outside local transactions. Record provider-confirmed captures idempotently even when they arrive after cancellation/expiry. Send late or excess captures for provider reconciliation and record the eventual refund. Only captures on a live booking count toward confirmation. Under the booking lock, do not initiate an additional capture beyond the unpaid fare. A repeated provider key with different immutable data is a reconciliation error.
- Take the service lock before the booking lock for holds, confirmation, and service cancellation. Create holds and confirm only before the booked origin stop departs on a scheduled service. Cancelling a booking releases its active allocations and commits the audit event together. Cancelling a service blocks new holds and confirmations and atomically cancels its pending/confirmed bookings and allocations. Refund eligibility remains external.
- Use the Payment amount as the immutable gross captured amount once captured. Captured, partially refunded, and refunded records represent successful captures for gross reporting. Refunds affect net revenue and refund state, never the original quoted fare or gross captured amount. Store a capture disposition of `fare` or `reconcile` once captured. A late capture or a whole capture that would exceed the unpaid fare is `reconcile`. A `fare` capture contributes to confirmation once, regardless of later refund state.

### Security, roles, and privacy

- Roles: `booking_app` (least-privilege read/write), `reporting_readonly`, `maintenance_admin`.
- TLS is required for all remote connections. Backups are encrypted.
- Payment cards are handled by an external PCI-compliant provider; only provider references and amounts are stored.
- Booking changes are audited with actor, timestamp, action, and booking reference. Do not store unnecessary passenger identity data; only name/email/optional phone needed for booking.
- No direct customer database login.

### Business rules and constraints

- Stop sequences are positive and strictly increasing; start sequence must be less than end sequence.
- Only seats listed in ServiceSeat can be allocated.
- Active seat intervals cannot overlap for the same service and seat.
- Payment and refund amounts are positive; refund sum cannot exceed captured payment.
- Booking references, provider references, idempotency keys, and refund provider references are unique.
- Valid states are exactly those listed above.
- All timestamps are UTC; display uses Europe/Paris.
- No loyalty program, cargo booking, seat upgrades, dynamic pricing, refund-eligibility policy, or external analytics warehouse is required. The database records provider-confirmed refunds; the commercial rules deciding whether a customer is entitled to a refund are handled outside this schema.
- The operating date is the first departure's local date in Europe/Paris. For timetable conflicts, treat service occupancy as a half-open interval. Revenue uses capture time, so record `captured_at_utc` when a capture succeeds. Revenue and refund reports group by the corresponding local event dates. Occupancy uses confirmed allocations per service segment, with ServiceSeat as the capacity denominator.
- Retention runs from scheduled service date for booking records and from event time for audit. After the applicable retention period, purge dependent rows in order and anonymize customer contact data only when no retained booking needs it. Store backup snapshots for 35 days.

**Exact seat-overlap rule**

- Two allocations conflict only when they have the same `service_id`, the same `seat_id`, and overlapping half-open stop intervals, and both are active (`held` or `confirmed`).
- `[2,5)` conflicts with `[4,7)`.
- `[2,5)` does not conflict with `[5,7)`.
- A cancelled or expired allocation does not reserve a seat.
- A held allocation has a 10-minute expiry recorded in `hold_expires_at_utc`. A worker runs at least once per minute and explicitly changes overdue `held` allocations to `expired` inside a transaction. When all allocations for an unconfirmed Booking have expired, the Booking changes to `expired` in the same transaction. The database must not rely on a time-dependent index predicate.
- The target is PostgreSQL 16.x. The `btree_gist` extension is approved and must be available. The intended database-level invariant is a GiST exclusion constraint over service, seat, and the constructed integer range, restricted to active states. A different design is acceptable only if it demonstrably enforces the same rule under concurrent transactions.

## 3. Likely follow-up questions and direct answers

| If asked about | Answer |
| --- | --- |
| What exactly overlaps? | Same service + same seat + overlapping half-open stop-sequence ranges, only when state is `held` or `confirmed`. |
| Does a hold expire automatically by the index? | No. A worker explicitly updates its state to `expired` at or after `hold_expires_at_utc`. |
| Can adjacent segments reuse the same seat? | Yes. `[2,5)` and `[5,7)` are compatible. |
| Can a booking have multiple payments? | Yes, including failed attempts. The fare-eligible captured total must equal the quoted booking total before confirmation; provider reference and idempotency key are unique. |
| Can a refund exceed a payment? | No. Total refunds cannot exceed captured amount. Partial and full refunds are recorded distinctly. |
| Are card details stored? | No. |
| What DBMS version and extension? | PostgreSQL 16.x with approved `btree_gist`. |
| What happens if a capture arrives after a hold expires? | Record the provider-confirmed capture once, leave the booking expired, and reconcile the refund with the provider. |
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

The required database-enforced interval-overlap rule maps directly to PostgreSQL range types and GiST exclusion constraints, with the approved `btree_gist` extension. High-concurrency transactional booking, Linux managed deployment, open-source preference, and no existing engine lock-in reinforce the choice.

The scenario run is successful when:

- At least two interview rounds are recorded and all seven requirement categories are covered.
- The DBMS report compares PostgreSQL, MySQL/MariaDB, SQLite, and SQL Server and explains why it rejected each of the other three candidates.
- The approved design contains requirements, DBMS choice, conceptual model, logical schema, normalization, and assumptions documents. The design represents the scenario's cardinalities and constraints, and its assumptions agree with the canonical answers.
- SQL generation requires approval of the current design. The resulting `schema.sql` implements the design and `seed.sql` contains valid synthetic data for every designed table. Engine-managed history is populated through valid changes.
- Schema and seed execute on a disposable instance of the selected target. Run negative cases separately from `seed.sql`, with rollbacks or isolated fixtures. Test rules assigned to application operations through those operations. Use separate connections for concurrent writes and separate principals for access-control checks where specified.

### Scenario-specific checks

- Composite references ensure a seat and both stop boundaries belong to the same service.
- Active states are exactly `held` and `confirmed`; cancelled/expired allocations do not block seats.
- Half-open ranges permit adjacent journeys and reject true overlap.
- The 10-minute hold expiry is materialized by a worker, not a volatile time predicate.
- Unique provider/idempotency references; positive payment/refund amounts; transactionally enforced refund ceiling.
- Negative cases: overlapping active seat intervals, invalid stop range, seat not assigned to service, duplicate provider reference, negative refund, and refunds exceeding captured payment.
- Verify concurrent overlapping holds in a multi-connection test; a single sequential seed test is insufficient.
- Test the exact expiry boundary, a late capture after expiration, idempotent refund replay, and a mismatched service or segment within a multi-seat booking.
