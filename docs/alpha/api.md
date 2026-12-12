# Prytaneia HTTP API

The [route table and dispatcher](../../office_web.py) are the canonical request-field contract. Send `POST /api/<operation>` with an explicit content length, `Content-Type: application/json`, one JSON object and one `Authorization: Bearer <session>` header. The service derives the principal from a provisioned session or the configured gateway. Caller-supplied actors, conflicting origins and duplicate or unknown fields are rejected. No cookie, form or interactive login is involved.

Normal replies and errors use JSON. An authorized `download` returns `application/octet-stream` as an attachment. Reading a version and downloading bytes require separate rights. All responses are non-cacheable. There is no HTML rendering or static file path. A request to `GET /` returns JSON 404 even with an active session. Check `POST /api/health` instead. Never treat a partial response as a successful result.

| Employee workflow | Operations in order | What commits |
| --- | --- | --- |
| Register and publish a file | `create`, `draft`, `review`, `publish` | Publication checks the reviewed candidate and expected parent in the head transaction. A stale parent receives a conflict. |
| Inspect a version | `list`, `read` or `download`, `history`, `diff` | Each operation checks current rights. Unauthorized entries and counts remain hidden. |
| Request access | `access`, then an authorized grantor uses `requests` and `decide` | An access request conveys no permission until granted. |
| Follow a changing source | `watch`, `task`, `inbox`, optionally `cancel` | Central records the task's dependencies and validates its evidence again before delivery. |
| Work in private | `space.put`, `space.list`, `space.get`, optionally `space.draft` | Copying a source-bound item into a draft rechecks its source under the draft transaction. |
| Read a synthetic connector | `sync.status`, `sync` | Only members of its project can read an available source. Each person advances a separate local cursor. |
| Propose a synthetic delivery | `propose`, `preview`, `approve`, `deliver`, `reconcile` | Approved bytes and source versions are checked at effect time. Uncertain delivery requires reconciliation. |

For example, an authenticated client sends `POST /api/list` with `{"project":"atlas"}` using its actual project identifier. The response contains only document metadata that this principal can discover. Sending `POST /api/health` with `{}` returns the available compute mode. Per-tenant queue depth is withheld from employees. Keep session material out of URLs, command lines and logs.

Read and download accept an omitted or null version to select the current head. A review, publication, restore, comparison or proposed delivery requires explicit version IDs. Empty strings, booleans and zero never select a version. For `watch`, supply a version for `exact` and JSON null for `latest`. Text limits count the full stored value, including leading and trailing spaces.

Opaque identifiers link requests, work and versions. Mutations that specify a nonce use it with the same operation and identical payload when recovering a lost acknowledgement. A changed payload is a conflict. A read after withdrawal, even one using an earlier identifier or receipt, rechecks authority. Clients must discard truncated streamed responses. The local reference and model-off modes keep all formal file operations available. See the [operator procedure](operations.md) for session setup, backup and recovery.

## Task-scoped deterministic batches

`POST /api/batch` takes the task number, `intent="read"`, an expiry within five minutes and 1–8 typed calls. The task owner's active authority and the selected formal version apply to the entire batch. A latest task follows the current head. An exact task keeps its registered version. When that version becomes historical, even a caller who can read today's file needs history access to keep using the pinned task. A pending fact may prevent generation while still allowing a deterministic document read.

In a batch, `head`, the title search result's `head`, `read` and the reply's `version` all refer to the task's selected version. Use the authorized `list` operation outside the batch for the live document head. A comparison needs a latest task, history permission and two explicit formal versions of that document, including the current head. Personal drafts cannot be supplied as comparison evidence. The exact sum accepts up to 64 decimal strings with up to 16 integer digits and eight fractional digits.

A changed task revision or lost authority rejects the whole result. Completed tool calls are recorded together at the final check, with both source version IDs for a comparison and no file source for arithmetic. This receipt confirms calculation under the task's authority. It cannot confirm network delivery to an employee.

## Task execution and replacement workers

The service pins the configured adapter name when a person registers a generation task. If the task becomes ready after a service restart with another adapter, the service stops before materializing its documents. A task registered with inference off stays manual. A task can use authorized deterministic reads without an available model. A task already answered can keep its still-current receipt. A later revision requiring a different adapter is blocked.

Use `task` to check `state`, `adapter` and `reason`. For a deliberate change of mode, close the old task and register a new one with its own identity. The service does not submit the old prompt to the new backend. A different process serving the same declared profile is permitted. This check binds the configured adapter ID only. The operator must still verify any deployed model, template, runtime, endpoint and weight locks separately. Exact field subscriptions retain their deterministic adapter regardless of the configured model.

## Session and commit order

A session must still identify the same person after the request body arrives, when admitting a write transaction, immediately before committing it and when reserving response bytes. Changes during staging can leave an unreferenced blob eligible for cleanup. A rejected transaction cannot create a version, a successful command receipt or a worker cancellation signal. Once SQLite commits, lost authorization prevents protected replies but does not undo the commit. A fresh authorized session can check the identical command using its original nonce.

An already authorized synthetic send requires a durable outcome even if its initiator's session ends. After the dispatch transaction commits, the service records only the observed receipt or an unknown result for that proposal. No user session is carried into background work. Unknown results do not authorize another send.

For a time-limited operation the write must also finish its final authority check strictly before expiry. An alternative longer grant may support the same action. A delegated grant cannot outlive either required right. Approving an access request cannot shorten an existing stronger direct grant. An explicit policy edit is a separate operation.

