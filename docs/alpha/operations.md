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

Central alone holds the database owner lock. A second service on the same database is rejected. The authenticated API binds loopback, requires POST, verifies identity at emission and refuses origin or actor overrides. Backend callers need not supply an Origin header. If provided it must match the loopback Host exactly, with the HTTP scheme. Response chunks are 16 KiB. A byte already reserved or sent cannot be retracted. An unrelated authority event can conservatively cut a large response short. Clients must discard incomplete responses and use their original nonce when checking an uncertain mutation.

The primary Linux service account owns a private 0700 data tree. No encryption-at-rest provider is bundled. Secure the disk and independent backup media, configure OS-level access and encrypted transport separately before real use. Never issue public links to the SQLite file, objects, or token file. History and event records are retained in this Alpha. Workspace values expire and an operator runs `gc` to reclaim them. Tell people to export valuable authorized work or request publication before its expiry. No employee activity ranking or raw HTTP body/credential log is generated. Model outputs, task objectives and formal content are themselves sensitive in the authority database.

Synthetic local sessions expire after eight hours. To rotate one, stop the service and run:
```sh
python3 -B office_web.py rotate --data "$R/office" --actor alice --tokens "$R/new-session.json"
```
Rotation invalidates the old local token. The optional gateway accepts a bearer signed with HMAC-SHA256 over the ASCII base64url payload. Claims are exactly issuer `office-gateway`, audience `galatea-office-alpha`, registered subject, session ID, not-before and expiry at most 300 seconds later. The service verifies all fields on each request. It never trusts a forwarded identity header. An operator must implement and verify the external identity provider, TLS termination, key delivery/rotation, replay and session revocation, and network access policy before any enterprise deployment. Forward a canonical loopback Host and trusted origin after boundary validation. See `office_security.Gateway` and `test_alpha_http`.

## Explicit import and external actions

An operator may inventory one selected regular file in an approved private directory. The manifest binds its name, size and hash. A changed file requires a new inventory. The import creates a private workspace item only.
```sh
python3 -B office_web.py inventory --data "$R/office" --approved-root "$R/import" --name plan > "$R/inventory.json"
python3 -B office_web.py import --data "$R/office" --approved-root "$R/import" --name plan --actor alice --nonce import-001 --manifest "$R/inventory.json"
```
These offline operations require exclusive database ownership. No recursive discovery or untrusted path is accepted. Manual upload and explicit publication remain available when the fake connector is offline. Text/structured extraction is bounded. Backend tools do not expose a shell, PDF processing, OCR, scripts, device mounts or network retrieval.

External delivery is disabled by default. `--enable-local-effect-fixture` allows only a private, local synthetic sink. The approved digest covers actor, approved version and attachment, destination, purpose, exact body and expiry. Restricted destinations block. A receipt loss becomes UNKNOWN. The authorized reconciliation operation compares independently stored sink bytes. Missing or different bytes leave UNKNOWN in place and never authorize a resend. Restart converts leftover in-flight sends to UNKNOWN. Real ERP/mail/Drive access remains outside this release.

## Backup, crash and rollback

Stop the serving process cleanly with Ctrl-C for the offline command interface. During application-driven backup the store lock coordinates copying and garbage collection.
```sh
python3 -B office_web.py backup --data "$R/office" --out "$R/backup-01"
python3 -B office_web.py restore --snapshot "$R/backup-01" --data "$R/recovered" --pin "$TRUSTED_MANIFEST_SHA256"
python3 -B office_web.py unfence --snapshot "$CURRENT_APPROVED_BACKUP" --data "$R/recovered" --pin "$CURRENT_APPROVED_SHA256"
```
Obtain the trusted current manifest pin independently. A hash calculated from a damaged or obsolete backup alone establishes no authority. Restore checks all objects and database bytes, then leaves the new directory fenced. Unfence compares the recovered database to a separately designated **current** policy snapshot before permitting service. If the original authority was lost and currency cannot be proved, remain offline for human resolution. There is no automatic promotion of a stale backup.

Version 0 is the original two-desk schema. The migration retains its tasks/facts/mail in their original realm and saves a pre-Alpha SQLite snapshot before the Alpha schema transaction. The authenticated backend will not execute legacy queued tasks. A rollback uses the untouched pre-upgrade backup with the appropriate previous code, offline and after operator reconciliation. Never downgrade an already migrated live database. GC has a grace period for unreferenced installed objects, takes the store lock and does not remove referenced versions. The RPO is the last independently verified backup and its policy checkpoint. No replication or real organization RTO is claimed.

## Compute and troubleshooting

The service continues to authorize and serve documents independently of compute. A registered dependency can wait for a missing head or fact. A worker that cannot fit mandatory evidence, loses authority, exhausts its budget or gets an incomplete model response cannot publish it as an answer. Review or narrow the objective, make the source available, or file a fresh task. Superseded messages link to the preceding entry and lose their protected body when no longer authorized.

The authenticated native profile requires the locked Qwen3 full-attention checkpoint, a compatible vLLM environment and a matching single GPU. Run `office_web.py serve --data ... --model native --weights ...` inside that environment. Its separate engine process has bounded timeouts and private APC disabled. A failed request is never replayed during owner replacement. Future new requests may start a fresh owner at most twice in a 60-second window. The local HTTP adapter requires a loopback URL, an explicitly selected served model and `--http-synthetic-only`. It cannot attest a third-party server's cache isolation. Never use it with private materials.

The selected enterprise profile and historical single-GPU rerun are documented in [hardware.md](hardware.md). API field definitions and example employee flows are in [api.md](api.md). Use [acceptance.md](acceptance.md) for test commands, evidence and outstanding gates.

## Workspace dependencies in schema 2

This development branch opens new synthetic databases at schema 2. Opening a schema 1 ledger with this code starts a one-way migration. Run it only against an isolated test copy during this phase. Stop the previous owner first. Verify a complete offline backup, including every object, with the old software. The service saves an additional database-only recovery snapshot named `ledger.pre-v2.sqlite` before changing the schema. A subsequent attempt takes a new snapshot without overwriting the earlier one. The recovery snapshot contains sensitive state and requires the same private directory and retention controls as the ledger. It cannot replace the full backup.

One additional relation ties a promoted workspace draft to its source task and the revision the author actually used. Temporary item removal does not remove that link. A promoted manual item remains an independent draft. The reserved `workspace:` source prefix is assigned by the promotion operation. It cannot be supplied as an ordinary upload name.

For historical references, the upgrader matches the original item ID, owner and byte digest. Task-based references must also match the original owner and document. An unresolved workspace reference remains in storage but has no usable binding. An offline operator can count these cases without reading their contents on a protected test copy.

```sql
SELECT count(*) AS unresolved
FROM versions v LEFT JOIN draft_basis b ON b.draft=v.id
WHERE v.kind='draft' AND substr(v.source,1,10)='workspace:' AND b.draft IS NULL
```

Do not reconstruct authority by editing the database or renaming old files. Obtain a new authorized draft when the original cannot be substantiated. A source correction, cancellation, loss of rights or exhausted task invalidates an unpublished derived draft. The checks apply to draft bytes, history, diff, review and publication. A reviewer of material tied to an older exact version also needs history permission. An explicit, authorized publication creates a new formal document version. Later changes to the originating task do not undo that human decision. The same authorized publication nonce can recover its original result if the reply was lost.

Schema changes and their version update share one transaction. Registration and existing blob references stay intact. The previous program refuses a schema 2 ledger. Roll back only from a complete authorized recovery point after policy and receipt reconciliation. The pre-upgrade snapshot alone can lack objects, revocations or intervening decisions.
