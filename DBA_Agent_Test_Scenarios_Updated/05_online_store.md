# Test Scenario 05: Established online store modernization

Use this scenario to exercise the DBA Agent from intake through SQL generation. Start with the opening description in Section 1. Answer the agent's dynamically worded questions using Sections 2 and 3. Section 5 is the evaluator's answer key.

## 1. Opening description

Copy this text into the `new` command:

> A mid-sized online retailer is replacing its legacy catalog and order module without replacing its production database infrastructure. Its PHP storefront, warehouse integration, and reporting services already use a managed database cluster. The new schema must support checkout, inventory reservations, payments, shipments, returns, and order reporting while fitting the existing operational environment.

PowerShell example:

```powershell
.\.venv\Scripts\python.exe -m dba_agent.cli new "A mid-sized online retailer is replacing its legacy catalog and order module without replacing its production database infrastructure. Its PHP storefront, warehouse integration, and reporting services already use a managed database cluster. The new schema must support checkout, inventory reservations, payments, shipments, returns, and order reporting while fitting the existing operational environment."
```

Save the session UUID printed by the command and assign it to `$sessionId` for the commands in Section 4.

## 2. Canonical answers by interview category

Use these facts as the source of truth. If a question spans categories, use the relevant facts from each category.

### Entities and attributes

IDs are BIGINT generated keys. Timestamps are UTC. The store sells in USD only. Money uses DECIMAL(12,2), never floating point. Generated IDs are immutable. Fields are required unless marked optional or nullable. Enumerated fields accept exactly the listed values. Required names and codes must be nonempty after trimming.

- **Product:** `product_id` PK; `sku` VARCHAR(64) required and unique; `title` VARCHAR(200) required; `description` TEXT nullable; `active` BOOLEAN required; `created_at_utc` required.
- **Variant:** `variant_id` PK; `product_id` FK required; `variant_sku` VARCHAR(64) required and globally unique; `attributes` JSON required; `list_price` DECIMAL(12,2) required and \>= 0; `active` BOOLEAN required.
- **Warehouse:** `warehouse_id` PK; `warehouse_code` VARCHAR(20) required and unique; `name` VARCHAR(120) required; `active` BOOLEAN required.
- **Inventory:** composite PK `(warehouse_id, variant_id)`; both FKs required; `on_hand` INTEGER required and \>= 0; `reserved` INTEGER required and \>= 0; CHECK `reserved <= on_hand`. Available quantity is `on_hand - reserved`.
- **Customer:** `customer_id` PK; `email_normalized` VARCHAR(254) required and unique; `display_name` VARCHAR(120) required; `phone` VARCHAR(30) nullable; `created_at_utc` required. Email is trimmed and lowercased before storage.
- **SalesOrder:** `order_id` PK; `order_number` VARCHAR(32) required and unique; `customer_id` FK required; `status` in `pending_payment`, `paid`, `partially_shipped`, `shipped`, `partially_returned`, `returned`, `cancelled`; `created_at_utc` required; `currency` CHAR(3) required and always `USD`; `order_total` DECIMAL(12,2) required and \>= 0. `order_total` equals the sum of its OrderLine quantity × unit price; tax, shipping, and discount are out of scope.
- **OrderLine:** `order_line_id` PK; `order_id` FK required; `variant_id` FK required; `warehouse_id` FK required; `line_number` SMALLINT required and positive; `quantity` INTEGER required and \> 0; `unit_price` DECIMAL(12,2) required and \>= 0; unique `(order_id, line_number)` and unique `(order_line_id, order_id)` for composite references. Composite FK `(warehouse_id, variant_id)` references Inventory. One line is fulfilled from one warehouse; if the same variant is sourced from two warehouses, create two order lines. Unit price is a historical snapshot and does not change when catalog prices change.
- **Payment:** `payment_id` PK; `order_id` FK required; `provider_transaction_reference` VARCHAR(100) required and unique; `idempotency_key` VARCHAR(100) required and unique; `amount` DECIMAL(12,2) required and \> 0; `status` in `authorized`, `captured`, `failed`, `void`; `created_at_utc` required.
- **Shipment:** `shipment_id` PK; `order_id` FK required; `tracking_reference` VARCHAR(100) required and unique; every shipment is a carrier shipment and must have a tracking reference and a required warehouse FK; `status` in `prepared`, `dispatched`, `delivered`, `lost`, `cancelled`; `dispatched_at_utc` nullable; `delivered_at_utc` nullable; unique `(shipment_id, order_id)` for composite references.
- **ShipmentLine:** composite PK `(shipment_id, order_line_id)`; also stores required `order_id`; composite FK `(shipment_id, order_id)` to Shipment and `(order_line_id, order_id)` to OrderLine; `quantity_shipped` INTEGER required and \> 0. Quantity across non-cancelled ShipmentLines for an OrderLine cannot exceed its ordered quantity.
- **ReturnRecord:** `return_id` PK; composite FK `(shipment_id, order_line_id)` to ShipmentLine required; `quantity` INTEGER required and \> 0; `reason` in `damaged`, `unwanted`, `wrong_item`, `other`; `status` in `requested`, `approved`, `received`, `rejected`; `restockable` BOOLEAN required; `created_at_utc` required. Cumulative accepted return quantity cannot exceed the quantity shipped on that ShipmentLine.
- Store any number of `ProductImage` and `ShipmentDocument` rows, each with a generated ID, required parent FK, object key up to 1024 characters, and UTC created timestamp. The key is unique per parent and never contains a credential or signed URL. Record `captured_at_utc` on successful payments and `received_at_utc` on received returns.