Renewing access after the last grant has lapsed starts a fresh task revision, even when the same data and grant are restored before the next expiry sweep. A new approval, a team grant and joining an authorized team obey the same rule. Prior work in progress cannot deliver across this gap. Task-derived notes and drafts keep their original revision, so their holders must create fresh material from current sources. Active follow-ups can publish a new receipt if their remaining budget and deadline permit. An independent grant that covers the whole interval preserves continuity. A renewal crossing the last applicable expiry during the transaction receives a conflict. Check current policy before making a fresh decision.

## Confirmed fields on the current formal revision

Sales can follow the delivery date from a particular buyer even while inference is off. These commands share the document writer, task budget, change log and inbox. A draft, the older document-wide `fact` operation and a generated answer cannot satisfy this wait.

| Command | Example JSON body | Effect |
| --- | --- | --- |
| `field.get` | `{"doc":"d","topic":"delivery"}` | A reader gets the current version, event cursor and state. A confirmed result includes its author and value. |
| `field.follow` | `{"doc":"d","topic":"delivery","confirmer":"buyer","ttl":86400,"budget":16,"nonce":"follow1"}` | A reader receives a private task number. A null confirmer accepts any authorized publisher. A name is an exact principal filter and does not perform a directory lookup. |
| `field.set` | `{"doc":"d","topic":"delivery","version":"v","expected":0,"value":"June 15","nonce":"confirm1"}` | A reader with publish permission attests a value for the selected version. The author comes from the session. A null value withdraws an existing confirmation. |

Use the version and event returned by a fresh lookup. Event zero means no record on that version. An absent formal version is `unpublished`. A new formal version starts in `waiting` even for a restore with identical bytes. A withdrawal leaves its own event and a `withdrawn` state. Never fall back to an earlier confirmation. A publication by a different authorized person supersedes the earlier value, so a task waiting on a named buyer resumes waiting. The earlier publisher losing permission to make future edits does not annul an authorized organizational publication.

A topic is a case-sensitive identifier of 1–80 ASCII characters. A value is 1–2,000 characters of nonblank plain text. Concurrent changes to either the document head or the field produce a conflict. Read the current values again and obtain a fresh human decision. Do not blindly retry with updated cursors. The nonce rule above applies to lost acknowledgements. A receipt identifies the original write and does not disclose its value.

The action releases an exact text projection under the same transaction. The message contains `field` provenance and the ordered evidence pair of version and event. A cursor reader receives an empty withdrawal notice when a prior value becomes unavailable. Discard the content it replaces. A later correction references the last content message. Check the task and current authority on every read. Stops, exhausted budgets and TTLs are terminal. As in other tasks, expiry is checked on read even between background sweeps. The published text is a human assertion within a file's access scope. It does not prove a supplier performed an external action.

Use `field.get` with `include_follows=true` for both the current value and the caller's active subscriptions to that field. A reader without discovery permission gets a null title. `can_publish` describes the current read. Every write independently checks permissions, the formal head and the event.

`inbox` accepts a positive integer `task` filter and an `after` cursor. The task ID never confers read access. On a conflict or uncertain result, check the record and the caller's tasks before a new decision. [The process-level API test](../../qa_backend.py) exercises this sequence over loopback with inference disabled.

## Legacy compatibility

The two-desk demo still runs on its original Central database. On an upgraded Office instance, the Python `inbox` and `task` names use the same filtered projections as the authenticated HTTP API. Generic demo commands and desk-wide fact queries are disabled there. Existing desk rows stay in the ledger and its migration snapshot. Registering an employee with a matching name does not transfer those rows. Direct Python access remains a trusted service integration boundary, so callers must obtain the principal from their authenticated session.

## In-flight operations

Bind each command to its intended document and version. Use an immutable nonce for each operation that accepts one. A caller disconnecting or moving to a different project does not cancel a submitted write. Reconcile against the original resource before a new decision. The service holds no client selection state.

## Reading a busy inbox

For incremental consumers, `inbox` still returns up to 100 projections in ascending order. Supply the last seen ID as `after`, optionally restricted to one owned `task`. Keep advancing past withdrawals. A withdrawal carries a receipt ID and no old text or evidence.

Use `inbox.page` for a person's inbox across projects. Start with `{}` for up to 20 entries, newest first. Read `entries` and pass the returned `before` to get older entries. Stop at `null`. A non-null boundary is a positive integer, exclusive and scoped by the authenticated owner on every request. An ID is only a position in the list. It grants no right to the corresponding message. New arrivals do not move older page boundaries. Refresh the first page to see them. Each read re-evaluates the same source, revision, deadline and permissions as the incremental API. Neither API acknowledges, deletes or marks a message as read.

[HTTP paging tests](../../test_prytaneia_inbox.py) exercise more than 100 receipts, new arrivals between requests and rights lost before reading an older page.

## Confirming the position of a synthetic source

A local operator may supply a fixture revision with `fixture_source`. The source ID and project stay bound. A value change requires a higher positive revision. Only literal boolean availability is accepted. Updating the revision or changing availability records a content-free change in the same transaction. Returning online at the previous revision cannot revalidate a response started before the outage. Repeating an identical fixture update leaves the checkpoint unchanged. There is no network connector on this path.

For a member with an active session, `sync.status` takes only `source`. It returns the committed position for that person, starting at zero. Reading a status, submitting the wrong cursor and asking outside the project do not load the value column. `sync` requires `source` and that exact `cursor`. It commits the current revision as the new cursor and returns that snapshot. This is a current-value service. It may skip intermediate revisions. A source going offline blocks both operations.

A committed cursor does not prove that the client received a complete reply. Discard partial responses. If the connection fails, check `sync.status` after availability and access have been confirmed, then explicitly request the current value if needed. Already received bytes cannot be recalled. The shared change checkpoint can conservatively interrupt a concurrent download even on an unrelated change. No cursor or connector value creates a formal document, a human confirmation or permission to send anything.
