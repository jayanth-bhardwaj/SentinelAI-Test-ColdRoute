# ColdRoute

**Real Project 3 of 3 | Distributed cold-chain monitoring | Developer blueprint v1.0**

This is a proposed private staging application. The software and acceptance results are future work. Only the SentinelAI interface is checked against the existing code. All numeric operating limits are proposed engineering fixtures, never food or medical safety advice.

## 01 / The assignment

Build a dispatch tool for a company that moves refrigerated goods. A dispatcher should be able to answer three questions for any shipment. Is it reporting? Did it exceed its agreed range? Who handled the exception?

### A five-minute demonstration
1. Schedule a run from North Dock to River Depot. Assign vehicle V07, start its device and dispatch it. Show a live reading and its age on the operations board.
2. Disconnect the device uploader for two minutes. Its local recorder keeps collecting. The board flags lost contact and preserves the last known temperature with its timestamp.
3. Restore the connection. The device sends its backlog, including three high readings. Stop a worker after its database commit and before it confirms the message. Restart it.
4. Show one temperature incident, its original start time, one alert job and the successful replay. Acknowledge it, record a recovery and finish the trip with an audit trail.

### Where to look
| Sections | Decision or task |
| --- | --- |
| 02 to 05 | Scope, user permissions, dispatch screens and system design |
| 06 to 09 | Device behavior, ordering, temperature rules and incident ownership |
| 10 to 14 | Storage, HTTP interfaces, message delivery and crash recovery |
| 15 to 19 | Notification jobs, security, SentinelAI setup and evidence |
| 20 to 23 | Repository, deployment, implementation milestones and CI |
| 24 to 27 | Acceptance cases, failure drills, load, stability and handoff |

> Working boundary • Keep this in a separate repository. Run on private staging with fictional routes and a test mailbox. No physical sensor, live vehicle, payment, cloud subscription or AI model is required.

## 02 / What the third project proves

Project 1 follows purchases. Project 2 follows support tickets across companies. ColdRoute follows one measured event across several processes, including a machine that can be offline.

| Question | Proof the developer must produce |
| --- | --- |
| Was a sample lost? | Compare device sequence numbers with committed server rows. List every gap. A green API response alone cannot prove processing. |
| Did it run twice? | Deliver the same message twice. Compare the inbox, incident history and notification keys. A delivery count may increase while business effects stay unchanged. |
| Can the team locate a slowdown? | Stop processing, keep intake running, then compare queue depth, oldest work age and the worker log on the same time axis. |
| Can the driver keep working? | Disconnect the uploader, persist samples to disk, restart the device process and drain them in their original sequence. |
| Can monitoring fail independently? | Pause SentinelAI export for ten minutes. Dispatch and alerts must continue. Reconcile the retained events after recovery. |
| Can a supervisor trust the history? | Every range change, assignment, acknowledgement, exception and closure has an actor, timestamp and version. |

### A complete first release
- One organization operates three depots. A device records air temperature in a single vehicle compartment. One active trip owns that device at a time.
- The system supports human dispatch, unattended data collection, review of shipment history, escalation, audit export and a real operator interface.
- Retain manual creation of trips, devices and users after the demo seed is removed. The test script uses the same API as the product.

> Scope limit • Leave GPS maps, firmware updates, public customer tracking, refrigerated unit control, regulatory certification and production hosting for a separate decision. Never infer that cargo is safe from a demo threshold.

## 03 / Accounts, roles and seeded data

Use named accounts and explicit depot access. The server derives the depot from the stored trip. A client cannot grant itself access by changing a URL or a request field.

| Identity | Allowed operations | Enforced restriction |
| --- | --- | --- |
| Dispatcher | Plan trips, assign available vehicles, start and finish trips, acknowledge exceptions. | Only trips originating at assigned depots. Cannot edit temperature history. |
| Supervisor | All dispatcher actions, resolve recovered incidents, review missing data, export a trip report. | A reason is required for closure or a data exception. |
| Fleet admin | Enroll devices, rotate credentials, disable units, manage accounts and depot memberships. | Requires a separate operational role to view trips or close an incident. |
| Auditor | Read authorized trip history, audit records and redacted reports. | Every mutation returns 403. No credentials or private operator notes in exports. |
| Device | Submit a reading for its assigned run. Read its active assignment and last receipt. | No browser session. No permission to enumerate users, routes or other devices. |

### Repeatable staging fixture
1. Create North Dock, River Depot and Hill Yard. Create N1 and N2 as different North dispatchers, S1 as North supervisor, R1 as River dispatcher, A1 as fleet admin and Q1 as North auditor.
2. Create twelve vehicles V01 through V12 with one device each. Allocate four to each depot. Put V07 at North Dock. Keep at least one device unassigned for conflict tests.
3. Seed three planned runs and one completed historical run with readings. Give only the history fixture a fixed reference. Start acceptance counts from a new run, with a new identifier.
4. Generate distinct staging passwords and device secrets locally. Seed twice and compare row counts. Refuse seeding outside the named staging database.

> Permission check • A River dispatcher guessing a North trip ID gets 404 and no identifying details. An authorized North auditor attempting to change that same trip gets 403. Test both cases.

## 04 / The dispatch console

The default screen should tell the dispatcher which trip needs attention and why. Keep temperature, contact status and unresolved incidents visible as separate facts.

~~~text
NORTH DOCK  |  Fleet                                    Updated 09:12:40 UTC
Run      Vehicle   Last sample      Contact       Temperature     Action
CR-104   V07       2m 10s ago       Offline       9.4 C (old)     Review
CR-105   V03       8s ago           Online        4.8 C           Details
~~~

| Screen | Required controls and behavior |
| --- | --- |
| Fleet board | Filter by origin, contact and incident state. Sort oldest unanswered alarm first. Show last successful refresh. Preserve values during network loss with a stale banner. |
| Trip planner | Origin, destination, vehicle, departure and range. Show assignment conflicts inline. Freeze policy at dispatch. |
| Trip detail | Plot observed time against temperature with a shaded range, visible gaps and a table alternative. Show arrival time, sequence and delayed flag in the detail panel. |
| Incident detail | Timeline, affected samples, current evidence, acknowledgement owner, escalation state, recovery and closure reason. Show a conflict if another user already acted. |
| Administration | Invite local accounts, grant depot access, pair or disable a device, show last contact and rotate a key with one-time display. |
| Audit and reports | Filter by trip and date, export redacted CSV and show explicit gaps, delayed readings and any unresolved incident. |