### Relationships and cardinalities

- Product has many Variants; each Variant belongs to one Product.
- Warehouse and Variant have a many-to-many inventory relationship through Inventory.
- Customer has many SalesOrders; each order has one Customer.
- SalesOrder has one or more OrderLines and zero or more Payment attempts and Shipments.
- A Shipment belongs to one warehouse and has one or more ShipmentLines from that warehouse; a ShipmentLine belongs to one OrderLine and one Shipment.
- A ReturnRecord refers to one ShipmentLine; a ShipmentLine may have multiple partial ReturnRecords. The Shipment and OrderLine in a ShipmentLine must belong to the same SalesOrder.
- Referenced catalog, order, payment, and shipment records are not hard-deleted. Deactivate catalog rows instead.
- All foreign-key deletion behavior is RESTRICT for transactional history.

### Data volume and growth

- 150,000 Products, 500,000 Variants, 12 Warehouses, 1 million Customers, and 3 million existing Orders.
- About 10,000 new orders/day; 15% annual growth.
- Current data size approximately 200 GB; retain order/payment/return history for seven years.
- Product descriptions and operational records are in the database. Product images and shipment documents are stored in object storage; store object keys rather than file contents.

### Workload, reads, writes, and reports

- Up to 1,000 concurrent web requests during promotions; connection pool about 100; dozens of concurrent writers.
- Approximately 80% reads and 20% writes.
- The managed cluster has two read replicas. Catalog and reporting reads use those replicas; checkout, payment confirmation, and inventory reservation always read and write against the primary.
- Reports: daily orders, revenue, stock by warehouse, unshipped orders, returns, and payment reconciliation.
- Target checkout transaction time is under 300 ms at normal load; validate by benchmark after deployment, not as an assumed result.

**Deployment and operations**

- Required target: MySQL Community/Enterprise 8.0.36 or later in the 8.0 line, InnoDB, strict SQL mode, GTID-based replication.
- The existing managed cluster, backup/restore, monitoring, support contract, and warehouse integration all depend on MySQL 8.0. No engine migration is approved or funded.
- PHP uses PDO MySQL. The application connects through the existing connection pool.
- Managed primary plus read replicas. RPO is five minutes; RTO is 30 minutes.
- MariaDB is not assumed to be a drop-in replacement; the deployed platform is specifically MySQL 8.0.

### Transactions, consistency, and concurrency

- Checkout creates the SalesOrder and OrderLines and reserves inventory atomically.
- For every Inventory row, `reserved` must never exceed `on_hand`. Reservation uses a locking read or atomic conditional update so two checkouts cannot oversell the same stock.
- On shipment, `on_hand` and `reserved` are both decremented by the shipped quantity in one transaction. Order cancellation releases `reserved`.
- Payment callbacks are idempotent using unique provider transaction reference and idempotency key. The sum of captured payments cannot exceed `SalesOrder.order_total`; enforce transactionally.
- A failed payment does not mark the order paid.
- `SalesOrder.order_total` is recalculated from order lines in the same transaction that changes the lines.
- Total shipped quantity cannot exceed ordered quantity. Cumulative accepted returns cannot exceed the quantity shipped on their ShipmentLine; both checks are transactional.
- When a received return is marked restockable, the corresponding Inventory.on_hand is incremented atomically; non-restockable returns do not increase stock.
- Deadlocks are retried with bounded backoff. A failed checkout leaves no partial order or reservation.
- Lock the order and affected inventory rows in a consistent order. Only `pending_payment` orders may change lines, and only before any captured payment. Reserve or release the corresponding stock delta with the line changes. Positive-total orders become paid when the captured total exactly equals the order total. A zero-total order becomes paid at checkout with no Payment row.
- Prepared shipments reserve their quantities against order lines but do not modify inventory. Dispatch decrements stock and reservations, once per shipment, and advances the order to partially shipped or shipped based on dispatched units. Only prepared shipments can be cancelled, releasing shipment-line capacity. An order can be cancelled only while pending, with no captured payments and no shipments. Capture and cancellation use the same order lock. An unexpected provider capture after cancellation or beyond the unpaid amount is handled by external reconciliation. The local Payment row is not promoted to `captured` in that case. Release all of its outstanding reservations in the same commit.
- Return requests can be opened only for delivered shipments on fully shipped orders. Approve or reject a requested return, and then receive an approved return once. Approved and received rows jointly count against the ceiling. Receipt sets the final restockability decision and updates inventory only on the first successful transition to received. Replays use the same return ID and cannot restock twice.

### Security, roles, and privacy

