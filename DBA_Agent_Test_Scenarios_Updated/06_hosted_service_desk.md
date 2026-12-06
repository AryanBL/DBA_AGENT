# Test Scenario 06: Hosted service desk for small businesses

Use this scenario to exercise the DBA Agent from intake through SQL generation. Start with the opening description in Section 1. Answer the agent's dynamically worded questions using Sections 2 and 3. Section 5 is the evaluator's answer key.

## 1. Opening description

Copy this text into the `new` command:

> A software company sells a lightweight help-desk application to small organizations. Each customer receives a separate database on an inexpensive managed hosting account. The application handles support tickets, messages, tags, assignments, and service-level deadlines. The team needs a straightforward migration path for its existing PHP web application and cannot add another hosting tier.

PowerShell example:

```powershell
.\.venv\Scripts\python.exe -m dba_agent.cli new "A software company sells a lightweight help-desk application to small organizations. Each customer receives a separate database on an inexpensive managed hosting account. The application handles support tickets, messages, tags, assignments, and service-level deadlines. The team needs a straightforward migration path for its existing PHP web application and cannot add another hosting tier."
```

Save the session UUID printed by the command and assign it to `$sessionId` for the commands in Section 4.

## 2. Canonical answers by interview category

Use these facts as the source of truth. If a question spans categories, use the relevant facts from each category.

### Entities and attributes

IDs are BIGINT generated keys. Timestamps are UTC. Email and tag names are trimmed and lowercased before storage. Organization codes and ticket references are trimmed and uppercased. Generated IDs are immutable. Fields are required unless marked optional or nullable. Enumerated fields accept exactly the listed values. Required names and codes must be nonempty after trimming.

- **Organization:** `organization_id` PK; `organization_name` VARCHAR(160) required; exactly one Organization row per customer database; `organization_code` VARCHAR(32) required and unique within that database.
- **User:** `user_id` PK; `organization_id` FK required; `email_normalized` VARCHAR(254) required and unique within the database; `display_name` VARCHAR(120) required; `role` in `requester`, `agent`, `admin`; `active` BOOLEAN required.
- **Ticket:** `ticket_id` PK; `ticket_reference` VARCHAR(32) required and unique; `creator_user_id` FK required; `assignee_user_id` FK nullable; `subject` VARCHAR(200) required; `status` in `open`, `pending`, `resolved`, `closed`; `priority` in `low`, `normal`, `high`, `urgent`; `created_at_utc` required; `closed_at_utc` nullable; `version_no` BIGINT required and starts at 1.
- **Message:** `message_id` PK; `ticket_id` FK required; `author_user_id` FK required; `body` TEXT required and nonempty; `visibility` in `public`, `internal`; required author-role snapshot with the same values as User.role; `created_at_utc` required. Messages are append-only.
- **Tag:** `tag_id` PK; `tag_name` VARCHAR(50) required and unique within the customer database.
- **TicketTag:** composite PK `(ticket_id, tag_id)`; both FKs required.
- **StatusHistory:** `status_history_id` PK; `ticket_id` FK required; `actor_user_id` FK required; `old_status` nullable only for initial creation; `new_status` required; `changed_at_utc` required; optional `note` VARCHAR(500).
- **SLAPlan:** `sla_plan_id` PK; `plan_name` VARCHAR(80) required and unique; `target_minutes` INTEGER required and \> 0. Exactly three plans are seeded: `standard` = 480 minutes, `priority` = 240 minutes, and `urgent` = 60 minutes.
- **TicketSLA:** `ticket_id` PK and FK; `sla_plan_id` FK required; `target_minutes_snapshot` INTEGER required and \> 0; `deadline_at_utc` required. Every Ticket has exactly one TicketSLA row. The snapshot preserves the target even if an SLAPlan is edited later.
- **AssignmentHistory.** Generated ID, required ticket FK, required actor user FK, optional old and new assignee user FKs, and required UTC change timestamp. Old and new assignee IDs must differ, treating null as unassigned. History is append-only.

### Relationships and cardinalities