> Interface test • At 390 px use stacked trip rows with labeled actions. At 1280 px use the table. Support keyboard focus, text status alongside color, UTC on export and local time with zone in the UI. Cover empty, loading, denied and disconnected states.

## 05 / System design and trust boundaries

One repository produces separately restartable processes. PostgreSQL stores the accepted facts. RabbitMQ delivers work to a replica that can process it. The web console reads the committed result.

~~~mermaid
flowchart LR
  E[Edge recorder + SQLite] -->|HTTPS| A[Gateway + API]
  B[Dispatcher browser] -->|HTTPS| A
  A --> P[(PostgreSQL)]
  P --> R[Outbox relay]
  R --> Q[RabbitMQ]
  Q --> W[Rules workers x2]
  W --> P
  P --> N[Notifier]
  N --> M[Mailpit]
  P --> S[Telemetry sender]
  S --> O[SentinelAI]
~~~

### Recommended implementation
| Component | Proposed choice and responsibility |
| --- | --- |
| Browser and gateway | React, TypeScript, Vite and Caddy. Serve the compiled UI and proxy the same origin to FastAPI. Poll every 10 seconds while visible. |
| API and workers | Python 3.12, FastAPI, Pydantic 2, SQLAlchemy 2, Alembic and an AMQP client with publisher confirms. Share domain code, separate process entry points. |
| Data plane | PostgreSQL 17, RabbitMQ 4 with persistent storage, SQLite at the edge. Use one durable queue and two competing consumers initially. |
| Operations | A scheduler checks gaps and contact. A notifier sends test mail. A separate sender exports safe observations. Mailpit captures staging messages. |

> Failure boundary • Intake commits even when the broker is unavailable. No network call runs inside the acceptance transaction. A single broker and database on one Docker host demonstrate recovery from restarts. Host-level high availability remains unverified.

## 06 / Trips, devices and the offline buffer

A trip is a single journey with one immutable device assignment after departure. A new trip gets a fresh sequence starting at 1. Keep the trip ID alongside every sequence number.

~~~mermaid
flowchart LR
  P[Planned] -->|dispatch| A[Active]
  A -->|seal final sequence| F[Finishing]
  F -->|all checks pass| C[Completed]
  P -->|reason| X[Cancelled]
~~~

### Trip transition rules
- Dispatch locks the device and vehicle, checks active assignments and snapshots the range and sample interval. Set started_at using the database clock. Refuse disabled devices and duplicate assignments.
- On arrival the edge stops collection and stores its final sequence locally. A finish request records that number. While finishing, accept remaining samples through that number. Reject a smaller final number than any stored sample.
- Complete only when the cursor reaches final_seq, no unreviewed gap remains and all incidents are closed. A supervisor may close an incomplete run as an exception with a reason and explicit missing ranges. Preserve an incomplete flag on the report.
- Disable an active device only with admin confirmation and audit. This blocks future intake and opens a contact issue. Recover the same identity or close the incomplete run before reassignment.

### What the device actually runs
1. Every 10 seconds write sequence, observation time, integer temperature, payload digest and upload status in one SQLite transaction. Persist the next sequence in that transaction. Use a volume, WAL and durable synchronization.
2. Send the oldest pending sample first. Keep its original body and ID across retries. After a matching accepted or duplicate receipt, mark it uploaded. Retain receipts for at least 48 hours.
3. On timeout or 503 retry with jitter from 1 to 60 seconds. Respect 429 delays. On 401 or 403 pause that device. On invalid data quarantine the record locally and expose a gap for review.

> Buffer limit • At 10 seconds per sample, one device records 8,640 readings per day. Reserve at least 20,000 pending slots per device. Warn at 80%. At capacity stop recording visibly and count missed intervals. Never overwrite unsent data.

## 07 / Reading order and missing data

Keep observed_at, received_at and processed_at separately. A reading taken at 09:00 and uploaded at 09:04 must appear at 09:00 on the chart. Its four-minute delay must remain visible.

| Situation | Decision |
| --- | --- |
| First arrival | Require a positive 64-bit sequence, UTC time and integer temp_mc in the fixture range -50000 to 80000. Reject timestamps over 60 seconds ahead of database time or before dispatch. |
| Repeated sequence | Compare a canonical digest of version, trip, device, sequence, normalized time and temperature. Same content returns the original receipt. Different content returns 409 and a conflict audit. |
| Out of order | Store the sample and mark its processing work ready when consumed. Lock the trip cursor. Advance only through consecutive ready readings, in sequence order. |
| Gap persists | If a higher ready row waits over 60 seconds, open one gap review for the current missing run. Request retransmission. Keep contact monitoring independent of this wait. |
| Missing row arrives | Drain the now-contiguous prefix, capped at 100 samples per transaction. Schedule a unique continuation if more are ready. Close the gap review automatically when filled. |
| Lost permanently | A supervisor may record an explicit skip of the missing prefix after reconciliation. Reset temperature streaks and advance past the approved interval. Never count skipped readings as normal. |
| Arrives after skip | Retain as late evidence, flag the report for review and record an audit entry. Do not rewrite the original incident timeline. Exact duplicates remain safe. |

### Three different clocks
- Use server time for contact age and escalation deadlines. Use device observation time for the chart and the initial breach time. Use a monotonic process clock for elapsed latency.
- Update last_contact on authenticated, valid uploads. Keep the newest observed time as a maximum. A device can be online while draining stale samples. Label a feed stale after 30 seconds without a fresh observation.
- If observation time moves backwards in sequence order or jumps by more than 20 seconds, record a discontinuity and reset both streaks before evaluating that reading.

> Visibility rule • Show the newest accepted sample and the evaluated-through sequence separately. When they differ, mark the evaluation as pending. An unresolved gap must never be displayed as a clean trip.

## 08 / Temperature rules by example

For the staging scenario only, classify a sample from 2.0 to 8.0 degrees Celsius inclusive as in range. Store thousandths of a degree as integers. A reading of 8.001 is above the limit.