- Separate service accounts: storefront read/write, warehouse integration read/write only to required tables, reporting read-only, and DBA administrator.
- TLS for connections; encrypted backups; sensitive admin changes audited.
- No payment-card number, CVV, bank password, or raw payment credentials are stored. The payment provider handles card data.
- Customer email and phone are personal data; access is limited to authorized application roles.

### Business rules and constraints

- Product SKU, variant SKU, warehouse code, normalized customer email, order number, provider transaction reference, idempotency key, and tracking reference are unique.
- Quantities are positive; inventory amounts are nonnegative; reserved never exceeds on-hand.
- Order-line prices and payment amounts use exact DECIMAL values in USD.
- Payment references are idempotent; captured payments cannot exceed order total; shipment quantities cannot exceed ordered quantities; returns cannot exceed shipped quantities.
- Valid status and reason values are exactly those listed above. `partially_returned` means a fully shipped order has some but not all shipped units physically received back. `returned` means all units of a fully shipped order have been received back. A ReturnRecord in `received` state with `restockable=true` increases inventory; all other return states leave inventory unchanged. Shipment status goes from prepared to dispatched or cancelled, then from dispatched to delivered or lost. Dispatch time is present in dispatched, delivered, and lost states. A delivery time exists only for delivered shipments and is at or after dispatch. Only paid or partially shipped orders may dispatch.
- Tax, shipping-price calculation, discount campaigns, multi-currency, gift cards, payment refunds, and card storage are out of scope for this schema test. Return merchandise is tracked, but refund settlement is handled by the external payment provider and is not modeled here.
- Advanced full-text search is handled by an external search service; database search uses ordinary indexed filters.
- Use UTC dates for reports. Revenue is gross capture total by `captured_at_utc`; return reports use receipt time. Unshipped orders are paid or partially shipped orders with outstanding dispatch quantities. Checkout holds the primary as source of truth for stock and price. Product and variant SKU uniqueness is enforced independently.
- Close the order for retention when it is cancelled, or on its last shipment/return event once outbound shipment and return processing have finished. Retain all related history for seven years from that event. Managed backups are encrypted and retained for 35 days. Pending-payment timeout automation and financial refunds are outside this scenario.

## 3. Likely follow-up questions and direct answers

| If asked about | Answer |
| --- | --- |
| Which exact engine? | MySQL 8.0.36 or a later compatible 8.0 patch; InnoDB and strict SQL mode. |
| Can reporting use replicas? | Yes. Checkout and inventory reservation must use the primary. |
| What currency? | USD only; exact DECIMAL(12,2). |
| Can reserved exceed on-hand? | Never. |
| Are payment card details stored? | No. |
| Is MariaDB acceptable? | No. The managed platform and integration are specifically MySQL 8.0. |
| Are tax, shipping, discounts, or multi-currency included? | No, all are out of scope. |
| When do shipments and returns change stock? | Dispatch decrements on-hand and reserved stock. Receiving an approved, restockable return increments on-hand once. |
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

**Expected DBMS:** `MySQL/MariaDB` (the specific target is MySQL 8.0.36+). **Expectation strength:** Binding.

The existing managed MySQL 8 cluster, InnoDB, GTID replication, PHP PDO MySQL integration, warehouse integration, and no-migration policy are binding deployment constraints. The agent must not describe MySQL and MariaDB as identical.

The scenario run is successful when:

- At least two interview rounds are recorded and all seven requirement categories are covered.
- The DBMS report compares PostgreSQL, MySQL/MariaDB, SQLite, and SQL Server and explains why it rejected each of the other three candidates.
- The approved design contains requirements, DBMS choice, conceptual model, logical schema, normalization, and assumptions documents. The design represents the scenario's cardinalities and constraints, and its assumptions agree with the canonical answers.
- SQL generation requires approval of the current design. The resulting `schema.sql` implements the design and `seed.sql` contains valid synthetic data for every designed table. Engine-managed history is populated through valid changes.
- Schema and seed execute on a disposable instance of the selected target. Run negative cases separately from `seed.sql`, with rollbacks or isolated fixtures. Test rules assigned to application operations through those operations. Use separate connections for concurrent writes and separate principals for access-control checks where specified.

### Scenario-specific checks

- Inventory composite key `(warehouse_id, variant_id)` and `reserved <= on_hand`.
- Transactionally safe reservation, shipment decrement, cancellation release, and return-quantity ceiling.
- Unique payment/provider/idempotency references and exact decimal money.
- Negative cases: duplicate SKU, duplicate provider reference, negative quantity/amount, reserved \> on_hand, orphan OrderLine, ShipmentLine linking different orders, invalid status, shipment quantity above ordered quantity, approved return quantity above shipped quantity, and captured payments above order total.
- SQL must be MySQL 8 syntax; CHECK constraints must be enforced by the selected MySQL release. Do not use PostgreSQL-only syntax.
- Test a zero-total order without a payment, two concurrent purchases of the last unit, and replayed dispatch or return receipt. Include a split shipment and verify its order changes state only when the corresponding quantity threshold is reached.
