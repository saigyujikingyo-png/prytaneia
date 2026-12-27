# Operate and recover the Prytaneia backend

## Local synthetic API

Use a Linux host with Python 3.10 or newer and SQLite. The authenticated service, provisioning commands and offline verification use the standard library. Keep runtime files outside the source tree. The [self-contained process check](../../README.md#直接验证后端) provisions fresh data and verifies delivery across a service restart.

To operate a separate synthetic service, start it in the foreground with inference disabled.

```sh
umask 077
R=$(mktemp -d)
mkdir -m 700 "$R/tmp"
export TMPDIR="$R/tmp" TMP="$R/tmp" TEMP="$R/tmp"
python3 -SB office_web.py init-demo --data "$R/office" --tokens "$R/demo-tokens.json"
python3 -SB office_web.py serve --data "$R/office" --port 8788 --model off
```

`office_web.py` retains the established entry point. It serves only the [backend API](api.md). The listener is on loopback, with no public index or login page. Obtain synthetic identities through provisioning. Never copy the token file into a request, ticket or source tree. Send only the caller's token in the Authorization header. Do not put it in a URL or the command line.

A local integration can check the service by sending `POST /api/health` with an empty JSON object under a valid session. It should receive `{"backend":"off","compute":{"status":"disabled"}}`. The root path returns a JSON 404. Use Ctrl+C to shut down and wait for a clean process exit before maintenance.

The off profile supports publication, explicit confirmations, version comparison, search, access decisions and workspace operations. Use `--model reference` for the deterministic generation fixture. `demo.py` preserves the older two-identity backend fixture in a separate database. Never expose the legacy port identities as employee authentication.

## Service boundary

Central alone holds the database owner lock. A second service on the same database is rejected. The authenticated API binds loopback, requires POST, verifies identity at emission and refuses origin or actor overrides. Backend callers need not supply an Origin header. If provided it must match the loopback Host exactly, with the HTTP scheme. Response chunks are 16 KiB. A byte already reserved or sent cannot be retracted. For a formal download, the service checks the session before every piece and checks the selected file again after any database change or applicable grant expiry. It holds the same verified descriptor through delivery and hashes each 256 KiB block again before sending its pieces. Other JSON responses can still be cut short by an unrelated authority event. Clients must discard incomplete responses and use their original nonce when checking an uncertain mutation.

The primary Linux service account owns a private 0700 data tree. No encryption-at-rest provider is bundled. Secure the disk and independent backup media, configure OS-level access and encrypted transport separately before real use. Never issue public links to the SQLite file, objects, or token file. History and event records are retained in this Alpha. Workspace values expire and an operator runs `gc` to reclaim them. Tell people to export valuable authorized work or request publication before its expiry. No employee activity ranking or raw HTTP body/credential log is generated. Model outputs, task objectives and formal content are themselves sensitive in the authority database.

Synthetic local sessions expire after eight hours. To rotate one, stop the service and run:
```sh
python3 -B office_web.py rotate --data "$R/office" --actor alice --tokens "$R/new-session.json"
```
Rotation invalidates the old local token. The optional gateway accepts a bearer signed with HMAC-SHA256 over the ASCII base64url payload. Base claims are issuer `office-gateway`, audience `galatea-office-alpha`, registered subject, session ID, not-before and expiry at most 300 seconds later. Managed subjects also require the current signed integer `staff_revision`. Unmanaged subjects must omit it. The service verifies all fields on each request. It never trusts a forwarded identity header. An operator must implement and verify the external identity provider, TLS termination, key delivery/rotation, replay and session revocation, and network access policy before any enterprise deployment. Forward a canonical loopback Host and trusted origin after boundary validation. See `office_security.Gateway` and `test_alpha_http`.

## Explicit import and external actions

An operator may inventory one selected regular file in an existing, separate, private directory. The manifest binds its name, size and hash. A changed file requires a new inventory. The import creates a private workspace item only.
```sh
python3 -B office_web.py inventory --data "$R/office" --approved-root "$R/import" --name plan > "$R/inventory.json"
python3 -B office_web.py import --data "$R/office" --approved-root "$R/import" --name plan --actor alice --nonce import-001 --manifest "$R/inventory.json"
```
For up to 100 explicit names per owner use `plan-import`, `apply-import` and `import-status`. See the [worked transfer](../prytaneia/intake.md). The selection JSON has one `files` array. The reviewed plan binds the actual owner, ordered names, sizes, hashes, directory and ledger. Plans are confidential and created exclusively with mode 0600. Keep the approved digest separately. Duplicate indices are zero based. There is no capacity reservation. Inspect estimated workspace, object and filesystem blockers and allow for staging and journal growth. The private items last 24 hours and their receipts survive cleanup. Expiry or a retry does not authorize publication. Reconcile before disposing of any originals.

These offline operations require exclusive database ownership. No recursive discovery or untrusted path is accepted. Manual upload and explicit publication remain available when the fake connector is offline. Text/structured extraction is bounded. Backend tools do not expose a shell, PDF processing, OCR, scripts, device mounts or network retrieval.

External delivery is disabled by default. `--enable-local-effect-fixture` allows only a private, local synthetic sink. The approved digest covers actor, approved version and attachment, destination, purpose, exact body and expiry. Restricted destinations block. A receipt loss becomes UNKNOWN. The authorized reconciliation operation compares independently stored sink bytes. Missing or different bytes leave UNKNOWN in place and never authorize a resend. Restart converts leftover in-flight sends to UNKNOWN. Real ERP/mail/Drive access remains outside this release.

## Backup, crash and rollback

Stop the serving process cleanly with Ctrl-C or SIGTERM for the offline command interface. During CLI service, a stop request sets a flag. The listener leaves its accept loop and drains admitted handlers before SQLite closes. Allow for active uploads and long polls. Verify the real process exit before handing ownership to another process. A lost response remains uncertain even after a clean shutdown. During application-driven backup the store lock coordinates copying and garbage collection.
```sh
python3 -B office_web.py backup --data "$R/office" --out "$R/backup-01"
python3 -B office_web.py restore --snapshot "$R/backup-01" --data "$R/recovered" --pin "$TRUSTED_MANIFEST_SHA256"
python3 -B office_web.py unfence --snapshot "$CURRENT_APPROVED_BACKUP" --data "$R/recovered" --pin "$CURRENT_APPROVED_SHA256"
```
Obtain the trusted current manifest pin independently. A hash calculated from a damaged or obsolete backup alone establishes no authority. Restore checks all objects and database bytes, then leaves the new directory fenced. Unfence compares the recovered database to a separately designated **current** policy snapshot before permitting service. If the original authority was lost and currency cannot be proved, remain offline for human resolution. There is no automatic promotion of a stale backup.

Version 0 is the original two-desk schema. The migration retains its tasks/facts/mail in their original realm and saves a pre-Alpha SQLite snapshot before the Alpha schema transaction. The authenticated backend will not execute legacy queued tasks. A rollback uses the untouched pre-upgrade backup with the appropriate previous code, offline and after operator reconciliation. Never downgrade an already migrated live database. GC has a grace period for unreferenced installed objects, takes the store lock and does not remove referenced versions. The RPO is the last independently verified backup and its policy checkpoint. No replication or real organization RTO is claimed.

## Compute and troubleshooting

The service continues to authorize and serve documents independently of compute. A registered dependency can wait for a missing head or fact. A worker that cannot fit mandatory evidence, loses authority, exhausts its budget or gets an incomplete model response cannot publish it as an answer. Review or narrow the objective, make the source available, or file a fresh task. Superseded messages link to the preceding entry and lose their protected body when no longer authorized.

Hestia uses [Muse Glimmer 1.5 30B NVFP4 split over two devices](../prytaneia/glimmer.md) for local synthetic integration. Start verified inference separately. Use `--model glimmer --http-synthetic-only --base-url http://127.0.0.1:PORT/v1` against that local process. The flag is an operator assertion. Only use a newly provisioned synthetic store. Omit served-ID, weight and budget overrides. Keep logs private. A plain API start uses `reference` and never boots the GPU service. Explicit Codex mode defaults to Glimmer. Submitted jobs retain their original adapter identity.

To run [Hestia with Codex](../prytaneia/codex.md), add `--harness codex --codex-bin /absolute/path/to/codex` to the reviewed local profile command. Use an isolated synthetic ledger and the pinned Linux binary. Verify the CLI, private namespace and loopback model separately. The Codex thread is ephemeral. Its tool receipts are opaque, and its filesystem contains no application data. The API retains the task, sources, attempt and outcome. A failed check never switches to another provider.

For [cold replacement or recovery](../prytaneia/model-switch.md), quiesce workers and keep the same authority. Choose `--model off` without harness options to continue manual work. Gemma is retired. Retain the immutable snapshots and receipts. Reopening a ledger does not transfer tasks. An [owner-confirmed handover](api.md#owner-confirmed-changes-of-a-local-model) closes one eligible watch and registers its successor in the same commit. Preserve unresolved attempts for review. Use `office_models.py --profile KEY` for verified local profiles and `qa_profile.py --profile KEY` for two-document synthetic qualification.

The historical native profile requires the locked Qwen3 full-attention checkpoint, a compatible vLLM environment and a matching single GPU. Run `office_web.py serve --data ... --model native --weights ...` inside that environment. Its separate engine process has bounded timeouts and private APC disabled. A failed request is never replayed during owner replacement. Future new requests may start a fresh owner at most twice in a 60-second window. The local HTTP adapter requires a loopback URL, an explicitly selected served model and `--http-synthetic-only`. It cannot attest a third-party server's cache isolation. Never use it with private materials.

For the synthetic HTTP adapter, [exercise cancellation](../prytaneia/target-host.md) with a fresh store before evaluating a provider. A worker keeps a duplicate of its connected stream through header and body reads. It can interrupt that call on a committed revocation, expiration, failed authority check, shutdown or total time limit. The HTTP adapter connects to numeric loopback sockets. For `localhost` it tries IPv4 first and can fall back to IPv6 only on address or connection failure before any request is sent. Waits for connection and socket capacity recheck eligibility. Each nonblocking write for an office task is ordered against authority commits. Bytes already handed to the operating system may arrive later. Disconnecting cannot confirm upstream memory reclamation.

When troubleshooting a stall, inspect the individual task, its attempt history and the authorized inbox. An obsolete or closed attempt has no answer. A task with a still-valid source and incomplete or invalid output requires review. Do not treat loss of the client connection as permission to resend. Check the provider separately and preserve any unknown outcome. Use `--model off` for deterministic-only work in a fresh synthetic deployment. The [comparison](../prytaneia/tp2-results.md) records the original candidate runs. [Historical GPU procedures](hardware.md) remain separate. Never load a new model under the old identity or reuse its private cache. API field definitions and example employee flows are in [api.md](api.md). Use [acceptance.md](acceptance.md) for test commands, evidence and outstanding gates.

## File size and staging

Private items and document drafts accept up to 250 MiB each (262,144,000 bytes). Configure a trusted ingress for a body at least this large, an encoded metadata value up to 4,096 characters and an explicit Content-Length. Disable request-body logging. Use the [binary contract](api.md#binary-file-transfers) for files above 2 MiB. The service reads uploads in blocks of at most 256 KiB and uses a seven-second socket inactivity timeout. It does not hold the database writer or the object lock while waiting for an upload. The private staging directory must be on the same filesystem as the objects directory.

A private workspace can hold 500 MiB per owner, counted by item length even when payload bytes are shared. Expired items count until cleanup. The default object store holds up to 16,777,216,000 unique bytes (64 maximum-size files). Versions and large workspace items share this capacity. Small private items stay in the ledger. Reserve additional space for the database, its journals, backups and up to 24 simultaneous staged uploads (6,000 MiB in the worst case). The store ceiling is an Alpha safeguard. Set a separate retention plan. Clearing private items never deletes a promoted draft or a published version. Rejected writes discard newly installed unreferenced objects. Crashes can still leave orphans for the existing offline collector.

## Object capacity

With the service stopped, inspect the existing ledger and its local storage. Example for an explicit increase from the default to 32 GiB on a host with adequate space.

```sh
python3 -SB office_web.py capacity --data "$R/office"
python3 -SB office_web.py capacity --data "$R/office" --expect-bytes 16777216000 --limit-bytes 34359738368 --nonce resize-001
python3 -SB office_web.py capacity --data "$R/office"
```

The operator command compares the old setting, checks actual usage including unreferenced objects and records the change with its receipt. Values are integer bytes between the original ceiling and the signed 64-bit maximum. The storage limit is independent of the per-file and workspace limits. The allowance never allocates disk or proves there is space. Repeating a successful command returns its old receipt. Query current state separately. Use one owner for the object directory and the ledger. The writer counts resident bytes on the first new object, tracks its own changes, and recounts after restart or an explicit capacity inspection. Manual concurrent writes to that directory are unsupported.

The override lives in the existing ledger settings and travels with backups. For backups above the old ceiling use this version to restore to a fresh, fenced directory with enough free space. An earlier writer cannot apply the new allowance. Backups contain referenced objects only. Stop the previous writer, keep a separate verified backup and test recovery before changing versions or deleting source copies.

## Workspace dependencies in schema 3

This development branch opens new synthetic databases at [schema 14](#service-recovery-in-schema-14). Use isolated test copies. Stop the previous owner. Verify a complete offline backup, including every object, with the old software before the one-way upgrade. For schema 2 the additional database-only snapshot is named `ledger.pre-v3.sqlite`. Schema 1 keeps its existing `ledger.pre-v2.sqlite` checkpoint name. A repeat attempt never overwrites the earlier snapshot. Treat it as sensitive state under the same private directory and retention controls as the ledger. It cannot replace the full backup.

The `workspace_objects` relation maps large private items to immutable bytes and lengths. Backups, restores and garbage collection include both document and workspace references. Earlier private items retain their exact bytes and identity. A schema 2 ledger missing its draft binding table cannot be upgraded.

One additional relation ties a promoted workspace draft to its source task and the revision the author actually used. Temporary item removal does not remove that link. A promoted manual item remains an independent draft. The reserved `workspace:` source prefix is assigned by the promotion operation. It cannot be supplied as an ordinary upload name.

For historical references, the upgrader matches the original item ID, owner and byte digest. Task-based references must also match the original owner and document. An unresolved workspace reference remains in storage but has no usable binding. An offline operator can count these cases without reading their contents on a protected test copy.

```sql
SELECT count(*) AS unresolved
FROM versions v LEFT JOIN draft_basis b ON b.draft=v.id
WHERE v.kind='draft' AND substr(v.source,1,10)='workspace:' AND b.draft IS NULL
```

Do not reconstruct authority by editing the database or renaming old files. Obtain a new authorized draft when the original cannot be substantiated. A source correction, cancellation, loss of rights or exhausted task invalidates an unpublished derived draft. The checks apply to draft bytes, history, diff, review and publication. A reviewer of material tied to an older exact version also needs history permission. An explicit, authorized publication creates a new formal document version. Later changes to the originating task do not undo that human decision. The same authorized publication nonce can recover its original result if the reply was lost.

Schema changes and their version update share one transaction. Registration and existing blob references stay intact. A schema 2 program refuses schema 3. A schema 3 program refuses schema 4. A schema 4 program refuses schema 5. Roll back only from a complete authorized recovery point after policy and receipt reconciliation. The pre-upgrade snapshot alone can lack objects, revocations or intervening decisions.

## Managed documents in schema 4

Run the first upgrade on an isolated authorized copy. A version 3 database gets a database-only recovery point named `ledger.pre-v4.sqlite` before the transaction. Earlier schema versions retain the snapshot names described above. If a previous attempt left a snapshot in place, the next attempt uses a new suffix. The full backup must include all referenced immutable objects. Check the restored file and access rules at the original version before migrating. Never reset the version number to roll back an active database.

The upgrade adds project-to-entity mappings, release plans, input slots, immutable release decisions and review proofs. It creates no grants or plans for existing documents. Rollback before installation completes leaves the earlier schema and records intact. A database missing required release columns must not start. Restrict any recovery copies to the same operator boundary as the live ledger.

### Install an input policy

Use an existing synthetic ledger, a new empty target, and source documents with their participating teams. The local operator controls this file. Keep it outside the repository. Replace the example identifiers with actual values from the synthetic ledger. The example uses the base fields, with `reusable` and each `connector` optional. Later sections specify the closed additions including `checks`. Schema 5 adds an optional literal boolean `upstream` on an input, described below. Enabling reuse permits new cases only under the same rules. Omit it to keep a policy single-case.

```json
{
  "doc": "new-target-id",
  "purpose": "quote",
  "reviewers": "approval",
  "recipients": "caseworkers",
  "entities": {"export": "seller", "plant": "maker", "planning": "maker"},
  "inputs": [
    {"slot": "scope", "source": "quality-id", "topic": "scope", "team": "quality"},
    {"slot": "available", "source": "date-id", "topic": "available", "team": "planning-team", "connector": "stock"}
  ],
  "reusable": true,
  "nonce": "quote-policy-1"
}
```

Stop the service before inserting the trusted policy. Use the deployed interpreter and an unambiguous UTF-8 file of at most 65,536 bytes. The command requires an existing database and rejects duplicate keys.

```sh
python3 -SB office_web.py configure-release --data "$R/data" --plan "$R/plan.json"
```

Restart the single service as usual. The [process exercise](../../qa_coordination.py) creates complete sample configurations, calls the operator command and reopens the service. Once installed, an authorized lead can call `release.open` on a reusable template while the service is running. A new case never inherits the template's approvals or individual grants.

### Operational limits

- Each named team must belong to the corresponding document project. Check the complete mapping before enrolling a project. The role names are internal identifiers. Maintain memberships with the trusted provisioning interface. A new member can use current role releases when separately granted the required document rights.
- Project enrollment also disables new unconfigured fixture dispatches in **every participating project**, including source projects. Resolve any pending older proposals and segregate unrelated projects before enabling it. The API has no detach or template editing command. Use new rules for new work. Historical records remain under their original policies.
- Connector revisions are synthetic and local. An online flag and acknowledged revision cannot replace authentic external evidence. Confirm the source value before authorizing a release. A service restart does not perform a sync.
- The handover list is derived from current permissions. Refresh it after interruptions and before work. Do not expose it to a shared bot with a single administrator identity. Trustworthy wall-clock time is required for expiring grants. Changes to the permissions of the same document can conservatively invalidate an earlier decision.
- Review and dispatch remain separate. Under the local effect fixture, a dispatch commit precedes the output and independent receipt. After an interruption inspect `handover` and use the original proposal ID with `reconcile`. Only a matching receipt settles. Keep absent or inconsistent outcomes unknown and retain the original evidence for manual resolution. Never recreate a missing receipt or force a retry.
- The local listener queues up to 24 connections as requested from the host. There are still at most 24 concurrent request handlers. A gateway, enterprise identity source and external effect adapter are outside this verification.

## Employee handover in schema 5

A v4 ledger receives a database-only `ledger.pre-v5.sqlite` checkpoint before migration. A previously created snapshot is preserved on subsequent attempts. The single migration transaction adds optional second-stage release scope and a per-person shift mark. Old releases remain limited to their original destination. No existing consent expands. Existing evidence and command receipts retain their original encoding when no onward authorization was given.

To test with an actual earlier writer, select the reviewed previous checkout below. No production or historical business data is needed. The test creates its own private ledger. It also forces a migration failure before commit, checks the rollback, upgrades, attempts an old-writer open and checks the new ledger again.

```sh
mkdir "$R/old"
git archive 28fc8deaa43d069847e4c8f3b00a728681a968b5 | tar -xf - -C "$R/old"
python3 -ISB qa_upgrade.py --previous "$R/old" --out "$R/upgrade.json"
```

A second-stage policy names a managed source with an explicit flag. The destination must be an unused empty document, just as for the first stage. Configure both policies before taking the first human decision.

```json
{"slot":"date","source":"production","topic":"dispatch","team":"plan","upstream":true}
```

Allow this only when a new, separately attested field of the intermediate document serves a specific downstream purpose. A third managed stage is refused. New targets, including instances of a reusable template, require their own explicit scope. Keep [handover](api.md#personal-shift-handover) under the actual employee session. Inactive employees can return to current results without an overnight service account. The process has no external notification or scheduled delivery job.

## Delegated checks in schema 6

Use an isolated test copy and an offline operator. Schema 6 adds a nullable `erp` column to `release_slots`. No existing rule opts in. A v5 ledger gets a database-only `ledger.pre-v6.sqlite` checkpoint. A v4 ledger upgrades in one transaction with a `ledger.pre-v5.sqlite` recovery point containing v4 data. The name records the next migration. Keep a separate complete backup with the file store. Older programs must refuse the upgraded ledger. Never roll back by editing `user_version`.

The v4 command above verifies the direct upgrade to the current schema. Test v5 separately with this checkout's development history or the packaged v5 writer. Both runs create new synthetic records under the private test directory.

```sh
mkdir "$R/old5"
git archive f9f5ec0eab81c89d481f5a43a2ca0b83bca28884 | tar -xf - -C "$R/old5"
python3 -ISB qa_upgrade.py --from-version 5 --previous "$R/old5" --out "$R/upgrade5.json"
```

For a new managed target, use one of the following input shapes in `configure_release`. Substitute the actual synthetic source and team. An ERP rule cannot also specify a connector or a managed upstream input.

```json
[
  {"slot":"quantity","source":"inventory","topic":"stock.required","team":"store","erp":{"resource":"item-42","view":"inventory.available","unit":"kg"}},
  {"slot":"date","source":"supply","topic":"ship.promised","team":"plan","erp":{"resource":"order-8","view":"shipping.earliest"}}
]
```

The [loopback exercise](../../qa_delegation.py) is the runnable host example. The local operator is trusted to install test grants and data. No HTTP command grants, refreshes or switches workspaces. The gateway cannot mint a local delegated login. Do not use an employee credential outside the synthetic host.

1. Call `app.erp.workspace(token, company, policy_revision=..., catalog=...)` with the test login, policy version and a 64-character lowercase catalog digest. Opening a replacement requires a rotated local login. Use `close(workspace)` to close the entire context.
2. Call `app.erp.delegate(workspace, document=..., purpose=..., view=..., resource=..., expires=...)` for one projection. Expiry is at most 300 seconds from now and cannot exceed existing authority. Specify `target` and `slot` to check a managed release. Sharing the fact of a conflict requires `share_conflict=True`. Passing a later derived confirmation requires an additional exact `onward` scope and a matching human release. A new grant for the same target slot replaces the previous one.
3. Install a trusted observation with `app.erp.post(company, resource, view, sequence, scope=..., revision=..., data=..., valid_until=...)`. Each grant has its own sequence starting at one. A gap requires `snapshot=True` at or above the highest observed sequence. Never infer a positive observation from missing data. See the [ERP contract](../prytaneia/erp-contract.md) for typed observations and withheld results.
4. For an authoritative resource change, the default is to call `notice = app.erp.invalidate(company, resource, view)`. This blocks old observations in all matching existing grants together. For each such grant, post a fresh snapshot with its own next sequence and `notice=notice`. Keep that notice on subsequent events for that grant until the next invalidation. Do not forward a private projection to another employee. A late snapshot carrying a previous notice cannot clear the block. Use `revoke(scope)` for individual withdrawal. The [three-document example](../../qa_commitments.py) verifies the period before all answers have arrived.
5. Read [personal checks](api.md#personal-erp-checks) and require a fresh human decision on changed evidence. Reopen and reprovision the synthetic workspaces after restart. No ERP grants, raw projections or cursor state are restored from the ledger. Recovery preserves historical approvals, unknown dispatches and the need to correct old deliveries.

### Per-use revalidation

This exception applies only to the in-process synthetic source. During offline `configure_release` the operator may add `dependencies` to an ERP rule. Supply one to eight unique identifiers including the view. Use it only if the source can track **all** relevant facts for that use, including changes to interpretation, reservation and eligibility. A missed dependency can preserve an obsolete approval. Keep strict revision checks for unfamiliar files, free text and unverified sources.

```json
{"view":"shipping.earliest","resource":"order-8","dependencies":["shipping.earliest","destination"]}
```

For that grant, include `dependencies={"shipping.earliest":7,"destination":3}` in the first `post` and every positive observation. The source owns these nonnegative integer counters. Advance a counter whenever the corresponding condition changes, including changes later reversed. Do not accept them from a user, document or model.

Only when an authoritative change arrives **with** current per-grant projections may the host use this call instead of sending a separate invalidation. This example assumes a prior observation at sequence 1 and revision 1 and the same absolute freshness deadline.

```python
result = app.erp.apply_change(
    "plant", "order-8", "shipping.earliest", 2,
    snapshots={
        freight_scope: dict(
            sequence=2, valid_until=deadline, data={"date": "2032-04-10"},
            dependencies={"shipping.earliest": 7, "destination": 3},
        )
    },
)
```

The outer revision is a positive integer shared by this view. After a numbered batch, its revision is a lower bound for all matching grants, including any whose snapshot is missing or unavailable. A later message cannot substitute an earlier revision or a string for that number. Each observation belongs to one current grant. In a single writer turn the service fences the old observations, checks each new one and records any preserved releases. Omitted or invalid private observations stay unavailable. The trusted caller receives their scope IDs under `unavailable` and the current `notice` for subsequent posts. To apply a delayed snapshot follow the ordinary refresh protocol. Send withdrawals through `revoke` or a negative `post` immediately. Do not delay invalidation while assembling a batch.

Both integer revision and per-grant sequence must advance by exactly one for continuity. A previously suspended use stays subject to review. The typed projection, full set of dependency counters, current field event, use, live authority and deadline must agree. No onward grant is eligible. A new check cannot extend the old release. The operator can inspect `tool_audit` entries for `erp.revalidate`. Each entry links one existing human decision to the prior and current revision numbers, observation sequences and evidence digests. Entries cannot restore live access on restart. A failed audit leaves the change fenced. Issuing a fresh decision, reviewing, publishing and delivering still require their ordinary checks.

See [the paired study](../../qa_revalidation.py) and [its failure cases](../../test_prytaneia_revalidation.py). These tests assume the source reports every relevant change. They do not establish a working ERP subscription, signed event delivery, an absence of lag, an external commit protocol or permission to read real company data.

## Office Git records in schema 7

Stop older writers and verify a full private backup before opening a test copy. A v6 ledger gets a database-only `ledger.pre-v7.sqlite` checkpoint. Migration adds a nullable `record` rule to `release_slots` and an initially empty `record_checks` table. Old decisions, ordinary files, subscriptions and templates retain their strict behavior. Do not edit the schema version or synthesize missing checks. Restore from a trusted complete backup and complete offline reconciliation if a migration fails. Exercise the v6 path in addition to the v4 and v5 commands above. Use the previous writers from the product branch history or the matching offline bundle.

```sh
mkdir "$R/old6"
git archive 49257446e396cccf147dfbbdd3a1816f101a9406 | tar -xf - -C "$R/old6"
python3 -ISB qa_upgrade.py --from-version 6 --previous "$R/old6" --out "$R/upgrade6.json"
```

Use `configure-release` on an unused destination. Keep the normal review, recipient and entity configuration. For a single input that may follow a registered record, use a rule like this one.

```json
{
  "slot": "dispatch",
  "source": "source-document-id",
  "topic": "date",
  "team": "planning",
  "record": {"id":"SO-7","watch":["date","port"],"ignore":["packing","note"]}
}
```

The corresponding published source is an ordinary Office Git object with a closed, UTF-8 JSON payload.

```json
{
  "format": "prytaneia.record.v1",
  "id": "SO-7",
  "fields": {"date":"2032-04-10","port":"Q1","packing":"cartons","note":"printed twice"}
}
```

- Obtain the source owner's confirmation that the declared fields cover the business decision. Document units, qualifiers, exceptions and any other determinants. Include them in `watch` or keep the exact-version rule. A free-form note which can alter a promise is unsafe to ignore. Never infer independence from a filename or model output.
- Both lists must be nonempty and disjoint. Their union must exactly match every key, up to 32 fields, and `watch` must include the released topic. Record IDs and keys are 1–80 character Office identifiers. Each value is a nonblank string up to 2,000 characters, with no null character. The record limit is 65,536 bytes. No nested objects, arrays, duplicate keys, additional attributes or inferred type conversions. Larger files retain their regular upload limits.
- Use a separate rule per field the receiving team may read. Watching `port` for a date decision does not disclose `port`. The source must be independent. Do not combine this rule with a connector, ERP rule or upstream release. A reusable template copies eligibility only. An issuer [inspects the rule](api.md#inspecting-a-release) and opts in separately for each use.
- The same publication transaction checks every live scoped use against its immediate parent and appends one outcome per checked decision. A failed transaction rolls back both the head and those checks. A later reversion cannot skip an intervening difference. Restores, missing links, withdrawal, role changes and explicit reconfirmation of watched fields all require fresh evidence. The recipient's delivery operations validate current bytes and authority again. A historical check alone has no authorization effect.
- To stop automatic use, the issuing team withdraws the affected decisions by their existing numbers. New decisions can omit the optional record anchor. To change the field scope, configure a new destination. Preserve the existing historical decisions. Follow normal settlement on ambiguous deliveries.

For local exercises use `qa_records.py`. The optional `qa_record_load.py` runs 101 paced publications and ten simultaneous reads per burst on loopback. It takes roughly two minutes. Run both with `--out` pointing to separate new private files. See the [operational examples and limits](../prytaneia/record-review.md).

## Order comparisons in schema 8

Stop older writers, keep a verified full backup and start with a disposable copy. Schema 8 adds a nullable `release_plans.checks` column in the migration transaction. The database-only recovery point from v7 is `ledger.pre-v8.sqlite`. A previous plan stays unchanged with no checks enabled. Legacy approval receipts and their replay identifiers remain valid. Test with the prior writer from the review branch history.

```sh
mkdir "$R/old7"
git archive 5db60dc41730eaa03acbe99f85359cde0fef2a3d | tar -xf - -C "$R/old7"
python3 -ISB qa_upgrade.py --from-version 7 --previous "$R/old7" --out "$R/upgrade7.json"
```

When running `configure-release` on a new empty document, omit `checks` or provide an array of 1–8 checks. Each entry has a unique `id`, a `kind`, a target-project `team` and two distinct input slots `need` and `supply` from different source documents. A pair can be registered only once. `stock` also requires `sku` and `unit`. Identifiers are validated exactly like the existing slot names. The comparison types and topic pairs are fixed in [the implementation](../../office_comparisons.py). No expressions, scripts or model decisions are accepted.

The [worked example](../prytaneia/order-signals.md) shows all three checks and their field formats. Confirm that both parties have the correct target rights. A team here determines routing and cannot expand or reduce the separate field grants. Provision separate targets when recipients require different field visibility. A reusable template transfers the policy but no grants, decisions or data. Never edit an installed plan in SQLite.

```sh
python3 -SB qa_order_signals.py --out "$R/signals.json"
cmp "$R/signals.json" docs/prytaneia/order-signals-samples.json
```

## Shared work in schema 9

Use a complete verified offline backup and test the upgrade on a separate disposable copy. The previous v8 writer gets a database-only `ledger.pre-v9.sqlite` checkpoint. A direct upgrade from earlier versions keeps the snapshot naming described above. The new revision adds optional per-release scope, a membership-join reference, an optional return time on shift marks and review requests. It creates no sharing consent, invitations, shift schedules or new rights on existing documents. The service checks the active-review uniqueness constraint at open. A database with a partial restore must be recovered from a verified copy. Older writers must refuse the upgraded store. Never roll back by lowering the version number.

```sh
mkdir "$R/old8"
git archive 62db7693c3b89c445bfe19137c0a391167fd6008 | tar -xf - -C "$R/old8"
python3 -ISB qa_upgrade.py --from-version 8 --previous "$R/old8" --out "$R/upgrade8.json"
python3 -SB qa_shared_work.py --out "$R/shared.json"
cmp "$R/shared.json" docs/prytaneia/shared-work-samples.json
python3 -SB bench_shared_work.py --out "$R/load.json"
```

To opt in, use `configure-release` on new targets. A check may include a `pool` identifier. Limit each input to one shared check and each pool to one check per target. Group only orders referring to the same confirmed supply event, target project and entity, recipient and routing teams, purpose, kind, pool and applicable SKU and unit. Use direct field sources. An explicitly scoped Office Git record can follow unchanged observed fields. Upstream releases, connectors, delegated ERP slots and onward consent are outside this join. A template can reuse the rule. Each concrete release still needs new consent.

Keep outstanding stock demand separate from inventory already deducted from supply. Withdraw the use on settlement. Deduplication is by exact demand event within the group. It cannot detect two separately recorded events for the same real-world order. This service cannot reserve or allocate stock.

The serving CLI starts a single preparation reader. Embedded owners opt in with `Office.enable_preparation()` and stop it with the same `Office.stop()`. It uses the existing lock and change signal and releases the lock between people. A fixed 200 ms window coalesces nearby changes. Expiry checks and on-demand reads use current time. Pending schedules survive restart, cached ranks do not. The bounded personal view fails closed above 256 briefing items or 256 expiring inputs. Review the paginated handover and resolve pending cases before marking the complete view. No business send, extra identity, scheduler service or model is required.

## Job relationships in schema 10

The graph reads existing projects, teams, grants, registered uses, releases, versions and reviews from the same local authority. The only new persistent business records are personal contact offers and their normal change and command receipts. No graph server, global directory, model, separate identity store or outbound transport is required.

1. Verify a complete backup with the previous owner stopped. Keep objects and the trusted current manifest pin. Use only fresh synthetic copies for the checks below.
2. A v9 ledger gets an additional `ledger.pre-v10.sqlite` snapshot. An attempt that fails during migration must leave the old version intact. A subsequent attempt keeps earlier checkpoints. Do not run older writers on upgraded data.
3. Check the current-contact index and the existing review index at startup. If validation fails, stop and restore a verified current backup. A snapshot taken before someone withdrew their name cannot be cleared for service against the newer authority. Protect old snapshots and logs like the current ledger.
4. Inspect `org.mine` as each synthetic participant. A new installation or an upgrade from before v10 starts with no contact offers. Upgrading from v10 retains existing choices. Existing grants, accepted handoffs, return times and release policy remain authoritative. Use [the contact API](api.md#job-dependencies-and-contact-consent) only with an explicit personal choice and a future deadline.
5. A contact permits discovery on the named job and role while the necessary permissions remain valid. The service cannot recall a previously received copy. Do not cache names in a shared agenda or export a personal graph as an organizational directory. Closing a slot link and withdrawing its underlying business release have different effects.

The upgrade exercise uses a trusted v9 source checkout, the current checkout and disposable synthetic databases. It injects a migration failure, checks both database and checkpoint, verifies a successful retry, tries the earlier writer and reopens with the new owner. The v9 case includes an accepted review and a marked shift.

```sh
set -eu
umask 077
R=$(mktemp -d)
mkdir "$R/old9" "$R/tmp"
export TEMP="$R/tmp" TMP="$R/tmp" TMPDIR="$R/tmp"
git archive 44854426581eef1fac701af342a904bff4a8117d | tar -xf - -C "$R/old9"
python3 -ISB qa_upgrade.py --from-version 9 --previous "$R/old9" --out "$R/upgrade9.json"
python3 -SB qa_dependency_map.py --out "$R/map.json"
cmp "$R/map.json" docs/prytaneia/dependency-map-samples.json
python3 -SB qa_impact_matrix.py --out "$R/matrix.json"
cmp "$R/matrix.json" docs/prytaneia/impact-matrix-samples.json
```

A reverse preview is deliberately scoped to eligible uses and returns a conflict beyond 256 visible routes. Keep managed release chains within the existing two-stage contract. Each contact list is limited to 256 live offers per person and per combination of document, role and slot. A renewal for the same person on that combination replaces its predecessor. Neither an empty list nor a complete visible preview certifies global coverage.


## Follow-up in schema 11

Stop the previous owner and verify a full offline backup, including the object store, against the current manifest pin. Use a disposable copy. The v10 writer below is the committed parent of this change. Its migration creates the database-only checkpoint `ledger.pre-v11.sqlite`. Direct upgrades from older writers keep their existing checkpoint naming. The migration adds one initially empty `followups` table and its indexes. It preserves contact choices, pending reviews, return times, existing releases and versions. It does not assign anyone.

```sh
set -eu
umask 077
R=$(mktemp -d)
mkdir "$R/old10" "$R/tmp"
export TEMP="$R/tmp" TMP="$R/tmp" TMPDIR="$R/tmp"
git archive debe1deb9a83bac1c5400fcff57043ed8d65c2b6 | tar -xf - -C "$R/old10"
python3 -ISB qa_upgrade.py --from-version 10 --previous "$R/old10" --out "$R/upgrade10.json"
python3 -SB -m unittest test_prytaneia_followup test_prytaneia_followup_edges
python3 -SB qa_followup.py --out "$R/followup.json"
cmp "$R/followup.json" docs/prytaneia/followup-samples.json
```

On startup the service verifies the one-active-volunteer constraint and the earlier review and contact constraints. Never change the schema version manually. Restore from a verified full copy. An older snapshot cannot override a later withdrawal. The normal backup fence still applies. A restart rebuilds the workday from the current clock and permissions.

The [follow-up API](api.md#voluntary-follow-up) uses the existing writer, receipt ledger and preparation reader. Keep the database and backups private. They contain employees' voluntary identities and review times. Do not share personal references, responses or credentials between desks. A review time wakes a waiting query. It creates no scheduled external message. There is no background re-send when delivery is unknown. Inspect the original proposal through the authorized receipt process. The only supported delivery exercise here uses the explicit local fixture.

## Drive intake in schema 12

Schema 12 added `drive_feeds`, `drive_runs`, `drive_entries`, `drive_pages` and `drive_parts` to the same ledger. Run only the current writer against the new format. The sections for earlier versions describe their original migrations. Stop the service and verify a complete offline backup with the previous writer, including objects, before trying the upgrade on a disposable copy. A v11 source gets a database checkpoint named `ledger.pre-v12.sqlite` on the first attempt. A database-only checkpoint cannot restore files.

```sh
set -eu
umask 077
R=$(mktemp -d)
mkdir "$R/old11" "$R/tmp"
export TEMP="$R/tmp" TMP="$R/tmp" TMPDIR="$R/tmp"
git archive 67288a59645d7c05c82b1e5796362afd792f9b9a | tar -xf - -C "$R/old11"
python3 -ISB qa_upgrade.py --from-version 11 --previous "$R/old11" --out "$R/upgrade11.json"
python3 -ISB qa_pipeline_recovery.py --out "$R/recovery.json"
```

The operator keeps the approved finished download directory private and separate from the service store. Budget for the original, committed chunks, assembly, private inspection scratch, orphan grace and a separate backup. At most 64 inbound files per employee can be waiting in read or assembly, still subject to workspace capacity and the size check at admission. The schema preserves committed parts during backup and collection. `gc` reports expired drive grants separately. Retiring a grant ends access immediately. Disk cleanup and backup expiry are separate. Never restore an obsolete permission by restoring an old store.

After restart jobs remain invisible until the owner revalidates the same login and scope. The host can find outstanding transfers and their byte pins via the [trusted interface](../prytaneia/office-pipelines.md). Only local work and read-only adapters are eligible for bounded continuation. A 429 from the occupied document reader spends no retry. Run the [offline parser exercise](../prytaneia/office-pipelines.md) before enabling those optional tools. No network connector, scheduler, credentials, enterprise store or production policy is installed by this upgrade.

## Staff and source bindings in schema 13

[Step-by-step operator example](../prytaneia/workweek.md) · [Tests](../../test_prytaneia_staff.py) · [HTTP contract](api.md#personal-organization-and-connectors)

Stop the existing writer and verify a full private backup using the previous writer. Upgrade a disposable copy including the object store. Keep the backup and the original offline. Opening a v12 database with this code adds `staff` and `staff_sources`. The extra database-only checkpoint is `ledger.pre-v13.sqlite`. Existing employees have no managed assignments until the local operator explicitly reviews and adopts them. This migration neither assigns a service account nor enables a connector. Restore requires a complete matching backup and a fresh check of identity, revocation, unfinished sends and external authority before starting service.

```sh
set -eu
umask 077
R=$(mktemp -d)
mkdir "$R/old12" "$R/tmp"
export TEMP="$R/tmp" TMP="$R/tmp" TMPDIR="$R/tmp"
git archive 9d51febde42f00a96e7bdddbb56ff73402525cc4 | tar -xf - -C "$R/old12"
python3 -ISB qa_upgrade.py --from-version 12 --previous "$R/old12" --out "$R/upgrade12.json"
```

The `staff-current`, `staff-plan` and `staff-apply` subcommands require exclusive access to an existing ledger. Input is a UTF-8 array of 1–128 complete assignments, up to 128 KiB. Use `staff-current` to inspect the actor, remove the read-only `revision` field and prepare the replacement. Review the loss of direct grants, inherited access, pending outgoing intents and `unmanaged_after`. The pin binds actual affected logins and requests even when counts stay constant. The operator command requires the approved pin and an idempotency nonce. Retrying a committed command with the same input returns the recorded receipt. A stale plan requires a new review. Employee HTTP calls cannot submit plans. The local operator is trusted through host access controls. No second operator signature or external directory is built in.

Rotate local credentials separately after a change. A person ID must remain bound to the same individual throughout its history. Do not reuse identities, copy workspace data on reassignment or enable an old session from a restored database. Managed accounts can change project and team membership only through the reviewed plan. Existing document authorization operations still apply. A change of membership never authorizes a prior personal source receipt or clears an unresolved external delivery.

The optional [connector ports](../../office_connectors.py) are library entry points in the trusted host. They require current **local** employee sessions, an exact project and company assignment, a provider subject, an independent credential issuer, a trusted destination list and a tested path to revoke grants. Inventory also requires independent confirmation of the response bytes and business revision. Gateway-only bearer sessions cannot be passed as the local token. Never substitute a general management credential. Review egress, DNS, TLS trust roots, secret redaction, per-request time limits and the upstream authorization model before testing a real tenant. Only loopback fixtures have been exercised.

## Enterprise login and read-only delegation

This mode reuses the staff and source bindings introduced in schema 13. The ledger remains the single owner of local authorization, versions, tasks and receipts. Enroll employees first. See [login and connector setup](../prytaneia/enterprise-workspace.md) for the issuer profile, a deployment example and recovery drills.

- Start `office_web.py serve` with `--enterprise FILE` on an existing isolated store. Use a private owner-only regular file. Local bearer, legacy gateway and enterprise access are mutually exclusive. Do not pass upstream tokens through the legacy session API. Keep secrets out of model inputs, CLI arguments, logs and backups of the ledger.
- To allow private negative notices, pass an inherited anonymous Unix sequenced-packet socket using `--revocation-fd N`. [The supervisor example](../../qa_enterprise_recovery.py) exercises the actual CLI. Only the local owner can connect that channel. The descriptor cannot create grants. Lost control or malformed notices stop the service. Preserve the notice and verify durable state before recovery.
- The CLI enables employee authentication and optional withdrawal polling. An embedding host may install `ReadPort` on the same `Workspaces` instance, then bind and offer exact source jobs. Offer handles and personal ERP scopes are process-local. On restart require a fresh login check and rebind the authorized source before continuing. Never expose the trusted host interface to clients.
- Isolate HTTPS trust roots and review egress and request logging at the gateway, credential broker and each provider. Introspection at request entry cannot observe a later remote revocation until a notice or a fresh check. Local checks also run before commit and before each output chunk. Bytes already sent cannot be recovered.
- Preserve the current backup digest independently of any restore candidate. A stale authority must stay fenced. Monitor simultaneous morning requests through the issuer as well as the application. The synthetic issuer queue experiment does not define a production service level.

## Service recovery in schema 14

Use [the service recovery guide](../prytaneia/service-recovery.md) for the protocol, configuration and isolated drills. Stop the writer and verify the latest complete backup with its original release. Keep the manifest digest separate. Open an isolated copy with the new writer. The upgrade adds the withdrawal position and a current inventory reference to the same SQLite ledger. Old inventory observations do not establish independently verified versions. The extra `ledger.pre-v14.sqlite` file for v13 is a database-only recovery aid. Keep the object backup too. Earlier writers must refuse the upgraded database.

1. Test the ordered issuer feed and the independent inventory service against synthetic fixtures first. On first successful page the store binds to this issuer and stream. Do not rotate the stream name or remove the subscription on restart. A switched authority needs a separately designed migration.
2. With the listener stopped, run `python3 -SB office_web.py sync-withdrawals --data "$STORE" --enterprise "$PRIVATE_CONFIG"`. Exit 3 reports more work. Use the same store and configuration for the next bounded batch. Exit 0 confirms the latest observed tail. Other exits require inspection before proceeding. Do not edit the position or substitute an unrelated recovery backup.
3. Start the service with the same configuration. Keep the listener on loopback. Require another successful synchronization before accepting work. The optional private revocation descriptor remains available. A subscribed host must install a separate inventory verifier for stock previews.
4. An outage can leave the store with a complete set of older pages and an unfinished announced tail. Stop using old in-process credentials and offers. Resume with fresh admission and source checks. A disputed inventory revision stays blocked across service restarts. Investigate upstream differences and obtain a newer verified revision.
5. On recovery, reconcile all other business writes against the authoritative backup before clearing the restore fence. The feed can recover withdrawals only. Uncertain external effects require separate reconciliation. Monitor backlog, endpoint availability, startup time with long inventory histories and any truncated client downloads.

### Before enabling inventory reads

Use [the provider checks](../prytaneia/inventory-interop.md) with synthetic fixtures first. A format pass does not authorize a connection. Require owner-approved exchange, a single-use credential, a stable response and a monotonic source revision in one snapshot, independent verification and ordered withdrawals. Never log bearer tokens or forward a browser session as a substitute. Keep the integration disabled if any requirement is missing. Retain the order and resume with a new authorized job after reconciliation. No Office migration is needed for these checks.

### Optional inventory-backed delivery exercise

Run the [synthetic example](../prytaneia/inventory-delivery.md) only on isolated fixtures. It depends on the existing inventory proof and ordered revocation channel. A dedicated dispatch check may include `{"doc":"inventory-job","inventory":"product"}` in its watch inputs. Only the direct, same-entity `stock.required` rule for the approved `inventory.available` resource and unit is eligible. The internal check name prefixed with `@inventory.` is reserved for storage. It is never a public check identifier.

The trusted host resolves `office_inventory_watch.route` from both plans. The source independently preapproves that exact digest in `Authority.delivery_sha256`. The host requests `share_conflict=True` and `delivery={"target":"dispatch-job","dispatch":"ship"}` on the original inventory delegation. Keep it separate from pooled reviews and onward use. The exchange, preview and independent verification must all agree. Use the [individual consent operations](api.md#inventory-backed-delivery-review). Never construct access from a request body or treat this advisory signal as a release. Regular startup, schema and production access remain unchanged.

### Optional joint supply exercise

Use only the [offline exercise](../prytaneia/supply-risk.md). Register a dedicated `supply` prerequisite. The issuer must explicitly bind `Authority.joint=True` and the new purpose digest to the right. Keep the authenticated, independent verifier and ordered withdrawal feed. The resource binds a supply digest to its inventory read. The witness supplies the corresponding bounded packet at the same revision for this document and company. A different digest under that revision disables the comparison until a newer revision. A single balance pool grant cannot serve this purpose. Old releases do not evaluate this rule. Withdraw active assignments before reverting and arrange human review.

### Combining inventory demands

Leave joint reviews disabled until the owner can independently authorize the exact set, identify one common balance and assign a unique demand identity per outstanding line. [Host setup and tests](../prytaneia/stock-groups.md) use a local synthetic provider. The ordinary service launcher installs no such provider. Allow only explicit joint offers through the trusted host, with synchronized withdrawals and an independent verifier. On partial failure or a stale link, refresh permissions and inspect personal receipts. Do not replay an uncertain claim. Closing the workspace removes its current participation. An operator must obtain fresh grants and new confirmations for a new calculation.

### Carrying a review across shifts

1. Start from [joint inventory review](../prytaneia/stock-groups.md). Keep ordinary reviews on the default plan. Enable [continuity](../prytaneia/stock-handover.md) only when the stock owner can independently bind a stable stock pool and demand period to the whole review. Do not derive a pool from a product code alone.
2. The trusted host supplies a 64-character lowercase hexadecimal `review_scope` to `stock_plan`. Require fresh per-source approval of the resulting group digest and explicit per-job acceptance for `stock_followup`. A client that cannot display that use and the extra disclosure must decline the offer. Never log personal pins, bearer credentials or live stock in a handover note.
3. Use a single serving authority. A scheduled return only prepares personal priorities. It cannot relaunch ERP jobs. On return check the issuer and the withdrawal feed, establish new sessions, validate the originals and authorize every new read. Do not reuse an earlier job or attempt a partial substitute. An old quantity confirmation can survive only if all of its bound inputs remain current.
4. Keep the complete ledger and object backup. This change reuses schema 14, the existing one-open-case constraint and the command receipt transaction. It has no independently writable scheduler. Only the new reader knows the inventory member type. Before a software rollback disable new offers, reconcile outstanding cases and test the restore on a copy. The previous reader can hide these duties as unavailable. Reopen with the current reader for a complete workday.
5. A lost connection may leave the reply unknown. Reconcile ownership and the exact command receipt before doing anything further. Inspect the current case for evidence. `reviewed` only records a previous check. Operator authority, a stock reservation, release approval and customer delivery remain separate.

Run the [synthetic handover, concurrent reads and process-cut checks](../prytaneia/stock-handover.md#复验) before enabling the feature. Real provider identity, scope governance, retrieval timing and employee consent remain deployment checks.

### Delivery review

The optional [delivery review](../prytaneia/delivery-watch.md) uses the existing schema 14 checks, decisions and transaction receipts. The default is off. Keep a verified copy of the full store and stop other writers before installing a policy. Qualify the caller's support for `review_delivery`, including how it presents a voluntary recipient and a withdrawal.

- Install the upstream materials or stock checks first. Confirm the business relationship and recipient need explicitly. The receiver and prerequisite jobs must share a project and receiving entity. Use fresh, dedicated dispatch targets with `reusable=false`. Do not copy prior grants or retrofit existing issued materials.
- Add `watch` to a dispatch check. Its `team` is an additional audience restriction. Each of the 1–8 `inputs` names an upstream job and a specific check. Across the entire target the limit is eight inputs. No upstream slot can participate twice. Use direct local releases, optionally with registered record fields. Pooled inputs, derived releases, delegated ERP and connector inputs are ineligible. A materials link requires integer `allow_days` from 0 through 365, in calendar days. Omit it for stock.
- Test the [two independent consents](api.md#delivery-review), the restricted view and a withdrawal on synthetic records. Choose the audience with care. Even a minimal reminder can be informative in a small group. No tool may silently copy an offer into a release.
- To disable a route, stop the extra disclosure on at least one side of each contributing pair. Verify the current view under the recipient identity. Do not infer absence of outstanding work from a lost receipt, expired evidence or a missing warning. Review already sent communications separately.
- **A schema check cannot detect an older reader that omits these tasks.** On a disposable copy, the preceding release opened the ledger successfully but did not show the active sales warning. Never mix readers for live service. If a downgrade is necessary, suspend this feature, account for outstanding dispatch reviews manually and reconcile later decisions before any restore. Never roll back the only copy of a ledger to hide a withdrawal.

### Cross-order competition

Run `python3 -ISB -Werror qa_schedule_delivery.py` locally against the built-in synthetic fixture. Expect three authorized readers out of ten, a conflict on stock, material and line time, two different feasible sequences and zero readers after revocation. A missing signal alone cannot clear a risk. Check the current date releases, member approvals, source revision, supply proof and coordinator rights first. After an interruption, use the original receipt path. Never replay an unknown read. See the [exercise](../prytaneia/multi-order-scheduling.md) for bounds and the isolated interoperability test.