### Worked example for CR-104
| Sequence | Observed UTC | Value | Outcome after processing |
| --- | --- | --- | --- |
| 41 | 09:00:00 | 5.2 C | Normal. No open temperature incident. |
| 42 | 09:00:10 | 8.0 C | Upper boundary is in range. |
| 43 | 09:00:20 | 8.4 C | High streak 1. Remember sequence 43. |
| 44 | 09:00:30 | 9.1 C | High streak 2. No notification yet. |
| 45 | 09:00:40 | 9.4 C | High streak 3. Open one incident starting at 43 and enqueue one alert. |
| 46 | 09:00:50 | 9.2 C | Update peak and latest evidence. Keep one incident. |
| 47 | 09:01:00 | 7.5 C | Recovery streak 1. Acknowledgement is independent. |
| 48 | 09:01:10 | 6.9 C | Recovery streak 2. Set recovered_at from sequence 48. Supervisor review is now possible. |

### Implementation rules
1. One qualifying streak needs three consecutive high readings or three consecutive low readings. Switching sides restarts the streak at one. A valid in-range value clears both breach streaks.
2. Keep at most one unresolved temperature incident per trip. While it is active, extend its history for additional abnormal samples. Record a direction change without creating an extra initial alert.
3. Two consecutive in-range samples mark recovery. Any abnormal reading before closure removes recovery and appends an event. After closure, a fresh three-sample breach can open another incident.
4. For an offline batch already recovered when processed, preserve the incident, recovery and one delayed-history notification. Show both occurrence and detection time. Do not present it as a current temperature alarm.

> Deterministic check • Deliver 45 before 44, then deliver 44 twice. The final state must match the ordered example. Start at 43, detect on 45, recover on 48 and record eight unique readings from 41 through 48.

## 09 / Incident ownership and escalation

An acknowledgement means a person has taken responsibility. Recovery means the underlying condition has cleared. Closing an incident requires both facts and a recorded decision.

~~~mermaid
flowchart LR
  O[Open] -->|claim| A[Acknowledged]
  A -->|condition cleared| R[Ready to close]
  R -->|supervisor| C[Closed]
  O -->|unanswered| E[Escalate once]
~~~

| Trigger | Required behavior |
| --- | --- |
| Contact loss | Every 10 seconds compare database time with the last valid upload or dispatch. At age 60 seconds or greater open one contact incident. Recover on the next valid upload. |
| No acknowledgement | When an active incident is 120 seconds old by server detection time, lock and recheck it. Insert one escalation job for a supervisor if still unanswered and unrecovered. |
| Two dispatchers claim | Both present version 1. One atomic update assigns the owner and advances to version 2. The other receives 412 and reloads. |
| Recovery arrives first | Store recovered_at even if no one has acknowledged. Keep the item in review. A later acknowledgement makes it ready to close. |
| Supervisor closes | Require a current version, owner, recovery evidence and a 10 to 500 character reason. If a breach recurs first, reject closure and refresh the detail screen. |

### Separate facts in storage
Keep detected_at, started_at, acknowledged_at, owner_id, recovered_at, escalated_at, closed_at and version on the incident. Derive the displayed label from these fields. Insert a history row in the same transaction as every state change.

> Timer test • Use a controllable database time provider in tests. Check 59 and 60 seconds for loss of contact, then 119 and 120 seconds for escalation. Repeating a scheduler pass creates no extra job.

## 10 / Data model and invariants

Use PostgreSQL as the permanent record. A primary key identifies one row. A foreign key forces a link to an existing parent. A unique constraint is the last defense when two processes race.

~~~mermaid
flowchart LR
  D[Depots] --> T[Trips]
  V[Vehicles] --> T
  E[Devices] --> T
  T --> R[Readings]
  T --> C[Rule cursor]
  T --> I[Incidents]
  I --> H[History]
  I --> N[Notification jobs]
~~~

| Table group | Minimum columns and rules |
| --- | --- |
| users, depots, memberships | UUID identifiers, active flags, unique normalized login and depot code. Membership key on user, depot and role. Keep fleet administration separately scoped. |
| vehicles, devices | Unique fleet tag and device reference. Device has vehicle_id, credential_digest, key_version, disabled_at and last_contact. Prevent multiple active devices per vehicle. |
| trips | UUID, reference, origin, destination, vehicle, device, state, range_mc bounds, started_at, final_seq, incomplete, version. Partial unique indexes on vehicle and device for active or finishing runs. |
| readings | UUID, trip, device, seq, temp_mc, observed_at, received_at, payload_digest, trace_id, ready_at, processed_at and disposition. Unique trip plus seq. Enforce trip and device pairing using a composite foreign key. |
| rule_cursor, gaps | One cursor per trip with through_seq, streaks, first_bad_seq and previous observed time. Gap rows store bounded sequence intervals, detection, resolution, actor and reason. |
| incidents, incident_events | Unique open pair of trip and incident kind where closed_at is null. History has incident, version, transition, evidence bounds, time and actor. Unique incident plus version. |

> Query path • Index active trips by origin and state, readings by trip and observed time, and open incidents by detection time. A trip history response must page by a stable time and ID pair.

## 11 / Durable work and consistency

An outbox is a table of work saved in the same transaction as the fact that created it. An inbox remembers which deliveries a worker has already accepted. Together they make retry safe.

| Table | Key, ownership and lifecycle |
| --- | --- |
| api_receipts | Unique actor, operation and idempotency key. Store canonical request digest, HTTP status, response reference and expiry. Retain for 48 hours. Device sample uniqueness lives for the entire trip. |
| work_outbox | message_id, reading_id, schema_version, routing_key, trace_id, attempts, due_at, lease_id, lease_until, published_at. Unique reading plus purpose. Keep confirmed work through reconciliation. |
| worker_inbox | Primary key on consumer group and message_id. Insert inside the same transaction as marking a reading ready and advancing rules. A rollback releases both. |
| notification_jobs | Unique incident, action and recipient. Store attempt, status, next_due, lease, stable message ID and last safe error code. Never store a full mail body in logs. |
| audit_events | UUID, time, actor class and reference, action, entity, before and after versions, reason code and trace. Grant insert and read only to runtime roles that need them. |
| telemetry_outbox | Unique service plus event_id, scrubbed event, due, lease, attempts, acknowledgement, hold reason and created time. Separate from business delivery. |
| sessions, invitations | Hashed opaque token, account, expiry, revocation and creation time. Invitations are single use. Never expose raw session material in list or export responses. |

### Concurrency rules
1. Acquire locks in a stable order. Lock the trip, then its cursor, then incident rows by ID. Keep network calls outside transactions. Retry serialization failures with a bounded delay and the same request identity.
2. Claim due jobs using FOR UPDATE SKIP LOCKED. Set a random lease token and a 30-second expiry, then commit. Require the matching token on completion so an expired owner cannot overwrite a new result.
3. Index due work where completion is null. Keep broker redelivery and manual replay within the inbox retention period. Retain inbox keys as long as their work can be replayed.