- Each database contains exactly one Organization and only that organization's users/tickets.
- One Organization has many Users.
- A User may create many Tickets and may be assigned many Tickets.
- Each Ticket has exactly one creator and zero or one current assignee.
- A Ticket has many Messages, StatusHistory rows, and Tags through TicketTag.
- A Ticket has exactly one TicketSLA row.
- Every Message author and every StatusHistory actor must be a User in the same customer database.
- No cross-database joins, shared global tenant database, or cross-customer transactions.

### Data volume and growth

Per customer database:

- 200 Users, 100,000 historical Tickets, and 700,000 Messages at initial migration.
- 25,000 new Tickets per year; the capacity model uses exactly seven Messages per Ticket on average.
- Average Message body is 2 KB and maximum body is 32 KiB of UTF-8 data. At five years, the planning total is 225,000 Tickets and 1,575,000 Messages, approximately 4 GB including indexes.
- Tickets, messages, and status history are retained for five years after closure; after that, the customer may request anonymization or deletion under the contract. No hard-delete while referenced records remain.
- Attachments, file uploads, and object-storage references are out of scope for this version; Message.body contains text only.

### Workload, reads, writes, and reports

- Peak 30 concurrent users and 5--10 simultaneous writers per customer database.
- Approximately 85% reads and 15% writes.
- Common queries: ticket reference lookup, open-ticket filters, assignee queue, tags, SLA deadlines, and dashboard counts.
- Monthly SLA reports aggregate ticket response/resolution times.
- PHP uses a connection pool only if the managed host provides one; otherwise standard persistent connection limits apply.
- No global cross-customer analytics or real-time data warehouse is required.
- Target two seconds for operational lists and 30 seconds for a monthly SLA report at the stated per-database load. Use UTC for dashboards and monthly boundaries. First response is the first public message recorded as an agent or admin response, excluding messages from the creator. First resolution is the first transition to resolved. The plan deadline measures first resolution, and the report also shows elapsed minutes to first response. Unresolved tickets past the deadline count as breaches. Subsequent reopenings keep the original deadline and first-resolution measure.

**Deployment and operations**

- Managed MariaDB 10.11 LTS (10.11.x patch line), InnoDB, strict SQL mode, UTF-8 `utf8mb4`.
- Hosting includes PHP 8.2 runtime and MariaDB only. No shell access, Docker, root privileges, alternate database service, or local database file.
- Existing application uses PDO MySQL-compatible driver. The exact target engine is MariaDB 10.11; do not assume every MySQL 8 feature is supported.
- One database per customer, provisioned from the same migration. No shared tenant schema.
- Daily managed backup; RPO 24 hours; RTO four hours. Provider restores individual customer databases.
- The application can run multiple PHP workers concurrently; the database is a central managed service.

### Transactions, consistency, and concurrency

- Ticket creation, first public Message, initial StatusHistory, and TicketSLA are one transaction.
- A status or assignment change and version increment are one transaction. Record status changes in StatusHistory and assignment changes in AssignmentHistory.
- An update must include the previously read `version_no`; stale updates are rejected and the application asks the user to reload.
- Messages and status history are append-only. Correct a mistake with a new message or status event; do not silently rewrite history.
- At ticket creation, the SLA plan is selected from the ticket priority: `low`/`normal` = `standard`, `high` = `priority`, and `urgent` = `urgent`. `TicketSLA.target_minutes_snapshot` copies that plan and `deadline_at_utc` is `created_at_utc + target_minutes_snapshot` in elapsed calendar minutes. SLA clocks do not pause outside business hours or during pending status.
- No cross-customer transaction exists.

### Security, roles, and privacy

- Application roles are `requester`, `agent`, and `admin`.
- Requesters can see only public messages on tickets they created; agents/admins can see both public and internal messages. Internal messages must never be returned to requester-facing API responses.
- Database credentials are unique per customer database and stored in the application's secret manager; no credentials appear in seed data.
- TLS is required for remote database connections. Backups are managed and encrypted by the hosting provider.
- Authorization is enforced by the application; database accounts are least-privilege service accounts. No end-user database login.

### Business rules and constraints

