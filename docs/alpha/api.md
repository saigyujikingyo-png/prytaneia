# Prytaneia HTTP API

The [route table and dispatcher](../../office_web.py) are the canonical request-field contract. Send `POST /api/<operation>` with an explicit content length and one `Authorization: Bearer <session>` header. The default body is a single JSON object with `Content-Type: application/json`. Only `draft` and `space.put` also accept [binary upload](#binary-file-transfers). The service derives the principal from a provisioned session, the configured gateway or the optional [enterprise identity service](#enterprise-workspaces). Caller-supplied actors, conflicting origins and duplicate or unknown fields are rejected. No cookie, form or interactive login is involved.

Normal replies and errors use JSON. An authorized `download` returns `application/octet-stream` as an attachment. Reading a version and downloading bytes require separate rights. All responses are non-cacheable. There is no HTML rendering or static file path. A request to `GET /` returns JSON 404 even with an active session. Check `POST /api/health` instead. Never treat a partial response as a successful result.

| Employee workflow | Operations in order | What commits |
| --- | --- | --- |
| Register and publish a file | `create`, `draft`, `review`, `publish` | Publication checks the reviewed candidate and expected parent in the head transaction. A stale parent receives a conflict. |
| Inspect a version | `list`, `read` or `download`, `history`, `diff` | Each operation checks current rights. Unauthorized entries and counts remain hidden. |
| Request access | `access`, then an authorized grantor uses `requests` and `decide` | An access request conveys no permission until granted. |
| Follow a changing source | `watch`, `task`, `inbox`, optionally `cancel` | Central records the task's dependencies and validates its evidence again before delivery. |
| Change a persistent watch to another reviewed local profile | [`watch.switches`, then `watch.switch`](#task-execution-and-replacement-workers) | Only the owner confirms one watch at a time. The old task closes and its successor is registered atomically. |
| Flag an impossible shipment date | `shipment.follow`, `field.set`, `task`, `inbox` | Each authorized subscriber receives their own warning when the two confirmed dates conflict. |
| Work in private | `space.put`, `space.list`, `space.get`, optionally `space.draft` | Copying a source-bound item into a draft rechecks its source under the draft transaction. |
| Read a synthetic connector | `sync.status`, `sync` | Only members of its project can read an available source. Each person advances a separate local cursor. |
| Propose a synthetic delivery | `propose`, `preview`, `approve`, `deliver`, `reconcile` | Approved bytes and source versions are checked at effect time. Uncertain delivery requires reconciliation. |

For example, an authenticated client sends `POST /api/list` with `{"project":"atlas"}` using its actual project identifier. The response contains only document metadata that this principal can discover. Sending `POST /api/health` with `{}` returns the available compute mode. For [reviewed local models](../prytaneia/model-switch.md), `backend` contains the profile key, `-tp2:` and the exact repository ID with its revision. `compute.status` is `configured`. This checks local configuration only. It makes no model request and provides no readiness or weight attestation. Per-tenant queue depth is withheld from employees. Keep session material out of URLs, command lines and logs.

Read and download accept an omitted or null version to select the current head. A review, publication, restore, comparison or proposed delivery requires explicit version IDs. Empty strings, booleans and zero never select a version. For `watch`, supply a version for `exact` and JSON null for `latest`. Text limits count the full stored value, including leading and trailing spaces.

Opaque identifiers link requests, work and versions. Mutations that specify a nonce use it with the same operation and identical payload when recovering a lost acknowledgement. A changed payload is a conflict. A read after withdrawal, even one using an earlier identifier or receipt, rechecks authority. Clients must discard truncated streamed responses. The local reference and model-off modes keep all formal file operations available. See the [operator procedure](operations.md) for session setup, backup and recovery.

## Binary file transfers

Use one length-delimited request for each file from zero through 262,144,000 bytes inclusive (250 MiB). Supply exactly one `Content-Type: application/octet-stream`, one `Content-Length` in decimal bytes and one `Prytaneia-Metadata` header. The metadata is the canonical padded URL-safe base64 encoding of UTF-8 JSON, at most 4,096 encoded characters. Omit `body` from that object. The file itself is the entire raw request body. The service rejects transfer coding, content coding, unknown fields and mixed upload formats. A short body leaves no new version or workspace item.

| Operation | Decoded example metadata | Success |
| --- | --- | --- |
| `draft` | `{"doc":"d","source":"drawing.pdf","parent":null,"nonce":"d01"}` | `{"draft":"…"}` |
| `space.put` | `{"title":"Drawing","ttl":3600,"nonce":"p01"}` | `{"item":"…"}` |

Use the actual head ID as `parent` when the document already has a formal version. To bind a private item to a source task, include its integer `task` in the metadata. The following Python client fragment streams a file selected by the caller. The connected local client, open binary file, metadata and session are supplied by the caller.

```python
import base64
import json
import os

def submit_draft(conn, selected, fields, session):
    selected.seek(0)
    envelope = json.dumps(fields, ensure_ascii=False).encode("utf-8")
    conn.request("POST", "/api/draft", body=selected, headers={
        "Authorization": "Bearer " + session,
        "Content-Type": "application/octet-stream",
        "Content-Length": str(os.fstat(selected.fileno()).st_size),
        "Prytaneia-Metadata": base64.urlsafe_b64encode(envelope).decode("ascii"),
    })
    reply = conn.getresponse()
    return reply.status, json.loads(reply.read())
```

Request downloads using JSON. `download` accepts `{"doc":"d","v":"version-id"}` and requires download permission. A private owner can call `space.get` with `{"item":"i","binary":true}`. Expect an attachment with the declared byte count. Save to a temporary file and only expose it after checking completion. A session, policy or evidence change can cut the response short. A disconnected upload has no resume token. After an uncertain write, reuse the same nonce, metadata and bytes. Transport encoding is excluded from the logical content identity.

The older JSON `body` field accepts standard base64 for files up to 2 MiB. The entire JSON request is limited to 3 MiB. Larger inline content, `read` or default `space.get` requests return 413. Large formal files remain discoverable by title under the usual privileges. Search skips their bodies and `diff` reports verified binary equality. The model evidence budget (24,000 bytes), deterministic tool result budget (32,768 encoded bytes) and simulated delivery attachment limit (2 MiB) remain independent of file storage.

## Employee file handover

`space.list` returns up to 100 visible, unexpired items, newest first. To continue, pass `{"before":"last-visible-item-id"}`. Start again if the cursor was removed, expired or lost its authorization. An operator intake has `origin` set to `local-operator`. Older items without attribution and ordinary user uploads omit this field. File paths, operator manifests and disk usage are confined to [offline operations](operations.md#explicit-import-and-external-actions).

When at least one operator intake item is available, the owner's `briefing` also returns `intake`. The fields are `available`, `new` since the last mark and `first_expiry` in Unix seconds. The optional ranking input excludes this summary. The briefing mark only records the visible revision. It does not submit files or extend their lifetime.

1. Select private items and existing documents. Obtain the formal parent for each, using JSON null only for an empty document. Send `POST /api/space.drafts.plan` with the following shape.

```json
{
  "entries": [
    {"item":"packing-private","doc":"packing","parent":null},
    {"item":"terms-private","doc":"terms","parent":"terms-v1"}
  ]
}
```

2. Inspect the returned `entries`. Each includes the original IDs, private `file` title, `size`, destination `document` title and an action of `draft` or `skip_identical`. The latter requires equality of the byte count and SHA-256 and verification of stored bytes. Review the mapping even when both names match. A skipped comparison does not establish a new publication or approval. Use the original single `space.draft` when a new branch with the same bytes is intentional.
3. Send `POST /api/space.drafts.create` with the original three-field rows in the same order, the returned `pin` and a new `nonce`. The reply contains the pin and one entry per submitted row, including the original parent and the draft ID or null for a confirmed match. Retain the input and receipt. Use `review` and `publish` separately for new drafts.

A selection contains 1–100 distinct items and distinct target documents. The employee needs current access to each private item and discover, read and edit on each document. Comparing with an existing parent additionally requires download permission. The plan binds the employee, document policy epochs, exact item origins, versions and bytes. Task-bound content stays on its source document. Confirming rechecks the selection inside a single transaction after file verification. There is no automatic rebase. A stale or unauthorized selection cannot create a partial set of branches.

On a lost response, retry the same request including the exact nonce. Access and the selection must still be valid to return the receipt. If this fails, reconcile existing drafts and intake evidence before deciding what to do. Do not infer failure from a short response. Unrelated writes can trigger another permission check without invalidating the selection. Clearing a private item cannot remove a committed draft.

## Resolving a submitted record behind the formal head

Use this optional path when an employee's submitted draft has fallen behind a newer publication. Both calls require the original author and current `discover`, `read`, `history` and `edit` on this document. They never copy a review or update the formal head. The service neither opens a private workspace item nor accepts a caller-selected base. Manual submissions from the workspace are eligible when their ordinary origin can be verified. Task-bound submissions require fresh evidence through the existing task workflow.

1. `POST /api/record.merge.plan` with `{"doc":"order","draft":"old-draft"}`. The response has `doc`, `draft`, `base`, `head`, `pin`, `state` and `changes`. The latter maps field names to `draft` (only mine changed), `current` (only the formal value changed), `both` (same change), `conflict` (different changes), or `changed_back` (the field changed and returned to its starting value while mine proposes a difference). Unchanged fields and field values are omitted. Use the existing authorized `read` for the source versions.
2. `ready` allows confirmation. `conflict` blocks the entire candidate. `already_current` means there would be no change. `already_submitted` includes the existing `candidate` draft ID for this source and current head.
3. Only on `ready`, send `POST /api/record.merge.create` with `doc`, `draft`, that exact `pin` and a fresh `nonce`. The pin is a SHA-256 digest over the actor, document, policy epoch, source and ordered version references including byte digests and sizes. It grants no authority. The server rechecks input bytes, recalculates the candidate and checks live authority and the formal path in the write transaction. The result `{"draft":"new-draft"}` points to an unreviewed draft based on `head`. Verify the proposed content before `review` and `publish` using the new draft ID and the expected formal head.
4. On response loss, retry the identical create request with the same nonce. A still-authorized caller can recover a completed submission, even if it has since fallen behind. The receipt does not authorize publication. On a stale pin or duplicate submission under another nonce, re-read the plan. If rights are lost, stop.

Every input including intervening publications must be a `prytaneia.record.v1` JSON object containing exactly `format`, `id` and `fields`. Require UTF-8, no duplicate keys, the same record ID and the same 1–32 field names throughout. Use service identifiers for the ID and field names. Each value is a non-blank string up to 2,000 characters without NUL. Whitespace within the value, case and Unicode code points are significant. The size ceiling for each version and the resulting JSON is 64 KiB. At most 32 forward steps from a published base are accepted. Restores and unsupported formats require manual review.

The service reserves `merge:` in addition to `workspace:` for source attribution. New candidates link to the old draft through `merge:<id>` or `workspace:merge:<id>`. Existing rows are unchanged. Missing access returns 404, stale or unsupported plans 409, oversized records 413 and unreadable or corrupt stored objects 503. Other existing session, input, capacity and concurrency checks still apply. See the [paired rehearsal and limitations](../prytaneia/record-merge.md).

## Task-scoped deterministic batches

`POST /api/batch` takes the task number, `intent="read"`, an expiry within five minutes and 1–8 typed calls. The task owner's active authority and the selected formal version apply to the entire batch. A latest task follows the current head. An exact task keeps its registered version. When that version becomes historical, even a caller who can read today's file needs history access to keep using the pinned task. A pending fact may prevent generation while still allowing a deterministic document read.

In a batch, `head`, the title search result's `head`, `read` and the reply's `version` all refer to the task's selected version. Use the authorized `list` operation outside the batch for the live document head. A comparison needs a latest task, history permission and two explicit formal versions of that document, including the current head. Personal drafts cannot be supplied as comparison evidence. The exact sum accepts up to 64 decimal strings with up to 16 integer digits and eight fractional digits.

A changed task revision or lost authority rejects the whole result. Completed tool calls are recorded together at the final check, with both source version IDs for a comparison and no file source for arithmetic. This receipt confirms calculation under the task's authority. It cannot confirm network delivery to an employee.

## Task execution and replacement workers

The service pins the configured adapter name when a person registers a generation task. If the task becomes ready after a service restart with another adapter, the service stops before materializing its documents. A task registered with inference off stays manual. A task can use authorized deterministic reads without an available model. A task already answered can keep its still-current receipt. A later revision requiring a different adapter is blocked.

Use `task` to check `state`, `adapter` and `reason`. A different process serving the same declared profile is permitted. The operator must verify the deployed model, template, runtime, endpoint and weight locks separately. Exact field subscriptions retain their deterministic adapter regardless of the configured model.

The [Codex harness](../prytaneia/codex.md) prepends `codex-0.171.0-v3:` to the reviewed local adapter ID. Treat it as an opaque adapter. Prior v1 and v2 policy identities stay on the original tasks. Changing the decision policy requires the same owner confirmation as changing the model. Changing harnesses on identical weights requires the same owner-confirmed handover. The public API has no new credentials or tool endpoints. One complete attempt can include up to four local decisions. A failed turn with current authority goes to `review`. Poll the original task after a lost response.

### Owner-confirmed changes of a local model

| Operation | Body | Successful result |
| --- | --- | --- |
| `watch.switches` | `{}` | Array of eligible watches belonging to this principal, in task order. Empty when inference is off. |
| `watch.switch` | `{"task":7,"pin":"<64 lowercase hex characters from this preview>","nonce":"move-7"}` | For example, `{"previous":7,"task":15}`. Follow and poll the new task ID. |

The preview contains `task`, `revision`, `source` (document ID), `version` (null if unpublished), `selector`, `topics`, `missing_topics`, `ready`, `from_adapter`, `to_adapter`, absolute `deadline`, `remaining` attempt count and `pin`. It carries no objective, event text or document bytes. Read the objective with `task`. Ready means the selected version and required facts exist. The worker still checks their authority, content, input size and endpoint.

Only named local generation watches waiting on different profiles or blocked by an unavailable or changed adapter qualify. The latter includes resumption on the original profile after downtime. Current attempts, still-valid answers, personal work or derived drafts tied to this revision, review cases, expired tasks and exhausted budgets are excluded. The generic HTTP, reference, native and manual modes are outside this operation.

The transaction checks ownership, current read and historical rights, source revision, document policy epoch, actual prerequisite IDs even when some are missing, deadline, remaining attempts and both profile identities. Current dependent work prevents closure. A stale confirmation gets 409. Another person's task gets 404. The successor preserves the objective, selector, prerequisite topics, remaining budget and original deadline. A lost acknowledgement can be retrieved with the same nonce and identical request. The durable receipt contains only the two task IDs.

After an interrupted named-profile attempt, a queued task with the same revision or unchanged unresolved evidence goes to `review` before another dispatch. This includes a withdrawal and regrant of the same evidence. An authorized new revision with genuinely different inputs can proceed under the remaining budget. See the [cold-switch procedure and synthetic checks](../prytaneia/model-switch.md).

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

## Shipment date conflicts

Each interested reader calls `POST /api/shipment.follow` with their own session and `{"doc":"d","ttl":86400,"budget":16,"nonce":"watch1"}`. There is no caller-selected recipient. The result is a persistent task ID. Deadlines run for 1–604,800 seconds and budgets permit 1–32 warnings. No inference or document parsing is involved.

Authorized people use `field.get` and `field.set` on the same current formal version. Confirm `ship.promised` for the customer commitment and `ship.earliest` for the earliest possible shipment. Each field has its own event cursor. Both are plain calendar dates in strict `YYYY-MM-DD` format. Publisher identity comes from the authenticated session. These field names do not assign business roles or grant authority.

| Active task's `shipment.status` | Condition | Inbox behavior |
| --- | --- | --- |
| `incomplete` | Missing version, absent or withdrawn confirmation | Wait |
| `invalid` | Both present, at least one date cannot be interpreted exactly | Wait for human review |
| `aligned` | Earliest date on or before promise | No warning |
| `conflict` | Promise before earliest date | Private warning or correction |

For example, a promise of `2031-10-12` and an earliest date of `2031-10-15` produce an interval of three calendar days. The warning carries `shipment.doc`, `shipment.version`, `shipment.days` and two objects `earliest` and `promised`, each with `date`, `author` and `event`. The ordered evidence list is the formal version, earliest event and promised event regardless of arrival order.

Warning and field update commit together. The task does not spend budget while waiting. A correction supersedes the old warning. A resolved conflict, withdrawal, cancellation or authority loss invalidates previously returned content. Treat a withdrawal as an instruction to discard stale content. Only a fresh check can distinguish agreement from missing information. A new formal head requires two fresh confirmations. No order changes, customer communications or ERP writes occur as a result of a warning.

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

## Managed release workflow

[Coordination](../../office_coordination.py) uses the same authenticated API. A [local rule](operations.md#managed-documents-in-schema-4) binds an empty target to one purpose, its recipient and reviewer teams and 1–8 field dependencies. Each dependency has a short slot name, a source document, a topic, one releasing team and an optional fixture connector. Authorisation is checked independently at both ends. The target permission for receiving fields is membership in the recipient team, read and at least one of edit or publish. A reviewer also needs the named reviewer role and publish. A source steward must belong to the configured source team and hold read and publish on that source.

| Operation | JSON request | Use |
|---|---|---|
| `release.open` | `{"template":"d","title":"Next case","nonce":"c1"}` | Creates a new empty document with the same rules in the same project. Requires the reusable flag, read, publish and grant on the template and both target roles. Returns `doc`. New documents start with normal creator permissions only. No inherited bytes, shares, approvals or releases. A derived document cannot itself be reused. |
| `handover` | `{}`, optionally `after` and boolean `include_released` | Returns `items` and a nullable document cursor `after`. At most 32 items per call. A document's actions stay together. Refresh from the beginning for a new live view. Calling this never acknowledges or sends anything. |
| `basis.inspect` | `{"doc":"d","slot":"date"}`, optionally [`delivery`](#delivery-review) | Source steward only. Returns the effective decision status, purpose and current authority to prepare an [optional field-scoped consent](#inspecting-a-release). |
| `basis.decide` | `{"doc":"d","slot":"scope","source":"s","version":"v","event":7,"expected":0,"active":true,"expires":2000000000,"nonce":"c2"}` | A steward selects the exact current confirmed field. Use the identifiers from that steward's current handover and verify with `field.get`. Returns `decision`, the new change number. The actual expiry is finite Unix time in seconds, after now and no later than current authority. |
| `comparison.get` | `{"doc":"d","comparison":"shipment","ref":"<personal item ref>"}` | Expands a single current alert. See [early coordination](#early-coordination). |
| `basis.get` | `{"doc":"d"}` | Returns the target head, purpose, entity, ordered inputs and a nullable `basis` digest. Each input contains slot, source entity and state. Only `released` entries contain value and expiry. With any input waiting, there is no usable digest. |
| `release.branches` | `{"doc":"d","head":null}`, optionally `before` | Supply the observed formal head or null for a new case. A changed head returns 409. Returns up to 32 visible active draft IDs with `mine` and state, and a nullable `before` cursor. Only a reviewer with history and publish can list other authors' drafts. An invalid or invisible cursor is rejected. |
| `basis.scope` | `{"doc":"production","slot":"qa","target":"quote","output":"date"}` | An authorized source steward checks a specific provisioned onward destination. The reply names the destination, slot, topic, entity, receiving team and purpose. It contains no source content. |

### Inspecting a release

`POST /api/basis.inspect` is a read. The caller must currently belong to the registered source team and hold both read and publish on the source. For a local [registered record](operations.md#office-git-records-in-schema-7), start from `handover`, including `include_released=true` to look up a quiet decision. Confirm the precise source head and value with `field.get` before consenting.

- The reply contains `doc`, `slot`, `purpose`, receiving `entity` and `recipients`, `source`, `topic`, current `version`, current confirmed `event` or null, latest decision number `expected` (initially zero), `state`, `reason` and `anchor`. The optional `policy` gives the registered identity and both field lists. The operator defines those lists. A client cannot supply them to the inspection or approval endpoint.
- A non-null `anchor` here has exactly one key, `record`. When the issuer explicitly agrees to the displayed scope, copy the returned anchor and exact identifiers into `basis.decide` together with `active=true`, a finite expiry and a new nonce. The server recomputes the check. Never put `policy`, `state` or a caller's claim of equivalence in the command. Omitting the record anchor selects ordinary approval of just this version. Never silently downgrade a failed scoped request. An opted-in decision cannot authorize `onward`.
- `current` covers the approved version. `retained` means an existing release is still usable on its original terms. The original expiry is returned for both. `waiting` means the release is unavailable. Reasons include `undecided`, `withdrawn`, `expired`, `authority_changed`, `new_version`, `changed`, `unverified`, `restored` and `evidence_unavailable`. A previous success does not override this state.
- With source history permission, `last_check` for a local scoped decision can show `previous`, `version`, `at` and `outcome` for its latest automatic comparison. `fields_changed` is available only if both versions can still be checked. A missing list is unknown. This record can precede the latest head if continuity stopped. It cannot grant access. The endpoint never returns the underlying values.
- The delegated ERP path still uses `erp.check` to prepare a decision. Only its bound issuer session can inspect a retained ERP check's old and new revision and sequence numbers here. No ERP grant can be issued by this endpoint.

`basis.get` reports `scope="registered_fields"` for an available local scoped input. Its basis stays bound to the original release, version and field event. The consumer does not learn about unrelated edits, the other field names or the source history. An inherited decision creates no new confirmation. On the new head `field.get` can therefore be waiting and the issuer's `event` and next `anchor` can both be null while an earlier limited release remains effective. Withdrawal still works by decision number.

### Source and recipient actions

A source action identifies the target document, receiving entity and team, purpose, slot, source ID, topic, version, event and previous decision. `confirm` means a current formal field is missing. `decide` means a human decision is due. Use `include_released=true` to see existing `released` actions. If a connector is configured, `sync_source` requires an online fixture with the correct project and the steward's current cursor. Use `sync.status`, `sync` and a fresh `handover`. Include the returned `anchor` object with exactly `revision` and `changed` in a positive decision. A different revision, or going offline and online at the same revision, invalidates the release. The steward must check the field again.

A new decision always uses the previous `decision` as `expected` or zero before the first decision. To withdraw just this use, supply `active=false`, the latest `expected`, the same document, slot and source, null for version, event and expiry, and a new nonce. Omit the anchor or set it to null. A retry with the original nonce returns only the original receipt. It cannot reinstate a superseded permission. A source-wide correction via `field.set` affects every case using that field.

Recipients may see `coordinate`, `await_inputs`, `prepare`, `await_draft`, `review`, `await_review`, `publish`, `await_publication`, `recheck`, `correct_delivery` or `check_receipt`. The list includes at most one primary target action per case. Separately configured comparison items can coexist with that action. Uncertain delivery takes precedence over correction, which takes precedence over internal work. `affected` lists missing or changed slot names where available. When authority over a review changed, this list can be empty. The action is a prompt to inspect current records. A concurrent change can invalidate it.

### Early coordination

The optional [comparison policy](operations.md#order-comparisons-in-schema-8) applies only to existing recipients with read and either edit or publish on the target. Each check also requires membership in its routing team. Joining a routing team never grants access to a case, a file or a source. It does not hide fields already released through `basis.get`.

- `handover` and `briefing` can include `comparison` with the registered identifier and `coordinate` or `check_inputs`. These start at priority 2, after receipt checks and corrections. A voluntary [follow-up](#voluntary-follow-up) can lower the urgency of a `coordinate` pointer in the personal briefing. The same case can still need unrelated inputs. The ordinary ERP conflict item has no `comparison`.
- `basis.get` includes a `checks` array only when at least one check applies to this caller. Each entry has `id`, `kind`, `need`, `supply` and `state`. Missing or inaccessible inputs give `waiting`. Valid, sufficient data give `aligned`. A `conflict` carries `days_late` (integer) or `shortfall` (decimal string) and `unit`. An `unverified` pair has a `reason` of `invalid_format`, `different_sku_or_unit`, `nonpositive_request` or `review_required`.
- Use `comparison.get` with the caller's own `briefing` entry. The server checks the actor, personal mark, routing, document epoch, current source decisions and all required permissions again. It returns one entry and, for a confirmed conflict only, `values` keyed by the two slot names. A changed or resolved pair invalidates an old reference. Wrong references return 409 on a visible rule. A denied or absent route returns 404. A malformed reference returns 400. Discard any partial body.
- Alerts are computed on a read, including a waiting briefing. They do not trigger an external send, place a hold or grant review authority. No alert can also mean that evidence is missing. The original target workflow remains authoritative.

### Delivery review

A [registered dispatch rule](operations.md#delivery-review) may accept one additional disclosure from a materials pair or a stock pair. The signal means the receiving desk should recheck its own shipping date. It says nothing about the actual ship date or whether a customer has been notified.

1. Each input steward uses `basis.inspect` on the existing prerequisite job. Add `"delivery":{"target":"dispatch-job","dispatch":"shipment","check":"parts"}`. All three identifiers are required. No recipient can enumerate possible targets here. The authenticated steward must be able to read and publish the source and belong to its issuing team.
2. Present the complete `shared_offer` with the original decision. Its `use` is `delivery_review_v1` and `disclosure` is `review_delivery_only`. It names the source job, check, kind, side and slot, target job and dispatch check, target project, entity, purpose, recipients, routing team and audience. Materials include `allow_days` as a decimal string. The policy digest `scope` and approval digest `approval` bind the use to the registered route and the steward's current confirmation and predecessor decision. They are consistency checks. The actual decision requires an authenticated request under current rights.
3. Only after explicit consent, echo this object unchanged as `shared` in a new positive `basis.decide` on the **source** job. Include the exact confirmation and scope the person approved. A slot can authorize one extra use at a time. It cannot also select an onward use. A stale approval requires a new inspection and decision. When present, `shared_approved` describes this one slot only. The other side of the pair must independently authorize the same destination. A new ordinary decision without `shared` removes the extra use. Withdrawal removes the underlying release as well.
4. The recipient needs read, discover and either edit or publish on the dispatch job, its recipient role, the check team and the additional watch team. Only a live, aligned pair of local dates can receive a `review_delivery` task. An existing direct discrepancy takes precedence. A positive authorized result from any registered pair gives a single task per dispatch check. No negative verdict is inferred when evidence disappears.
5. `handover`, `briefing`, `workday.get` and the personal `flow.get` can carry the task. Its local fields are `doc`, `purpose`, `action` and `dispatch`. The personal briefing adds priority 2, change and ref. Use `workday.trace` with the matching employee, current revision, ref and any original horizon. It returns `kind="delivery_watch"`, `state="review_required"`, `operation="flow.get"`, the local doc, dispatch, supply slot and currently consenting local contacts. The ref cannot open a source record, initiate a follow-up, or reveal how many causes are active. If the view no longer matches, refresh it. Clearing one of two causes leaves the projection unchanged while the other still applies.

[Worked example and scope limits](../prytaneia/delivery-watch.md)

### Inventory-backed delivery review

The [synthetic inventory exercise](../prytaneia/inventory-delivery.md) uses an optional direct inventory prerequisite. A personal order preview never issues a release anchor. The two authenticated POST operations below refer to one registered assignment and do not contact the inventory provider to repeat a stock query.

- `delivery.inspect` takes `{"doc":"inventory-job","slot":"product","target":"dispatch-job","dispatch":"ship"}`. The demand confirmer and the assigned inventory employee inspect separately. The second person must use the login bound to the inventory read. Present the whole offer, including use, company, resource, exact sources and receiving job, dispatch, purpose, recipients, audience, disclosure, event, version, expiry ceiling, side and current decision. The opaque `pin` binds this person's previous decision and the current assignment. There is no quantity, source token or other person's choice in this view.
- `delivery.decide` takes the same four identifiers plus the current `pin`, an explicit boolean `active` and a caller-generated `nonce`. Issue only on this employee's instruction. A positive decision approves just `review_delivery_only`. Use a fresh inspection and `active=false` to withdraw. A successful response names the recorded `decision`. Reusing an accepted nonce with identical arguments can return the original receipt while access remains current. It cannot restore an old decision. Reject changed content under the same nonce.
- Each decision is specific to the grant, confirmed demand and selected dispatch. A read can be authorized before the preview. The source can expire earlier than the offer. An obsolete pin or expired observation requires a new inspection, and missing or unauthorized assignments are hidden. No model-supplied user or permissions are accepted.
- The authorized employee uses the existing `workspace.read` once and `erp.check` for the original scope. Only a comparable, witnessed shortfall in this mode adds decimal strings `required` and `shortfall` alongside `data.quantity` and `data.unit`. An unknown quantity remains unverified. A lost response is never permission to repeat the job. Use the original receipt if still available or refer the open question to a person.
- The designated recipient reads the standard `review_delivery` entry in their own workday. Trace only with the same current workday revision and item reference. Refresh the day after a 409. The entry discloses neither cause nor the number of sources. Withdrawing a single reason must leave an independent current reason intact. No warning guarantees a date or the absence of risk.

### Joint supply review

An isolated host can register `{"doc":"inventory-job","supply":"product"}` as a direct prerequisite. Do not register the same slot twice. The separate `supply_delivery_v1` offer keeps the original two opt-ins and `review_delivery_only` disclosure. The existing workspace job accepts no calendar, quantity, actor or substitute override. A stock-only issuer cannot serve this job.

The private `erp.check` for a current, comparable result can additionally return `"supply_review":{"state":"forecast","planned_on":"2030-01-01","reasons":["production","stock","substitution","transit"],"advisory_only":true}`. States are `ready`, `forecast`, `blocked` and `unknown`. A missing candidate date is null. This is the first feasible cutoff under the supplied plan, before the dispatch team's own promised and earliest dates. An expired proof, rejected scope or lost confirmation has no usable result. Missing stock evidence remains unverified. Never replace it with zero.

The [joint review](../prytaneia/supply-risk.md) checks dispatch dates locally. A risk does not disclose its cause to sales or issue a release anchor. No new endpoint or external action is enabled.

### Multi-order delivery comparison

The local [schedule exercise](../prytaneia/multi-order-scheduling.md) uses a dedicated group and the `supply.schedule.v1` plan. Each order needs two current `schedule_dates_v1` releases and a distinct `prytaneia.delivery.schedule` approval at the private read port. The trusted host binds all members with `schedule_plan`. Each reader inspects their own `schedule_options` offer before passing its unique pin through `accept_stock` on `workspace.read`. Ordinary inventory checks and single-order reviews cannot supply that consent.

Only coordinators currently authorized across the whole group receive a `workday.get` signal. Supply that signal's ref and the current revision to `workday.trace`. The `schedule` preview contains the conflicting resources, per-order dispatch dates, effects of moving another order first and the search completion flag. Dates use the confirmed local windows. A null day is unresolved. `search_complete=false` limits the comparison to alternatives already found. No operation here reserves stock or changes a production order. A lost response remains unknown until resolved by its original receipt.

### Ordinary local notices

For documents outside managed release plans, the authenticated delivery fixture reserves a notice by original actor, document, formal version, destination, purpose and exact payload. A second approved proposal matching an in-flight, unknown or delivered notice returns 409 from `deliver`, even with another nonce or expiry. The reservation and dispatch intent share the same SQLite transaction. A proven `not_submitted` outcome does not reserve the notice. This rule does not compare text semantically or merge different employees' proposals.

Keep the original proposal ID. A fresh approval cannot resolve a missing receipt. Only an unknown outcome may be reconciled. The original actor needs current read, download, edit and publish permissions before receipt lookup and at settlement. Ordinary notices require an unexpired proposal and the original version still at the head. The separate managed delivery checks below retain their full scope. See the [local notice and SDK rehearsals](../prytaneia/notification-receipts.md).

### Review, publication and settlement

1. Read `basis.get` and the intended candidate. For a managed target, pass the exact returned digest in the additional `basis` field of `review`. The branch state moves from `unreviewed` to `reviewed`. A superseded proof produces `recheck`. A fresh confirmation, even with the same value, has a new identity. Use a new draft for a new review. The original review remains recorded.
2. `publish` still requires the expected parent and an explicit reviewed draft. The publisher must be on the receiving team. Managed documents refuse direct `restore`. To bring historical bytes forward, submit them against the current head for a fresh review. Existing reads, history and downloads retain the original document permissions.
3. Only a configured output in an enrolled project may use the local delivery fixture. Specify its exact purpose. The proposal digest includes the evidence digest. Preview, approval and dispatch all check the current source releases, reviewer and document authority. `fixture:restricted` remains unavailable for ordinary approval. The fixture attachment cap remains 2 MiB.
4. An outstanding dispatch or unknown result blocks another dispatch for the case. A different proposal cannot repeat delivery of the same version to the same destination. After a successful dispatch, a change of basis requires a new reviewed version and a separate correction. A mere internal publication cannot clear an outstanding correction.
5. `reconcile` only matches an unknown proposal to an independently read local receipt with exactly the expected packet digest. For a managed case, this lookup can outlive expiry or a head change. It requires its original actor, recipient membership, current read, download, edit and publish, plus history for an old version. It cannot send or restore access to a source. If the original receipt cannot be verified, the outcome stays unknown. No automatic retry is available.

These operations share the single writer, session checks, nonce receipts and response guard. Rule creation is an offline privilege. Neither a model output nor arbitrary uploaded text grants permission. An approved field is a human assertion about a version. Inspections and review cannot establish that an arbitrary attachment accurately quotes that field.

## Shared order checks

A shared check is optional and requires [an installed pool](operations.md#shared-work-in-schema-9). Plain releases only serve the target. If an input participates, the current source steward sees `shared_offer` in `basis.inspect`. This object binds `doc`, `slot`, `side`, `kind`, `team`, `recipients`, `purpose`, `project`, `entity`, `pool` and the applicable `sku` and `unit`. Approve only by echoing the complete object as `shared` in the positive `basis.decide`. A current decision also exposes `shared_approved` to the steward. Reject malformed, mixed onward, stale or different scopes. Withdraw in the ordinary way, omitting both optional scopes. Each input of each order needs its own consent.

A joint hint is available in `briefing.items` after considering all visible pages. The `coordinate` item carries `shared` (the check kind), `orders` (visible documents), an example `doc`, `purpose`, `priority`, `change` and the personal `ref`. POST `shared.get` with `{"ref":"<personal item ref>"}`. The current authorized result contains `scope="visible_releases"`, `purpose`, `kind`, `orders`, `distinct_demands` and `demands`. Each demand includes its own `orders` array of `doc` and `comparison` pairs. Stock returns `sku`, `unit`, `requested`, `available` and `shortfall` as strings, with `quantity` per demand. Date checks return `available_on`, with `needed_on` and `days_late` per affected demand.

The actor needs the rights for each individual comparison and discover access on every included document. A missing, expired or foreign contribution cannot complete the join. A reference may fail with 404 after a shift mark, withdrawal, new evidence, membership change or loss of rights. Refresh the personal briefing. Do not treat absence as proof of stock or capacity. There is no reservation or automatic resolution.

## Voluntary follow-up

For an opt-in inventory cue see [cross-shift stock reviews](#cross-shift-stock-reviews). The following comparison contract applies only to a live `coordinate` item in a personal `briefing` with a `comparison` or `shared` key. The caller needs current comparison routing, document discovery, recipient membership, read and either edit or publish on every target in the selected item. A general ERP conflict, unverified input or missing release cannot be taken. There is no assignment by a supervisor and no user operation to certify resolution.

| POST operation | Required JSON keys | Effect |
| --- | --- | --- |
| `followup.preview` | `ref` | Read the selected item and its current `pin`, `jobs`, `state`, `audience` and `handler_on_take`. Show the disclosure and ask the person to choose a review time. |
| `followup.take` | `ref pin check_at nonce` | Volunteer on `open` or `due`. Returns a private `case`. Use a future Unix time in seconds strictly before the applicable permissions and both releases on every affected job expire. |
| `followup.wait` | `ref pin doc slot nonce` | The current handler identifies one `need` or `supply` slot listed in the preview for that document. The handler can change which one they are waiting for. |
| `followup.resume` | `ref pin nonce` | The current handler resumes work before the deadline. Wait and resume return the same `case`. Neither extends the deadline. |
| `followup.release` | `case nonce` | Withdraw one's own commitment, even after losing access to the documents. Returns `released` with that ID. No work is completed or reassigned. |
| `followup.mine` | none | Private newest-first page of up to 32 `case`, `check_at` and `state` entries. Send the returned `before` cursor on the next read until null. A lost route leaves only the owner's reference, time and `unavailable`. |
| `followup.get` | `case` | Owner only, with fresh rights. Check the original comparison, current deliveries and current evidence. Losing the route or presenting someone else's ID yields 404. |

Keep the personal `ref` for the same evidence until the view changes. A shift mark invalidates the link. A `pin` also binds the perspective, consent scope, prior take and every wait, resume or withdrawal. Refresh it on each new operation. On lost response retry the exact original request with the same nonce. A stale operation can receive 404 or 409. Refresh the current view before deciding what to do next. Replaying a receipt does not reinstate a past volunteer.

A volunteer permits their identity to be displayed on expanded previews of this exact problem to eligible coordinators until release, loss of scope or the review time. The actor's `case` stays private. A wait can disclose still-current contact offers on that one input to its authorized audience. It grants no access and performs no send. It may have no eligible helper. Returning after a routing change does not reinstate old consent.

While active, `briefing.items[].followup` includes only `state`, `mine`, `can_help`, `check_at` and a personal `revision`. The handler retains band 2 during `handling`. During `waiting` only coordinators who can also supply the selected input retain band 2. Other observers still have the item in band 4. The handler's own workday separately flags a check due before return. At `due` all eligible observers see band 2 again and anyone eligible may volunteer with fresh confirmation. Order-specific checks and all receipt, correction and review duties remain independent. The optional ranking input excludes the follow-up object.

A private read distinguishes the following outcomes.

- `handling`, `waiting` or `due` describe a continuing conflict on the original inputs. `changed` means the conflict still exists under different decisions. `scope_changed` means the active group has changed. Neither extends the old commitment to new work.
- `unverified` includes missing approval, insufficient group evidence or an unconfirmed pair. `released` and `superseded` describe responsibility only.
- After alignment, `check_receipt` takes precedence over `correct_delivery`. The former requires clarification of a delivery. The latter means an old local delivery still needs correction. `jobs[].delivery` reports individual outcomes, including `none` when there was no delivery. Urgent receipt work also stays in the ordinary handover during a conflict.
- Only `verified` returns a `proof` digest. It identifies this case, current paired approvals and applicable local receipt digests. It proves only the comparison under current evidence and the applicable delivery checks. It never reserves stock, certifies physical fulfillment or authorizes a new release. Re-read after changes. Old proof digests do not grant access or guarantee a future outcome.

See the [worked example](../prytaneia/followup.md) and [migration](operations.md#follow-up-in-schema-11).

## Cross-shift stock reviews

This opt-in covers a live `coordinate` item with `inventory="combined_shortfall"` **and** `reviewable=true`. A plain shortage grants no follow-up. [The host protocol](../prytaneia/stock-handover.md) requires approval to retain a personal task and compare a later reading. The host and each source approve the same complete group. All operators confirm separately.

| POST operation | Required JSON keys | Contract |
| --- | --- | --- |
| `followup.preview` | `ref` | Returns `kind="stock_review"`, `jobs` with target `doc` and `slot`, `audience="current_stock_coordinators"`, `handler_on_take`, `state` and a personal `pin`. Show the disclosure before anyone volunteers. |
| `followup.take` | `ref pin check_at nonce` | On `open`, `due`, a materially `changed` gap or another person's `offered` case, take responsibility in one transaction. Use a future Unix time in seconds strictly before losing any coordinating permission. The stock reading may expire sooner. Returns a private `case`. |
| `followup.handoff` | `case pin nonce` | Use the current owner's `handoff_pin` from `followup.get` as `pin`. Returns `{"offered":"<case>"}`. Keeps the owner until someone else takes, the owner releases or a verified check is acknowledged. Accepts no assignee. |
| `followup.get` | `case` | Private live outcome. While open, shows the target references. An unverified or continuing issue includes `due` and `offered` flags. Only an adequate complete reading returns `proof`. |
| `followup.finish` | `case proof nonce` | Only the volunteer can acknowledge the current complete reading. Returns `{"reviewed":"<case>"}`. It closes this review only. A renewed shortage can start another. |
| `followup.release` | `case nonce` | Withdraw an outstanding personal commitment, including after loss of access. A still-live group becomes available again. No assertion about inventory. |
| `followup.mine` | none | Normal private pagination. Authorized rows include `kind="stock_review"`. Lost access leaves only the reference, review time and `unavailable`. |

A taking employee agrees to disclose their name in previews of that same scope to currently authorized coordinators until the check time or earlier release, replacement or loss of access. Other employees never receive the private case ID. An ordinary handler has priority 2. Colleagues retain the item at priority 4. A changed gap, offer or due time restores priority 2 for all currently authorized coordinators. The holder can offer even without current stock proof. Taking always requires a fresh, complete shortage. `followup.wait` and `followup.resume` cannot designate a stock supplier.

Without a live match, only the owner with continuing rights sees a private `review_inventory` cue. `inventory="unverified"` means a recheck is needed. `inventory="verified"` invites acknowledgment while sufficient evidence lasts. The trace yields `kind="stock_review"`, `operation="followup.get"` and the case. A verified reading that expires before acknowledgment returns to unverified. Final outcomes are `reviewed`, `released` and `superseded`. None changes a quote, reserves stock or certifies delivery.

Refresh after 404 or 409. Each new decision needs a fresh view and a new nonce. Recover an uncertain Office command by looking up the case or using the **identical** command and nonce. Never retry a claimed inventory read on this basis. A later result must satisfy its own independent approvals.

## Explicit onward use

The optional `onward` in a positive `basis.decide` must equal the full six-field reply of `basis.scope` for the precise next document and slot. Omission limits the decision to its original use. A negative decision carries no onward scope. A cloned case is a new destination. New consent after a review changes the basis and requires a new reviewed version.

For a managed input, the original source stewards must **all** have approved that same onward destination when the first document was reviewed. The intermediate steward must hold read and publish, belong to the input team and the intermediate reviewer and recipient teams, and have confirmed the intermediate field personally on that published version. Only the resulting field may be released. Its expiry cannot exceed the earliest original release or review deadline. A direct or indirect dependency that becomes stale makes the affected field unavailable on the next read. Every consequential step rechecks the chain, with a second time check at commit. Existing independent document rights still apply to archived versions.

An issuer's `handover` can show `await_upstream` or `await_issuer`, and a `valid_until` limit for a derived input. A positive decision with onward scope is visible to its current source stewards on `include_released`. Use [the worked example](../prytaneia/continuity.md) and [the program](../../qa_continuity.py) for exact call order.

## Named branch review

Use a workspace draft already submitted to a managed document. Supply the current basis from `basis.get`. References never transfer document, history or workspace rights.

| Operation | Body fields | Effect |
|---|---|---|
| `review.invite` | `doc, draft, reviewer, basis, expires, nonce` | Draft author requests a review. Returns `assignment`. One live request per draft. |
| `space.reviews` | `{}` | Lists personal pointers for the two parties, up to 256. |
| `space.reviews` | `assignment` | Returns current stage and revision, direction, counterpart, doc, head, draft, basis and expiry. |
| `review.respond` | `assignment, revision, response, nonce` | Reviewer may `accept` or `decline`. The author may `withdraw`. Refresh the revision after every state change. |
| `review` | `doc, draft, basis, assignment, nonce` | Completes an accepted request and records a real review in the same transaction. `publish` is separate. |

Both people must be current recipients with discover and read. The author needs edit. The other person must be in the review team and hold publish and history rights. Both must be able to open the draft under its original task scope. Use a finite expiry in Unix seconds no later than the current grants, any task deadline or the released evidence. A change to the formal parent, authority or required evidence blocks stale requests.

The reviewer sees `consider_review` then `review_assigned`. The author sees `await_response` then `await_reviewer`. A decline leaves a `choose_reviewer` pointer for the author only, while the request is still current and no successor exists. Changing assignees starts with a withdrawal or decline and a fresh invitation. A standard `review` without an assignment remains available to existing reviewers. A successful review closes pending requests. Reuse a command nonce only for the same operation and exact arguments. After a lost response, distinguish an original receipt from current status.

## Personal shift handover

| Operation | Request | Response and limits |
|---|---|---|
| `briefing` | `{}` | Returns the actor's current pointers, a private revision, the last mark time and their own currently visible work in the previous and current shifts. No field values or attachments. |
| `briefing` | `{"since":"<revision>","wait_ms":2500}` | An open read returns on a changed view or on timeout. Compare revisions. Up to 3,000 ms, one waiting call per actor and ten per service. An excess wait returns 429. |
| `briefing.mark` | `{"revision":"<revision>","nonce":"end-shift-1"}` | Records the exact view as seen. A stale or different person's revision returns 409. Retry the identical nonce and arguments to obtain the same receipt. This does not close work. |
| `briefing` | `{"advice":{"revision":"<revision>","order":["<ref>", "<ref>"]}}` | Optional untrusted ordering for the current read. Include every reference once and preserve the priority bands. No long wait, persistence, tool commands or side effects. |

Each item has a document, purpose, action, opaque reference, priority and change label. Source items also identify their slot. Use `handover` or other live, authorized endpoints for details. Change is one of `new`, `ongoing` and `changed` relative to this employee's last mark. Previously resolved or inaccessible items are omitted. Revisions and references are comparison values only. They confer no authority.

Receipt verification comes first, followed by delivery corrections, review failures, actionable work and waits. [ranking_input](../../office_briefing.py) restricts an optional local adviser's input to references, action classes, priority, change and revision. The caller retains the plain briefing on rejection. No model is invoked.

`previous` is null before the first mark. Thereafter it covers the interval between the two most recent marks, beginning at account history if there is only one mark. `current` covers personal document work since the most recent mark. Both show up to 64 recent document and operation counts, with `more` indicating truncation. Only documents still readable and discoverable are counted. Dispatch records an attempt, while the independent receipt determines delivery. A view above 256 open pointers refuses a partial mark. Use the existing paginated `handover` to inspect those cases. A shift mark does not acknowledge an inbox, settle a receipt, close a watch or accept an approval.

## Morning preparation

`POST /api/workday.get` with `{}` returns the live personal plan. Supply an optional future Unix time in `return_at` for a read-only preview. For ongoing preparation, include `return_at` when sending `briefing.mark` with the exact viewed **briefing** revision and a new nonce. A later mark without it cancels preparation. A workday revision and a briefing revision serve different purposes.

- `briefing` is the normal personal view, including `previous` and `current` activity. `reminders` adds the employee's current `review_release`, `check_expiry` and aggregated `check_intake` pointers when applicable. Use `basis.inspect` for the original steward, `basis.get` for recipients and `space.list` for private intake.
- `agenda` is ordered by urgency. Each row contains `action`, `priority` and `refs`, with the primary pointer first. Resolve pointers against the returned briefing items and reminders. A shared late delivery may combine several comparisons. The most urgent reference opens first, with the shared item first on ties. A branch request may combine only the ordinary review reminder for that same draft.
- `before_return` lists the particular refs due by the specified time, including expiring review invitations. Affected rows carry `before_return=true` and are promoted at most to band 2. Receipt checks and corrections stay first. `first` is the leading actionable ref, or null when only waits remain.
- `revision` covers the personal plan. `return_at` reports the explicit preview or the stored mark, possibly already past. The API always rechecks authorization. Discard truncated replies and refetch after conflicts. Preparation never acknowledges work, extends a release or sends a message.

See [the ten-person example](../prytaneia/shared-work.md).

## Job dependencies and contact consent

All seven operations below are local. They read the existing release rules and recheck current grants. Nothing follows names or links to open a session, alter a grant, call a model or send a message.

| Operation | Example JSON request | Result |
|---|---|---|
| `org.mine` | `{}` | Personal project and team identifiers plus the caller’s currently valid contact offers. Managed accounts also see their revision and [provider types](#personal-organization-and-connectors). No roster. |
| `contact.preview` | `{"doc":"quote","role":"recipient","slot":"dispatch","expires":1990000000}` | The caller, job, role, slot, purpose, job `entity`, `audience`, `audience_entity`, expiry and a `pin`. Check the audience before consenting. |
| `contact.offer` | `{"doc":"quote","role":"recipient","slot":"dispatch","expires":1990000000,"pin":"<pin>","nonce":"on1"}` | Same request scope as the preview. Returns an opaque `offer`. Replaces the caller’s previous offer for this exact role and slot atomically. |
| `contact.withdraw` | `{"offer":"<offer>","nonce":"off1"}` | Only the person who made the offer can close it, including after losing access. A retry of the original offer cannot reopen it. |
| `flow.get` | `{"doc":"quote"}` | A personal projection of nodes and edges. Read-only `revision` describes the visible result. |
| `workday.trace` | `{"revision":"<day revision>","ref":"<item ref>"}` | Resolve one item of `workday.get`. Repeat an explicit future `return_at` if used. For the leading actionable item take `ref` from `first` when non-null. |
| `impact.preview` | `{"doc":"order","draft":"<draft>"}` | Look forward from a source. Omit `draft` to list visible uses without a change forecast or publication pin. |

Replace all examples with actual identifiers, preview pins and a future Unix time in seconds within the current grant period. Identity comes only from the session. No name is listed by default. Contact visibility is independent of field approval. An employee can explicitly volunteer while a slot is waiting for a decision.

| Role | Who can volunteer | Who can see the name and expiry |
|---|---|---|
| `source` | A current steward with discovery of the exact source for this job and slot | Current receiving coordinators on this job |
| `recipient` | A current receiving coordinator for this job and slot | Current stewards who can discover that input. The audience entity can differ from the job entity |
| `reviewer` | A receiving coordinator in the reviewer group with history and publication rights. Omit `slot` or pass null | Receiving editors on this job |

These projections require document discovery at each end. Coordinators must be recipients who can read and either edit or publish. Stewards must be in the registered input team and able to read and publish that source. Managed sources also require membership in the upstream recipient and reviewer groups. An offer binds its business scope, both applicable permission epochs, the previous offer and any explicit withdrawal on that slot. Expiry, closing the offer, or losing its scope removes visibility. A revoked slot does not revive the old offer when reissued. Review contacts are document-wide. An invitation, its acceptance and actual review remain separate [named review](#named-branch-review) operations.

### Reading work and following links

`flow.get` starts at a managed receiving document. Its `work` node includes current head, personal role capabilities, input readiness, actions, volunteers and pending or declined handoffs visible to that participant. Check the normal command preconditions before an action. A slot shows its public label, source entity, `current` or `waiting` status, and consenting source contacts. Source keys, titles, topics and upstream links appear only where the caller is also an eligible source steward. A simple source node supplies document metadata and ends the traversal. A managed parent is expanded at most once. No raw field values or private workspace files travel with this graph.

`workday.trace` uses the workday revision, distinct from the briefing or flow revision. On a changed day, read the plan again. A contact change alone need not change that revision. The server resolves names afresh. The result kind is one of the following.

- `work` contains the personal flow for this job.
- `source` contains one route for this specific source duty.
- `shared` contains visible job and comparison identifiers for individual `flow.get` calls. Use `shared.get` separately for quantities.
- `inventory` resolves a `coordinate` item marked `inventory="combined_shortfall"`. The item gives the number of orders. The trace includes `jobs` (one `doc` and `slot` per target), positive decimal-string `shortfall`, `unit`, `preview_only=true` and `operation="flow.get"`. Request each flow separately for current contacts. No authority to reserve, release, assign, send or follow up accompanies the ref.
- `stock_review` resolves a private `review_inventory` reminder to `case` and `operation="followup.get"`. A live shortage uses the inventory trace above. Only an explicitly `reviewable` item can request a stock follow-up preview.
- `intake` contains a summary and points to `space.list`. It has no file names or item keys.

### Previewing the effect of publication

`impact.preview` requires discovery, read and publication rights on the source. An optional candidate must be a readable draft based on the current head. Each visible direct use gets a route. Additional downstream routes require an actual current second release, every necessary onward permission and separate current stewardship of the intermediate source. Routes expose the destination key and authorized purpose without its title, other inputs, content or delivery history.

- `visible_jobs` deduplicates destinations. `current_jobs` counts those with at least one current route from this source. `waiting_only` has none. These counts say nothing about other sources or global readiness.
- With a draft, only current routes get an `effect`. `unchanged` preserves an explicitly approved field projection. `changed` means a watched field differs. `unverified` means the closed record could not be verified. `version_bound` covers a strict direct release. `upstream` marks the second use relying on a replaced parent input.
- A job with any affected current route counts once in `recheck_jobs`. Other jobs with current routes count in `retained_jobs`. This forecast concerns the visible inputs. After publication read the actual job again to distinguish a pending review, a delivered correction or an unknown receipt.

For a guarded submission send `publish` with `{"doc":"order","v":"<draft>","expected":"<head>","impact":"<pin>","nonce":"publish1"}`. Use null for the first parent. The backend rechecks the actor, candidate, parent and visible uses in the same transaction as publication. If the pin is stale, refresh and consider the new forecast. A retry of a committed request must use the identical payload. Contacts and hidden uses do not enter the pin. All registered uses still obey the ordinary publication and invalidation rules, including those hidden from the publisher. Omitting the optional pin preserves the existing publication API. Neither path waives review.

These views return a conflict if a complete bounded response cannot be produced. At most 256 simultaneous active offers per principal or per job/role/slot and 256 reverse routes are supported. A changed checkpoint during a read triggers a comparison of the entire personal response. Unrelated writes can proceed without interrupting identical output. Discard any short response and re-read with the current session. See [the synthetic workflow](../prytaneia/dependency-map.md).

## ERP read contract

`erp.read` accepts only the `scope` key, for example `{"scope":"sample"}`. The ordinary service returns 503 because it has no provider. The [synthetic fixture contract](../prytaneia/erp-contract.md) covers strict projections, scoped access and revocation. Only an `observed` result carries a value. An authorized read with missing evidence can return HTTP 200 with `insufficient_evidence` or `review_required` and no value. Do not deduce shipment or stock from HTTP success. There is no external transaction path on this endpoint.

## Personal ERP checks

`POST /api/erp.check` is an authenticated read for the [scoped synthetic host](operations.md#delegated-checks-in-schema-6). The default service has no grants or provider. The only input is an opaque handle already assigned to the current local login.

```json
{"scope":"opaque-grant"}
```

The response has `synthetic`, `scope`, `resource`, `view`, `purpose`, `revision`, `data` and `status` as for `erp.read`, plus `valid_until` in Unix seconds. The observation is invalid at that instant. This limit can shorten when authority changes. The authorization restricts the purpose. The holder may inspect a current observation more than once.

When a release rule is bound, the reply also includes `target`, `slot`, `event` (the latest confirmed field event or null), `comparison` and `anchor`. An observed value can still be incompatible with the proposed promise. For a positive `basis.decide`, check that the target, slot and field event match the current handover. Require `comparison=compatible` and a non-null `anchor`. Pass the returned object unchanged. A [private drive preview](#personal-drive-intake) with `preview_only=true` always has a null anchor, even when compatible. Its sole key is `erp` with a lowercase 64-character hex digest. Respect `valid_until` and the current upstream and document limits. The other results, `conflict` and `unverified`, have a null anchor. Declining or withdrawing a release does not require another ERP fetch. A new grant always invalidates earlier approvals. By default a business revision does too, even if the affected value is identical.

For an explicitly configured [per-use check](operations.md#per-use-revalidation), the steward sees the names of the `dependencies` on a successful observation. The source supplies their counters privately. A new business revision always requires a new `anchor` for a new decision. Only an existing, live, direct release may continue without another human action after a recorded check of all its dependencies. The API cannot request this exception, specify the dependency list, supply a counter or issue a release on behalf of an employee.

A steward's `handover` points to `check=erp.check`. A `check_erp` action requests verification. A `coordinate` action requests human coordination. Recipients see only explicitly shared conflict labels within their existing target rights. A prior review or completed dispatch takes precedence. In that case `recheck` or `correct_delivery` can include `conflicts` alongside `affected`. Changed slots and confirmed conflicts are separate sets. An uncertain dispatch remains `check_receipt`. `basis.get` can include `unit` for a released stock requirement. No ERP sample or scope is transferred to the recipient.

When the local delivery intent has committed, the service checks authority again under the writer lock before reserving the packet for the local sink. A rejection at this point records `not_submitted` without calling the sink. Once reserved, bytes may already be on their way. A lost receipt still requires reconciliation. No automatic resend, remote recall or atomic cross-system transaction is claimed.

## Personal drive intake

These routes have been available since schema 12. A trusted host first binds the local employee session to a private, versioned folder grant. The default service does not contact a drive provider. An employee cannot attach a reader, enqueue a download, supply a path or pass a tool command over the network. Gateway authentication alone does not carry this personal session grant. Use `POST /api/<operation>` and the [normal JSON contract](#prytaneia-http-api).

| Operation | Required JSON fields | Optional | Result |
| --- | --- | --- | --- |
| `drive.mine` | none | `before` | Up to 50 currently accessible jobs, newest first, with `before` set to the next cursor or null. Omit it on the first request. Cancelled and retired jobs are excluded. |
| `drive.status` | `run` | none | `feed`, current `scan`, coverage, state, progress in pages or bytes, size, step attempts, error, revision and any admitted private item with its SHA-256. A complete scan does not imply any file was imported. |
| `drive.catalog` | `feed`, `scan` | `after` | Latest completed list for the indicated scan, with `coverage`, `not_seen`, `entries` and `next`. Pass non-null `next` as `after`. Up to 100 rows per call. |
| `drive.report` | `run` | none | Completed file report, including `original_sha256`, `format`, `disposition`, flags and any candidate fields. Treat all cell and page contents as untrusted input. |
| `drive.cancel` | `run`, `nonce` | none | Stop an open scan or retire a transfer and its private copy. A sealed scan cannot be cancelled. Owner withdrawal is a different operation. |

Entries have `remote`, `name`, `kind`, `bytes`, `edition` and `delta`. Treat `edition` as a directory hint. It does not authorize access or prove file contents. Only `directory` coverage permits operator selection. A `recent` list is for discovery only. A new or incomplete scan can return 409 for stale cursors or attempts to use the old catalog. Recheck the current scope before continuing. Expired, missing and unauthorized objects are unavailable. `space.get` uses the same current permission for these private files. A personal job ID, an object ID or a hash never grants access by itself.

Keep separate the progress states `page`, `read`, `assemble`, `inspect`, `complete`, `cancelled`, `retired`, `blocked` and the reading dispositions `candidate` and `review`. In particular a successful inspection may require human review. There is no automatic publication. See the [operator and recovery guide](../prytaneia/office-pipelines.md).

## Personal organization and connectors

`POST /api/org.mine` still takes an empty JSON object. A managed employee additionally sees a positive integer `staff_revision` and a list of `connections`. Each entry contains only `team` and `provider` (`wedrive` or `inventory`). The list describes assignments. It does not confer access or show upstream account identifiers, other employees or credentials. Unmanaged accounts keep the original shape.

A changed assignment invalidates existing local logins and the previous gateway revision. A new gateway bearer must include the exact signed integer claim `staff_revision` for managed users and omit it for unmanaged users. Inactive subjects cannot log in. Re-read the projection after sign-in. Discard cached private reports on authorization loss. There are no employee routes for managing the roster, issuing credentials or submitting URLs.

An authorized host can fetch directory pages or the selected original and run a single inventory preview. `drive.report`, `space.get` and `erp.check` retain their personal scope. A visible `coordinate` item never transfers a source grant. A subsequent `check_erp` asks the current steward to obtain new evidence. `await_inputs` tells a downstream desk to wait for a decision. `decide` still requires the regular authorization and release process. The preview itself cannot satisfy it. See [the five-day exercise](../prytaneia/workweek.md).

## Enterprise workspaces

The [employee login and read contract](../prytaneia/enterprise-workspace.md) is opt-in. A trusted client sends the access token on every call, including the four commands below. The service does not issue a replacement bearer to the caller. Reopen after service restart. Treat all identifiers as opaque.

| Command | JSON body | Successful result |
| --- | --- | --- |
| `workspace.open` | `{}` | `session`, `principal`, `staff_revision` and `expires` in Unix seconds. Repeating a current admission returns the same binding. |
| `workspace.jobs` | `{}` | `jobs` lists this login's outstanding read offers. An entry contains `job`, `run`, `operation` (`directory`, `file` or `inventory`), `expires`, `scope` (null except for inventory) and the maximum `steps` for that offer. An opt-in inventory job also carries `stock_review`. |
| `workspace.read` | `{"job":"<handle>"}` plus `"accept_stock":"<pin>"` only for a joint review | The claimed entry. The scope and run identify where to check the result. The employee cannot set parameters, increase a budget or approve a new attempt. |
| `workspace.close` | `{}` | `{"closed":true}` for this login. Later requests using that grant fail. |

For [cross-shift use](#cross-shift-stock-reviews), `stock_review.use` is `stock_followup` and `discloses` includes two additional entries, `personal_review_targets` and `recheck_status`. Display the complete purpose, team and disclosures. If the client cannot offer this explicit decision it must not claim the job. The same per-job confirmation checks below apply to both uses.

For a one-time [combined stock review](../prytaneia/stock-groups.md), show `stock_review.use` (`combined_shortfall`), `team` and `discloses` (`targets`, `shortfall`, `unit`) to the operator before each read. Use that job's `stock_review.pin` as `accept_stock` only on explicit acceptance. The value binds this login, job and set. It conveys no right to other employees' records. A missing or mismatched confirmation returns 409 before claim. Supplying one to an ordinary job returns 400. The server never upgrades a previous single read.

`workspace.jobs` and `workspace.read` require an installed [trusted read port](../../office_read_port.py). A job is consumed on claim even on interruption. Rechecking a claimed, unknown or foreign handle yields 404. An expired or changed source may also yield 403 or 409. For an incomplete or missing response check `drive.status` or `erp.check` before taking any further action. A successful step may leave work pending. It never publishes the file, changes stock or authorizes an external effect.

No successful result is cached for authentication. A service outage can return 503 without closing the login. A denial can return 401 and require a new authorization. A caller that loses permission during a download can receive an incomplete body even after status 200. Check the entire declared length, discard partial bytes and reacquire authority. See [operation and recovery](operations.md#enterprise-login-and-read-only-delegation).

### Subscribed employee sessions

An issuer configured with `revocation_stream` adds a [withdrawal check and independent inventory proof](../prytaneia/service-recovery.md) to the same four commands. Ordinary reads keep their existing request fields. Only the trusted operator configures these services. Do not send provider URLs, approval material or withdrawal notices to the employee API.

- A failed owner synchronization invalidates existing in-process admissions and unclaimed offers. After recovery, repeat `workspace.open` with a valid credential. A withdrawn session remains denied even when token inspection still reports active. Recheck status before requesting a fresh job.
- A preview may be rejected for missing rights, mismatched evidence, a lower or disputed version, or an unavailable service. A 409 on a disputed inventory revision calls for a higher confirmed revision. A 502 or 503 provides no usable stock confirmation. No status code makes the claimed offer reusable.
- A client must verify the whole declared length before using a response. The server checks local authorization before sending headers and before each 16 KiB chunk. Revocation cannot retrieve previously delivered bytes.