> Backup boundary • Back up business state, outbox, inbox and audit history together. Keep the edge receipt history for reconciliation. Never treat a copy of the broker queue as the only backup.

## 12 / Device API and receipts

Expose versioned JSON over HTTPS. Give each device a separate opaque credential. Derive its identity from the credential. Validate active assignment before accepting new data.

### POST /v1/device/readings
~~~text
Authorization: Bearer <device credential from secret storage>
Content-Type: application/json
Idempotency-Key: <trip UUID>-45

{
  "schema": 1,
  "trip_id": "72843a82-b3cb-4c48-8ac3-f7171d289e46",
  "seq": 45, "observed_at": "2026-06-01T09:00:40Z",
  "temp_mc": 9400
}
~~~

### Accepted response
~~~text
HTTP 201
{
  "receipt_id": "7030193f-7b3a-492b-8f65-eae459fc6fc2",
  "seq": 45, "status": "accepted",
  "trace_id": "5f811a9dc08e4be9aa832623348d71d2"
}
~~~

| Response | Device behavior |
| --- | --- |
| 201 or 200 | Acknowledge only a matching receipt and sequence. A duplicate returns the same receipt, trace and status duplicate. The server commits before sending either result. |
| 400, 413 or 422 | Reject malformed JSON, more than 4 KiB, extra fields, invalid time, impossible units or a bad sequence. Quarantine the item with a safe code for review. |
| 401, 403 or 404 | Stop sending with a bad credential or revoked assignment. Refresh authorized assignment details. Avoid disclosing whether a different device owns a trip. |
| 409 | Same sequence with a different body, or a trip that cannot accept new data. Preserve both the stored fact and the local conflict for review. |
| 429, timeout or 5xx | Keep the original item. Retry with the same key and a capped delay. Show pending upload count and last successful receipt. |

> Read routes • GET /v1/device/assignment returns the current trip, sample interval and policy version. GET /v1/device/trips/{id}/receipt returns the highest contiguous received sequence and missing ranges. A past identical receipt remains retrievable by its authorized device.

## 13 / Operator API and conflict handling

All paths below start with /v1. Use a browser session with a secure cookie and a CSRF token for changes. A CSRF token helps the server reject requests initiated by another site.

| Method and route | Input and successful result |
| --- | --- |
| POST /auth/login | Login and password. Return 200 with CSRF token and session cookie. Rotate the previous session. GET /me returns identity and depot roles. POST /auth/logout revokes and returns 204. |
| GET /trips | Filter origin, state or incident. Return items and next_cursor. Limit 50 by default and 100 maximum. Apply permissions before sorting and paging. |
| POST /trips | Origin, destination, vehicle, planned departure and range. Return 201 with planned trip, version and ETag. Make reference unique. |
| GET /trips/{id} | Return assignment, current observation, contact, cursor progress and open incidents. Include observed and received times even during downtime. |
| POST /trips/{id}/{action} | Allow dispatch, cancel, finish and complete. Dispatch binds the device. Finish requires final_seq. Complete requires the checks on page 06. Return 200 with a new version. |
| GET /trips/{id}/readings | Accept from, to and cursor. Return ordered points, missing intervals and next cursor. Provide /trips/{id}/report.csv to supervisors and auditors. |
| GET /incidents | Filter depot, kind, open state and owner. GET /incidents/{id} returns evidence and a paged history. POST /incidents/{id}/ack or /close returns updated state. |
| Administrative routes | POST /devices, /devices/{id}/rotate and /devices/{id}/disable. POST /users and /memberships create scoped access. POST /gaps/{id}/skip requires supervisor and reason. |

### Contract for changes
Use an Idempotency-Key for every business mutation. For existing versioned resources also require If-Match with the quoted last version. After authorization, replay an identical stored receipt before evaluating the old version. Reject changed content on the same key with 409.

> Error contract • Missing version returns 428. Stale version returns 412. A forbidden transition returns 409. Return a stable code, safe message, request_id and permitted current_version. The UI reloads the affected item before asking the user to try again.

## 14 / From acceptance to a durable result

A publisher confirmation means RabbitMQ accepted the message. A consumer acknowledgement means a worker finished the database transaction. Either response can be lost.

~~~mermaid
sequenceDiagram
  participant A as API
  participant P as PostgreSQL
  participant R as Relay
  participant B as RabbitMQ
  participant W as Worker
  A->>P: Save reading and outbox
  P-->>A: Commit then return 201
  R->>P: Lease pending row
  R->>B: Publish persistent message
  B-->>R: Confirm
  R->>P: Mark published
  B->>W: Deliver work
  W->>P: Inbox, rules and alerts
  P-->>W: Commit
  W->>B: Acknowledge
~~~

### Broker setup
Use a durable direct exchange coldroute.v1 and route reading.accepted.v1 to a durable queue rules.v1. Use persistent messages, mandatory routing, publisher confirms and manual consumer acknowledgements. Start with prefetch 10 per worker. Treat a returned unroutable message as a failed publish even if confirmed.

~~~text
{"v":1,"type":"reading.accepted","message_id":"<stable UUID>",
 "reading_id":"<stored UUID>","trace_id":"<32 lowercase hex>"}
~~~

### Crash recovery
- If the relay loses a confirmation, its lease expires and the same message_id is published again. Each worker loads the immutable row by reading_id and verifies the work mapping.
- If a worker dies before commit, the transaction rolls back and the broker redelivers. After commit, the inbox short-circuits a second delivery. A ready row waiting on a gap is durable and can be acknowledged.
- On transient failure use delayed retry queues at 5, 30 and 120 seconds. Confirm a retry copy before acknowledging the current message. After three retries route to a durable parking queue for operator review. Park invalid schema immediately.

> Recovery check • Scan for accepted readings still unready after 120 seconds. Check the inbox and parked work before republishing the original ID. Limit automatic repair attempts. Record who authorized a manual replay and why.

## 15 / Alert jobs, mail and recovery

Send staging email through Mailpit so delivery can be inspected without contacting real people. The operator console remains the primary record of an incident even if email is delayed.

