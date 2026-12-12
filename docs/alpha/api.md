# Workbench API

The [route table and dispatcher](../../office_web.py) are the canonical request-field contract. Use the browser over the local gateway or an explicitly provisioned synthetic session. Office derives the principal from one bearer token. Do not send an actor in the payload. Each call uses POST, a fixed content length and a JSON object. Unknown or duplicate fields are rejected. Body reads and downloads have separate rights.

| Employee workflow | Operations in order | What commits |
| --- | --- | --- |
| Register and publish a file | `create`, `draft`, `review`, `publish` | Publication checks the reviewed candidate and expected parent in the head transaction. A stale parent receives a conflict. |
| Inspect a version | `list`, `read` or `download`, `history`, `diff` | Each operation checks current rights. Unauthorized entries and counts remain hidden. |
| Request access | `access`, then an authorized grantor uses `requests` and `decide` | An access request conveys no permission until granted. |
| Follow a changing source | `watch`, `task`, `inbox`, optionally `cancel` | Central records the task's dependencies and validates its evidence again before delivery. |
| Work in private | `space.put`, `space.list`, `space.get`, optionally `space.draft` | Copying a source-bound item into a draft rechecks its source under the draft transaction. |
| Propose a synthetic delivery | `propose`, `preview`, `approve`, `deliver`, `reconcile` | Approved bytes and source versions are checked at effect time. Uncertain delivery requires reconciliation. |

For example, an authenticated client sends `POST /api/list` with `{"project":"atlas"}` using its actual project identifier. The response contains only document metadata that this principal can discover. Sending `POST /api/health` with `{}` returns the available compute mode. Per-tenant queue depth is withheld from employees. The workbench script demonstrates each method on the same origin without exposing the session token in a URL.

Opaque identifiers link requests, work and versions. Mutations that specify a nonce use it with the same operation and identical payload when recovering a lost acknowledgement. A changed payload is a conflict. A read after withdrawal, even one using an earlier identifier or receipt, rechecks authority. Clients must discard truncated streamed responses. The local reference and model-off modes keep all formal file operations available. See the [operator procedure](operations.md) for session setup, backup and recovery.

## Task-scoped deterministic batches

`POST /api/batch` takes the task number, `intent="read"`, an expiry within five minutes and 1–8 typed calls. The task owner's active authority and the selected formal version apply to the entire batch. A latest task follows the current head. An exact task keeps its registered version. When that version becomes historical, even a caller who can read today's file needs history access to keep using the pinned task. A pending fact may prevent generation while still allowing a deterministic document read.

In a batch, `head`, the title search result's `head`, `read` and the reply's `version` all refer to the task's selected version. Use the human file browser for the live document head. A comparison needs a latest task, history permission and two explicit formal versions of that document, including the current head. Personal drafts cannot be supplied as comparison evidence. The exact sum accepts up to 64 decimal strings with up to 16 integer digits and eight fractional digits.

A changed task revision or lost authority rejects the whole result. Completed tool calls are recorded together at the final check, with both source version IDs for a comparison and no file source for arithmetic. This receipt confirms calculation under the task's authority. It cannot confirm network delivery to an employee.

## Session and commit order

A session must still identify the same person after the request body arrives, when admitting a write transaction, immediately before committing it and when reserving response bytes. Changes during staging can leave an unreferenced blob eligible for cleanup. A rejected transaction cannot create a version, a successful command receipt or a worker cancellation signal. Once SQLite commits, lost authorization prevents protected replies but does not undo the commit. A fresh authorized session can check the identical command using its original nonce.

An already authorized synthetic send requires a durable outcome even if its initiator's session ends. After the dispatch transaction commits, the service records only the observed receipt or an unknown result for that proposal. No user session is carried into background work. Unknown results do not authorize another send.

For a time-limited operation the write must also finish its final authority check strictly before expiry. An alternative longer grant may support the same action. A delegated grant cannot outlive either required right. Approving an access request cannot shorten an existing stronger direct grant. An explicit policy edit is a separate operation.