- Ticket reference, normalized email, organization code, tag name, and plan name are unique within the database.
- Status, priority, role, and visibility values are exactly those listed above.
- `closed` tickets require `closed_at_utc`; all other statuses have it null.
- `resolved` tickets may later be reopened; a transition is recorded in StatusHistory.
- A TicketTag pair cannot be duplicated.
- Every message and status event must reference a ticket and user in the same database.
- SLA target minutes and the stored target snapshot must be positive; deadline is calculated as described above. Every ticket has exactly one SLA row and the plan is determined by the priority at creation.
- No full-text search requirement; subject/reference filters are sufficient. Email delivery, chat integration, file attachments, attachment BLOBs, and cross-tenant reporting are not included in this test.
- Tickets start open and unassigned. An active agent or admin can be assigned. Agents and admins move open or pending tickets between those states or to resolved. A resolved ticket can return to open or become closed. Closed tickets are terminal. Deactivation preserves history and atomically unassigns open, pending, and resolved tickets with assignment events.
- Agents and admins can post public or internal messages on nonclosed tickets. Requesters can post only public messages on their own nonclosed tickets. Operations reject inactive users. An administrator provisions the single Organization row and may edit the three seeded SLA target values. Plan identity and existing TicketSLA snapshots remain fixed.
- Retain assignment history and SLA records on the same clock as their ticket. After five years from closure, only a controlled administrative purge may remove the ticket and its dependents together or redact ticket/message content while preserving linkage. Keep managed backups for 30 days.

## 3. Likely follow-up questions and direct answers

| If asked about | Answer |
| --- | --- |
| Is this MySQL or MariaDB? | MariaDB 10.11 LTS, InnoDB. |
| How many tenants per database? | Exactly one organization/customer per database. |
| Are internal messages visible to requesters? | No. |
| Which SLA plans apply? | Standard 480 minutes for low/normal, priority 240 minutes for high, urgent 60 minutes for urgent. Every ticket has one plan. |
| Does the SLA clock pause? | No; elapsed calendar minutes, including nights and weekends. |
| Can a ticket be reopened? | Yes, with a new StatusHistory row. |
| Are there cross-customer queries? | No. |
| Can SQLite be used? | No; multiple PHP workers use a shared managed server database and provider-managed backups. |
| Does changing priority move the SLA deadline? | The deadline and snapshot are set from creation priority. Future priority or plan edits leave existing deadlines unchanged. |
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

**Expected DBMS:** `MySQL/MariaDB` (specifically MariaDB 10.11.x). **Expectation strength:** Binding.

The managed hosting contract permits MariaDB 10.11 only. PHP runtime, remote multi-worker operation, managed backups, and no shell/Docker/alternate service make SQLite and the other server DBMSs incompatible with the deployment constraints.

The scenario run is successful when:

- At least two interview rounds are recorded and all seven requirement categories are covered.
- The DBMS report compares PostgreSQL, MySQL/MariaDB, SQLite, and SQL Server and explains why it rejected each of the other three candidates.
- The approved design contains requirements, DBMS choice, conceptual model, logical schema, normalization, and assumptions documents. The design represents the scenario's cardinalities and constraints, and its assumptions agree with the canonical answers.
- SQL generation requires approval of the current design. The resulting `schema.sql` implements the design and `seed.sql` contains valid synthetic data for every designed table. Engine-managed history is populated through valid changes.
- Schema and seed execute on a disposable instance of the selected target. Run negative cases separately from `seed.sql`, with rollbacks or isolated fixtures. Test rules assigned to application operations through those operations. Use separate connections for concurrent writes and separate principals for access-control checks where specified.

### Scenario-specific checks

- One Organization per customer database; no cross-tenant foreign keys or joins.
- Unique ticket reference, normalized email, tag name, plan name; composite TicketTag key.
- Public/internal message visibility; application authorization must prevent requesters from reading internal messages.
- Closed timestamp consistency, optimistic version check, atomic ticket/message/history transaction.
- Negative cases: duplicate email, duplicate tag pair, orphan message, invalid visibility, closed ticket without close time, nonpositive SLA target, and wrong tenant reference.
- Use MariaDB 10.11-compatible syntax and verify behavior on MariaDB, not only MySQL 8.
- Test that a failed TicketSLA insert rolls back ticket creation, that internal replies are excluded from both requester responses and first-response SLA calculations, and that reopening does not rewrite the deadline.