### From transaction to mailbox
1. When the rules worker opens an incident, save the history and one initial job per on-duty recipient in that transaction. Use assigned staging inboxes. Treat an empty roster as a visible configuration fault.
2. The notifier leases a due job, verifies current recipient access and composes a fixed subject with a link to the private incident page. Use a stable Message-ID derived from the job UUID under coldroute.test.
3. Attempt SMTP with a five-second timeout. Mark sent after acceptance, guarded by lease ID. Retry explicit temporary failures after 10, 30, 90 and 270 seconds with small jitter. On exhaustion mark failed and surface it on the console.
4. For an ambiguous response after sending the body, mark delivery uncertain. Check Mailpit by Message-ID before a manual resend. A matching ID helps investigation. SMTP cannot guarantee exactly one delivery after every crash.
5. Before sending a delayed escalation, recheck acknowledgement and recovery. Cancel stale escalations with a reason. Keep the initial notification as a historical record when the incident has already recovered.

### What to observe
| Signal | Meaning and operator action |
| --- | --- |
| Pending age | Time since the oldest due unsent job. If it exceeds 60 seconds, inspect notifier health, mail connection and pending leases. |
| Failed or uncertain | Show a separate counter and last safe error. Record the decision to reconcile, retry or abandon. Never hide it in the sent count. |
| Contact lost | Route to dispatcher first and supervisor second. If the phone or email channel fails, the console must still show the original deadline. |
| Rules delayed | Display last evaluated sequence and age. A current device heartbeat can coexist with a stalled worker. |

> Acceptance example • Stop Mailpit before one known incident. Wait for the first failed attempt. Restore it before the next attempt. Expect one initial job, at least two attempts, one matching captured message and no second incident.

## 16 / Authentication and operational security

Keep the fleet API private. Separate people, device ingestion, broker clients and telemetry exporters. Compromise of one device should grant access only to its assigned upload stream.

| Boundary | Required implementation and test |
| --- | --- |
| Browser | Argon2id via a maintained library. Secure, HttpOnly, SameSite cookies. Validate origin and CSRF on changes. Eight-hour absolute and 30-minute idle expiry. Revoke on logout and role removal. |
| Access | Check role and depot scope on detail, list, report and mutation paths. Do not trust a hidden button. Use short-lived, single-use enrollment tokens for new staff. |
| Device | Generate random 32-byte credentials. Display once, persist only a digest server-side and compare with a supported constant-time helper. Rotate with explicit cutover. Reject the old credential and preserve the device queue. |
| Traffic | Enforce HTTPS at the gateway and server verification for outbound monitoring. Use internal-only database and broker networks. Apply bounded per-device rates and separate login throttling with 429 and retry delays. |
| Database and broker | Use separate migration, API, relay, rules, notification and exporter roles. Restrict exchange publishing and queue consumption. Grant the telemetry sender no direct trip or user table access. |
| Runtime | Run non-root, drop extra capabilities, set stop grace periods and use read-only mounts for keys. Never mount the Docker socket. Pin dependencies and scan lockfiles in CI. |
| Logs and exports | Allowlist safe fields. Exclude cookies, keys, customer data and raw payloads. Escape spreadsheet formulas in CSV text fields. Audit exports and account changes. |

### Operating checklist
- Use a separate secret per service, environment and repository. Ignore generated secrets, certificates, data volumes and test outputs. Never paste a private key into a prompt or GitHub issue.
- Limit staging access, set retention and keep encrypted backups outside the volume. Test restore into a new isolated project. Review production identity, recovery, hosting and legal requirements separately.

> Proof required • Capture the statuses for wrong depot, stale version, disabled device, expired session and missing CSRF. Show that no incident, reading or permission changed after a denied operation.

## 17 / Connect ColdRoute to SentinelAI

Create one private staging group with separately keyed services. ColdRoute decides whether a shipment has a temperature exception. SentinelAI helps the operator see where processing slowed or failed.

| Suggested service | Project kind | Send or collect |
| --- | --- | --- |
| ColdRoute API | api | Parent. Request spans for accepted uploads and operator actions. Use fixed route templates. |
| Relay | logs | Publish confirmations, unroutable work and retry codes. |
| Rules | logs | Rule decisions, gaps, redelivery and processing failures. |
| Notifications | logs | Sent, delayed, failed or uncertain test mail. |
| Access | logs | Structured security events with opaque actor aliases. |
| Ready messages | other | One numeric gauge of ready messages in rules.v1. Read with a scoped broker monitoring account. |
| Oldest work | other | Seconds since the oldest accepted, unprocessed reading. Use zero when empty. |
| Missing contact | other | Number of active trips past the contact threshold. |
| Pending export | other | Unacknowledged telemetry count before this sample. Track held rows separately in the local status view. |
| Staging database | server | PostgreSQL collector. Bind provider pgsql and target coldroute_db before sending the matching report. |

### Provisioning sequence
1. With an authenticated SentinelAI owner session, create the parent first and the nine children through POST /api/discovery/setup. Set metric_name and units clearly. Use a single fresh staging group per independent trial.
2. Issue a key for each service through POST /api/projects/{pid}/key. Mount each only in its exporter or collector. Configure the database alias exactly. A mismatched database report may return 409.
3. Start small. Send one known event, verify the service and timestamp, then enable the remaining feeds. Store the mapping by service name and ID. Revoke temporary keys after verification.

> Source check • SentinelAI d5b81e7, backend/discovery.py, backend/projects.py and backend/main.py. The setup contract permits 1 to 12 services per request, subject to account limits. The service names and metric choices above are proposals.

## 18 / Wire format and trace example

Send each example separately with the matching service key. Use HTTPS POST /api/ingest, Content-Type application/json, a known Content-Length and Authorization Bearer followed by that service key.

### API request and worker decision
~~~json
{"events":[{"kind":"request","event_id":"req-45","timestamp":1780304440,
 "trace_id":"5f811a9dc08e4be9aa832623348d71d2","span_id":"a45",
 "method":"POST","route":"/v1/device/readings","status":201,
 "latency_ms":24.6}]}
~~~
~~~json
{"events":[{"kind":"log","event_id":"rule-45","timestamp":1780304441,
 "trace_id":"5f811a9dc08e4be9aa832623348d71d2",
 "level":"warning","category":"availability","code":"temp_high_open"}]}
~~~

### Oldest work and an access denial
~~~json
{"events":[{"kind":"metric","event_id":"age-001","timestamp":1780304442,
 "value":37}]}
~~~
~~~json
{"events":[{"kind":"security","event_id":"sec-001","timestamp":1780304443,
 "event":"access_denied","actor":"op_c42","zone":"fleet_console"}]}
~~~

### Sender rules
- Generate a globally unique event_id per observation. Keep it unchanged on retry. Use UTC Unix seconds for timestamp. Replace the fixed example times and IDs for live trials. Keep trace_id lowercase and free of customer data.
- Start with one event per packet. Batch only within a single service, at most 30 unique IDs and 16,384 encoded bytes including the wrapper. Refuse redirects. Do not forward arbitrary log strings, headers, device IDs or trip references.
- Accept a successful response only when nonnegative integer accepted plus duplicates equals the sent count. The same single event sent twice should yield 1 accepted, then 1 duplicate.
- For log severity use info, warning, error, critical or ok. The shortened level warn fails validation. Keep each metric in its own keyed service so its numeric value has an unambiguous unit.

> Contract sources • SentinelAI backend/telemetry.py defines Packet, RequestSpan, Log, Security and Metric. backend/main.py enforces the body limit. backend/projects.py authenticates the key, checks quota and commits accepted observations.

## 19 / Reconciliation and incident diagnosis

Generate a random trace ID at intake. Preserve it in the receipt, outbox and broker message. On backlog drain use each evaluated reading's original trace for the decision it caused. Connect notification jobs to the triggering trace.

~~~mermaid
sequenceDiagram
  participant A as API
  participant R as Relay
  participant W as Rules
  participant N as Notifier
  participant S as SentinelAI
  A->>R: Reading 45
  R->>W: Stable trace
  W->>N: Alert job
  A->>S: Request event
  W->>S: Decision log
  N->>S: Delivery log
~~~

### Delivery policy
- Use a bounded telemetry queue independent of business writes. Proposed limit 100,000 events for staging. Record every drop externally to that queue. If the local observation write fails, count the error and preserve the business result.
- Retry timeouts and 5xx with the same IDs and jitter. Honor Retry-After on 429. Pause only the affected key on 401 or 403. Hold malformed rows for review. Split an oversized batch and isolate invalid individual rows. Never bulk-release held records.
- Sample gauges every 30 seconds. Suggested investigation triggers are oldest work over 60 seconds twice, export age over 120 seconds and any parked message. Verify which alerts are actually configured. The sender cannot report its own total outage through that same channel.

### Prove what arrived
Use an authorized user session to GET /api/projects/{pid}/explore with all_services=true and trace set to the receipt trace. Filter a fixed time range and follow next using before. Compare counts and a multiset of visible fields, preserving duplicate observations. The explorer returns up to 200 rows per page.

> Evidence boundary • Keep the local ID and acknowledgement ledger. Explorer rows expose observation IDs and selected metrics. Do not assume they echo the sender event_id. Match service, origin, time, trace and visible fields. See backend/operations.py and backend/projects.py.

## 20 / Repository and process layout

Create a separate repository named SentinelAI-Test-ColdRoute. Keep the application useful with monitoring switched off. The commands and paths on these pages are requirements for the future implementation.

~~~text
coldroute/
  apps/web/                 React pages, API client, accessibility tests
  src/coldroute/
    api/                    HTTP routes, sessions, policies, schemas
    domain/                 trip transitions, streaks, incident decisions
    storage/                models, transactions, locks and leases
    relay/                  broker routing and publisher confirms
    rules/                  consumers, inbox and cursor drain
    scheduler/              contact, gaps, overdue work and escalation
    notifier/               SMTP and uncertain delivery review
    telemetry/              allowlist, delivery receipts and gauges
    cli.py                  one command per process and maintenance task
  edge/                     recorder, SQLite spool, uploader and fixtures
  migrations/               versioned schema and index changes
  contracts/                OpenAPI, message schema and golden examples
  tests/                    unit, integration, browser, faults and trial
  ops/                      gateway, broker definitions and runbooks
  docs/                     architecture, recovery and sanitized evidence
  compose.yaml              private stack and optional profiles
  pyproject.toml + uv.lock  locked Python dependencies
  .github/workflows/ci.yml  clean build and test workflow
~~~

### Module boundaries
| Proposed function | Responsibility and observable result |
| --- | --- |
| accept_reading | Validate assignment and input. Return a stable receipt after the reading and work record commit. |
| drain_ready | Lock a cursor. Evaluate a contiguous prefix using a pure function that returns next state and decisions. |
| apply_decision | Atomically update rule state, incident version, history and notification keys. Deduplicate on replay. |
| publish_due, deliver_due | Each owns its lease, network timeout, acknowledgement and recovery. Keep a separate implementation for broker and SMTP semantics. |
| export_safe | Build allowlisted events from typed inputs. Isolate rejected events and maintain safe counters. |

> Development practice • Keep the rules function independent from the web framework, clock and database. A test should be able to pass the eight samples on page 08 directly into it and compare every resulting state.

## 21 / Private startup and configuration

Target Docker Compose on Windows with Docker Desktop or Linux. Publish only a loopback HTTPS gateway on 8447 and the Mailpit viewer on 8027. Keep database, AMQP and management endpoints internal.

### Proposed PowerShell quick start
~~~sh
python ops/bootstrap.py --profile staging --project coldroute-dev
docker compose -p coldroute-dev build
docker compose -p coldroute-dev up -d --wait db broker mailpit
docker compose -p coldroute-dev run --rm setup migrate
docker compose -p coldroute-dev run --rm setup seed
docker compose -p coldroute-dev up -d --wait api gateway relay scheduler notifier
docker compose -p coldroute-dev up -d --wait --scale rules=2 rules
docker compose -p coldroute-dev --profile demo up -d edge
docker compose -p coldroute-dev ps
~~~

| Configuration | Contract |
| --- | --- |
| Bootstrap | Generate project-scoped local keys, a development CA and localhost certificate in ignored storage. Refuse to replace existing credentials. Record how to trust the CA. Keep bootstrap idempotent. |
| Profiles | Default runs the fleet application. Demo adds a deterministic recorder. Monitoring adds sender and sampler after an explicit HTTPS endpoint, CA and scoped key files are provided. Test adds a runner. |
| Persistence | Use project-prefixed database, broker and edge volumes. No shared external volumes, fixed container names or production hosts. Make host ports configurable for a second stack. |
| Health | GET /health checks the API process. GET /ready requires current migrations and writable database access. Expose broker delay, stale worker and mail failures as degraded components. |
| Shutdown | Stop claiming work, finish or release leases, flush receipts and exit within 30 seconds. Use docker compose -p coldroute-dev stop to preserve the volumes. |

### First operator check
Open https://localhost:8447 with the trusted development CA. Sign in as N1. Dispatch a seeded trip with the demo device and watch sequence 1 arrive. Confirm that the site remains usable with no SentinelAI endpoint configured.

> Capacity assumption • Start with 4 virtual CPUs, 6 GB available memory and 12 GB free disk for staging. Measure actual usage before scaling. A local Docker stack consumes resources on the computer running it. The PDF itself starts nothing.

## 22 / Build order and exit checks

Build in small working increments. At the end of each milestone, demonstrate one real flow and record which checks ran. Do not start with an animated dashboard or hardcoded success counters.

| Milestone | Deliverable | Exit check |
| --- | --- | --- |
| 1. Foundation | Repository, locked dependencies, Compose, bootstrap, migrations and fixture seed. | A clean clone starts. Repeating migration and seed changes no fixture counts. Restart preserves data. |
| 2. Dispatch | Accounts, depot policies, assignments, trip state and minimum planner UI. | North can dispatch V07. River cannot read it. Two simultaneous dispatches yield one winner. |
| 3. Recording | SQLite device, receipt protocol, intake, immutable readings and durable outbox. | Lose the HTTP response after commit. Retrying returns the original receipt and one work row. |
| 4. Distribution | Exchange, queue, relay, two consumers, inbox and ordered cursor. | Broker restart and worker crash do not duplicate effects. Repair a missing sequence. |
| 5. Incidents | Temperature policy, contact timers, ownership, escalation, notifications and gap review. | Reproduce the page 08 timeline and one real captured email after a mail outage. |
| 6. Operator experience | Live board, historical charts, incident actions, device administration and scoped exports. | Keyboard and mobile tests pass. Stale data, denied access and conflicts are visible. |
| 7. Monitoring | Optional sender, broker and database sampling, trace context, safe retry and hold review. | Compare one trip from device receipt through worker and mail with real SentinelAI evidence. |
| 8. Release candidate | Recovery drills, clean CI, load baseline, runbooks and a 24-hour runner. | Publish evidence for executed checks. Leave the full trial pending until measured on the chosen host. |

### First coding session
Create the repository locally. Implement milestone 1 and one health endpoint. Include a migration test, seed count test and a repeatable cold start. Check the diff for generated keys and local state before committing. Keep all work out of the two existing test applications and SentinelAI.

> When to integrate • Enable the sender only after business replay tests pass. If live credentials are unavailable, use contract tests and clearly mark live integration as pending. Never fabricate a successful receiver acknowledgement.

## 23 / Continuous integration and release

Continuous integration runs the same checks on a clean machine for every push. A green build should prove the documented paths actually run. Keep live SentinelAI credentials out of ordinary test jobs.

| Job | Required evidence |
| --- | --- |
| Static checks | Python formatting, lint and type checks. Frontend type checking, unit tests and production build. Lockfile consistency and a reviewed dependency audit. |
| Domain tests | Boundary temperatures, streak changes, time jumps, gap skips, replay and closure eligibility. Use deterministic time and a known input sequence. |
| Database tests | Start fresh PostgreSQL, migrate twice, seed twice and verify constraints. Exercise competing transactions against PostgreSQL with two real connections. |
| Broker integration | Start RabbitMQ and two consumers. Confirm publication, duplicate delivery, failed schema quarantine, bounded retries and inbox rollback. |
| Browser tests | Use Playwright at 390 and 1280 pixels. Plan a trip, dispatch it, acknowledge a real incident, recover, close and export. Verify denied operations with direct API calls. |
| Telemetry contract | Validate packets against the pinned schema. Stub accepted, duplicate, 401, 422, 429 and timeout replies. Assert no unapproved key or free text leaves the process. |
| Release smoke | Build the actual runtime images, start from a clean project and run one short end-to-end scenario. Record image digests, revision and UTC times. Stop only this CI project. |

### Pulling evidence together
1. Use a unique project name per run. Wait for health checks with finite deadlines. On failure capture sanitized service status, queue counts and the failed assertion before teardown.
2. Store a compact JSON summary and browser screenshots with fictional data. Exclude tokens, raw HTTP headers, database dumps, session cookies and private note text.
3. Keep longer fault drills and the real 24-hour trial separate from standard CI. Schedule them only on an isolated host with enough uptime and storage.

> Release rule • Any unexplained missing reading, cross-depot visibility, duplicate business effect or credential disclosure blocks release. A passing frontend build cannot override a failed integrity check.

## 24 / Functional acceptance matrix

Use a fresh trip or explicitly documented starting state for each case. Query the persisted result in addition to checking what the browser shows. These are proposed tests, with expected outcomes.

| ID | Action | Required result |
| --- | --- | --- |
| A01 | Two dispatchers simultaneously assign the same available device to different trips. | One dispatch succeeds. The other returns 409. One active assignment is stored. |
| A02 | River user requests a North trip, its readings and CSV. North auditor submits a closure. | Three 404 responses and one 403. Zero unauthorized rows or business changes. |
| A03 | Send one sample 20 times, then change only its temperature under the same key. | One 201, nineteen 200 duplicate receipts and one 409. One reading and one original work record. |
| A04 | Preload the cursor through 40. Submit page 08 in order, then repeat on a new trip with 45 before 44 and a duplicate 44. | Same decision history on both trips. One initial job per intended recipient. |
| A05 | Feed 2000, 8000, 1999, 8001, 1999 in thousandths of a degree. Then two further 1999 values. | No breach in the first five. One low incident on the seventh with start at the fifth. |
| A06 | Withhold 12, send 13 and wait 61 seconds. Supply 12 before any skip. | Cursor stays at 11, one gap review appears, then evaluation reaches 13 and review clears. |
| A07 | Approve a skip of 12, then send it late. | Record late evidence, preserve the prior decision history and show an incomplete report requiring review. |
| A08 | Two users acknowledge version 1 with different keys. Replay the winning request. | One 200, one 412, then original 200. One owner and one acknowledgement history entry. |
| A09 | Finish with a final sequence greater than the cursor. Attempt completion, fill the gap and close recovered incidents. | Completion blocked until all checks pass. Terminal report contains the final sequence and incident outcomes. |
| A10 | Submit an invalid sample, disabled credential and browser mutation without CSRF. | Controlled 4xx responses, no added reading or trip mutation and only safe security evidence. |

> How to score • Record expected and actual values, service revision and test duration. An unexpected 2xx on a denial test is a failure. Track intentional conflicts separately from unexpected errors.

## 25 / Failure drills and recovery

Run only against an isolated Compose project with synthetic records. Verify project labels before each stop. Implement deterministic test hooks in the test runner only. Keep them out of exposed production routes.

| Drill | Inject and restore | Evidence of recovery |
| --- | --- | --- |
| F01. Edge offline | Stop uploads for exactly 12 sample ticks, restart the recorder halfway, then reconnect. | Persist all 12 samples. Contact loss is visible. Missing list returns to empty. Compare original sample times. |
| F02. Broker outage | Stop the broker. Submit 30 distinct readings. Restart the same broker volume. | 30 committed receipts with pending work. After recovery the cursor advances 30 positions with no missing or extra effect. |
| F03. Lost confirm | End the relay after a publish confirmation and before marking it published. Restart after lease expiry. | Observe redelivery with the original message ID, one inbox entry and one decision. |
| F04. Worker crash | Stop at two controlled points, once before commit and once between commit and acknowledgement. | First attempt rolls back. Second is safe to redeliver. Each case ends with a single history transition. |
| F05. Database unavailable | Stop test PostgreSQL for six ticks. Restore the same volume and reconnect. | Readiness fails and intake returns 503 or times out. Edge keeps pending rows. Restore flushes all six in order. |
| F06. Mail unavailable | Stop Mailpit before an initial alert. Restore before the second attempt. | Worker processing continues. Sent job and captured message share a stable ID. |
| F07. Monitoring outage | Disable export, continue for ten minutes, then restore the sender. Replay one accepted event. | Normal trip operations continue. Backlog drains and the extra delivery counts as a duplicate. |
| F08. Invalid message | Inject one version-99 fixture on the isolated queue followed by valid work. | One parked item with a safe reason. Valid work completes. No unbounded redelivery loop. |
| F09. Restore | Take a consistent staging backup, restore to a fresh database and compare before enabling outbound traffic. | Match trip, reading, cursor, history and inbox counts. Reconcile uncertain jobs and edge receipts before resuming. |

> Recovery evidence • Save the first failure, detection and recovery times in UTC. Measure the gap from restoration to the last expected result. A running container alone is insufficient evidence.

## 26 / Load targets and the 24-hour trial

These figures are proposed acceptance targets. Measure them on a named machine. Keep high-rate load testing separate from the 24-hour trial and the SentinelAI account quota.

### Stages and observable budgets
| Stage | Input | Proposed acceptance target |
| --- | --- | --- |
| Smoke | Two short windows with four devices. Force human sessions to expire between windows. | Every reading reconciles. New sessions replace old ones. Keep the normal eight-hour policy. |
| Baseline | 12 simulated devices, one sample per 10 seconds for 30 minutes, no injected faults. | 2,160 distinct samples. Intake p95 below 300 ms. Processing p95 below 5 seconds. No unexpected 5xx or drops. |
| Burst | Dedicated fixture of 100 logical devices, one per second for 60 seconds. | 6,000 unique samples. No missing readings after retry. Backlog clears within 120 seconds after the burst. |
| Soak | 12 devices for 24 hours at the standard rate. 96 operator windows every 15 minutes. | 103,680 scheduled samples. Zero unexplained gaps, duplicate effects, telemetry drops or unreviewed parked work. |

### Trial procedure
1. Use a new, isolated project. Record commit, host resources, UTC start, initial counts, available storage and key mapping. Check monitoring throughput with a ten-minute preflight. Separate load data from the trial.
2. Schedule ticks at start plus n times 10 seconds, with n from 0 to 8,639. Persist a ledger of planned slots. Record missed ticks explicitly. Do not invent a reading after the fact.
3. Authenticate each human probe at the start of its window. Anchor window starts to elapsed time. Start the last window at 23 hours 45 minutes and wait through hour 24 before taking the end snapshot.
4. At hours 4, 9 and 16, respectively, pause edge uploads for two minutes, one worker for five minutes and telemetry export for ten minutes. Keep recorders running. Log restored times and backlog peaks.
5. At hour 24 stop inputs. Record an additional drain period of up to five minutes separately. Reconcile expected slots, committed IDs, distinct processed rows and exported observations. Mark interrupted hosts as incomplete.

> Interpretation • p95 is the latency at or below which 95% of observations finish. Include failed requests in a separate error count. Exclude only predeclared fault windows from steady-state targets and report those windows separately.

## 27 / Handoff and definition of done

The handoff should let another developer reproduce a shipment, a failure and a recovery from a clean clone. Give each claim a status of passed, failed, skipped or unverified.

### What to send back
| Artifact | Minimum content |
| --- | --- |
| Repository | Link, branch, exact commit, CI run, lockfiles and clean startup instructions. Include no keys, local data or generated identities. |
| Product walkthrough | Screenshots of dispatch, stale contact, backlog, a recovered incident and the final report. Show phone and desktop layouts. |
| Evidence bundle | Test IDs, observed counts, safe traces, time range, fault timings, resource peaks, queue depth, worker restarts, held items and delivery outcomes. |
| Monitoring handoff | Service names, kinds, units, collector alias, sampling rate and private endpoint requirements. Share credentials only through an approved secret store. |
| Known limits | Missing tests, failed targets, effects of host shutdown, single-host risks, restore status and any external services still required. |

### First live verification with SentinelAI
1. Share the repository link and commit once the initial CI suite passes. A cloud copy can run against its own isolated stack. An offline local laptop cannot provide a live service through a repository link.
2. Start with the page 08 trip, stop one consumer, verify the result after redelivery, then disable the sender and reconcile its backlog. Record actual results before scheduling a 24-hour run.
3. Compare all three projects using the same evidence format. Keep order completion, ticket ownership and temperature decisions as distinct business checks. Report infrastructure delay and export health consistently.

### What has actually been checked
The blueprint's ten-service setup, PostgreSQL alias binding and four sample payload shapes were checked with the SentinelAI d5b81e7 test client on disposable SQLite. Each sample was accepted once and recognized on replay. A shared trace returned the request and log. An invalid warn level returned 422.

> Status • ColdRoute is a proposed application. No runtime images, application load results, 24-hour stability result or production approval are claimed. The separate implementation prompt gives the local developer the starting instructions.
