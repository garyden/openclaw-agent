# Real Estate Telegram CRM - clean source snapshot

This independent source snapshot includes the current bilingual CRM, Daily Brief,
MVP 3.1 draft-only follow-up emails, and one-shot synthetic voice diagnostics.
It has no Git metadata, credentials, real CRM records, private agent profile,
market caches, virtual environment, private notes, or local archives.

## Setup (operator instructions only)

Use native Python 3.13 on Apple Silicon. In this directory:

```bash
python3.13 -m venv .venv
.venv/bin/python -m pip install -r requirements.txt
.venv/bin/python -B run_safe_tests.py
```

## Run development and production separately

| Environment | CRM XML | Configuration |
| --- | --- | --- |
| `development` (default) | Ignored `memory/development.xml` in each checkout. A `CRM_MEMORY_PATH` override must resolve to a file beneath that checkout's `memory/` directory. | Copy `.env.example` to ignored `.env.development` in each checkout. Existing process variables take precedence. |
| `testing` | A per-process temporary directory by default. Explicit test paths must resolve under the system temporary directory and outside Git checkouts. | The safe runner clears inherited credentials, sets `APP_ENV=testing`, and uses synthetic fixtures and mocked services. |
| `production` | Explicit absolute `CRM_MEMORY_PATH` to an existing, readable and writable regular XML file with a `<memory>` root, outside every Git checkout. The containing directory must support atomic writes. | Set `APP_ENV=production` and supply credentials in the Mac mini service environment. Production does not load dotenv files. |

Keep development credentials on the MacBook and Mac mini separate from the Mac
mini production service credentials. Give the production service a dedicated
account and keep its data and secrets in private locations accessible to that
account. Each Telegram bot instance needs its own token if it runs at the same
time. Configure both owner and chat allowlists for each instance. The optional
`TELEGRAM_ALLOWED_USER_IDS` is a comma-separated list of positive Telegram user
IDs for daily CRM access. Leave it unset or blank for owner-only access. Daily
users and owners both need an allowed chat. Daily users share the instance's CRM
records, while pending previews and drafts belong to their originating user and
chat. Use private chats for CRM work. Run
`.venv/bin/python -B bot.py` from the intended checkout once its environment is
configured. Keep the process environment fixed for the lifetime of the bot.

`TELEGRAM_CLIENT_DELETE_USER_IDS` optionally delegates client deletion. Leave
it unset or blank for Owner-only deletion. It
accepts comma-separated positive IDs already listed in
`TELEGRAM_ALLOWED_USER_IDS`. The grant covers deletion previews, confirmation,
and cancellation in allowed chats. It grants no administrative access or other
business permissions. Production delegates may delete only in allowed private
chats, and the grant must be present both at startup and at the time of the
request. Restart the process after adding or revoking a grant. Restarting
also clears pending previews. When the bot observes that a user has lost
deletion authorization, it invalidates that user's pending deletion requests
across chats. An eligible delegate who tries from a group is directed to the
bot's private chat and keeps any pending private-chat request. A revoke and
regrant entirely between authorization checks is unobservable. Use a
configuration change and restart for operational revocation.

### Owner Excel synchronization

Excel export and sync require an allowed private chat. Development and Testing
are Owner-only. Production requires
`PRODUCTION_EXCEL_SYNC_ENABLED=true` in the service environment at startup
and at the time of each operation, including the final locked write. The
default is `false`. To enable it, configure the flag and restart the service.
An observed disablement discards Production Excel sessions. Restoring the flag
does not revive them. Restart also clears pending exports and approvals.

In Production, `TELEGRAM_EXCEL_EXPORT_USER_IDS` grants workbook export and
`TELEGRAM_EXCEL_SYNC_USER_IDS` grants upload, conflict review, and confirmation.
Both lists default to empty and must contain only IDs in
`TELEGRAM_ALLOWED_USER_IDS`. A delegate needs both grants to complete a
round trip because a workbook and its approvals are bound to the original user
and chat. Grants must be present at startup and at the time of use. Restart
after adding a grant. Observed revocation retires affected sessions. These
grants confer no Owner privileges or access to legacy import.

Use `/export_clients`, edit the `Clients` sheet, then use `/sync_clients`
and upload the workbook. Resolve any conflicts, review the complete final
preview, then confirm. `/cancel_excel_sync` discards the session. The
configured store must already have a valid, unique UUID for every client.
Excel exports and previews may contain sensitive client data and are subject to
Telegram and recipient retention. If the bot reports an uncertain write,
verify the CRM before starting a new export. Legacy add-only import permissions
and behavior are unchanged.

All CRM commands and legacy property and memory commands share the selected
store. Relative `CRM_MEMORY_PATH` overrides in development and testing resolve
from the checkout. Development rejects a symlinked `memory/` directory, paths
that resolve outside it, and hard-linked stores. Production rejects missing,
malformed, inaccessible, and checkout-local files before Telegram initialization. It validates symlink
targets and rejects hard-linked production files. Startup leaves existing
production XML untouched. Authorized edits use atomic replacement.

### Shared XML writes

On supported POSIX hosts, every client, import, legacy memory, and property
writer uses an exclusive `flock` before loading the current XML and holds it
through validation and atomic replacement. This includes store creation and
missing-section repair. The lock is released by closing its descriptor on
success or failure. An ordinary read of an existing store does not take the
writer lock.

The empty lock file lives beside the canonical XML file as
`<filename>.crm-lock`. It is created with mode `0600` subject to the service
umask, owned by the service account, and retained between writes. Keep the
store directory private and stable. The lock must be a regular file with one
link and no group or other permissions. A writer fails if the lock is unsafe,
locking is unsupported, or contention lasts five seconds. XML store names
ending in `.crm-lock` are reserved. Writes also require an existing XML
target to be a regular file with one link.

Use a local POSIX filesystem that supports `flock` across processes and
atomic replacement in the store directory. Every writer must use the same
canonical store and locking protocol. Stop all writers before editing or
restoring XML, moving the store, or replacing the lock file. Older bot
processes and other tools that ignore the lock must stay offline during
coordinated writes. Advisory locking cannot protect against a process that
ignores it, and the lock does not make multiple separate operations atomic.
Natural-language CRM confirmation still checks its record snapshot separately
from the locked update, so another writer can change the record between those
operations.

### Client identity maintenance

New clients and batch imports receive a canonical UUIDv4 in the XML `id`
attribute. Normal client reports and exports use the existing fields. Updates
preserve the attribute, and clients with no ID remain usable through existing
name-based workflows. Internal identity lookup requires a unique exact name
or a canonical UUID. A missing, malformed, or ambiguous identity cannot be
used for identity-based operations.

To inspect a non-Production store, pass its explicit path to the maintenance
CLI. For example, use an existing synthetic fixture in the checkout's
`memory/` directory:

```bash
APP_ENV=development .venv/bin/python -B backfill_client_ids.py memory/synthetic.xml
```

Inspection reports counts only and does not write. Duplicate counts refer to
records with canonical IDs that share a UUID. Noncanonical IDs are reported
as malformed. Both modes require a canonical store under the Development
checkout's `memory/` directory. Testing additionally requires that the
store be in temporary storage. After inspection, append `--apply` to assign IDs to missing
records. Apply repeats validation under the shared writer lock and refuses the
whole operation if any ID is malformed or duplicated. It writes and verifies
a private, uniquely named `.crm-identity-backup-*.xml` sibling before atomically
replacing the store. A repeat apply with no missing IDs performs no backup or
replacement. A handled backup failure removes the unverified backup. A
verified backup remains available if replacement fails. Restoration is manual.
Keep backups private and outside Git.

Record fingerprints cover the client XML subtree, including its ID, fields,
and attributes. They disregard attribute order and formatting whitespace in
the element-only client container, unless `xml:space` preserves it. Whitespace
inside fields and mixed content, comments, and processing instructions affect
the fingerprint. XML parser normalization and a change reverted before a later
read can yield the same fingerprint.
The fingerprint is a snapshot for later validation, with no transaction or
deletion authorization implied.

Historical UUID uniqueness relies on UUIDv4 randomness. Deleted IDs are not
retained.

### Confirm a client deletion

Users with deletion permission can use `/delete_client <full client name>` or
a supported voice deletion request. Preparation requires a unique exact name
match after name normalization and a valid, unique client UUID. Legacy
records without IDs require controlled backfill before deletion.

Review the displayed client name, then use the exact
`/confirm_delete_client <request_id>` or `/cancel_delete_client <request_id>`
command in the preview. The request belongs to the original user and chat,
expires five minutes after creation, and becomes confirmable after Telegram
acknowledges the preview. A new deletion request replaces the previous one.
Restarting the bot clears pending requests.

Confirmation consumes the request before storage work. Inside the shared XML
write lock, the bot finds the client by UUID, verifies the record fingerprint,
and rechecks permission and expiry immediately before deletion. Concurrent
writes made through the same storage lock are visible to this check. If the
outcome is uncertain, verify the client list before requesting another
deletion. Configuration changes followed by restart remain the supported
revocation procedure.

Use the following sequence for a staged Production release:

1. Verify effective ACLs, directory stability, cross-process locking, atomic
   replacement, and file and directory durability on the deployment host.
2. Stop the bot and all other XML writers.
3. Create and verify private backups.
4. Perform the approved UUID migration and verify data integrity.
5. Deploy with Production deletion grants empty.
6. Complete Owner smoke tests using synthetic clients.
7. Obtain explicit operator approval to enable delegation.
8. Configure the intended delegate's grant and restart the bot.
9. Perform delegated-user acceptance tests using synthetic clients.

The Development CLI refuses Production. The separately authorized Production
tool requires `APP_ENV=production`, a configured `CRM_MEMORY_PATH`, and
`--target` with the identical canonical absolute path. Run it as the service
account with file mode `0600` and parent directory mode `0700`. Use a
maintenance window with all bot instances, restore tools, and other writers
stopped. Verify the filesystem's cross-process locking, same-directory atomic
replacement, and file and directory sync behavior before apply. Keep the
directory and its ancestors stable and inaccessible to untrusted writers.
Path checks and advisory locking depend on these operating conditions.
POSIX mode bits alone do not establish effective access when filesystem ACLs
are present. Production preflight must inspect effective ACLs on the store
and its containing directory, verify ancestor directory stability and access
restrictions, and confirm that untrusted principals cannot modify the store,
backup, lock file, or directory entries. Stop all writers before apply.

The authorized operator can inspect the configured path with:

```bash
APP_ENV=production .venv/bin/python -B migrate_production_client_ids.py --target "$CRM_MEMORY_PATH"
```

Inspection creates no lock, backup, or replacement file. It reports only
`total`, `valid`, `missing`, `malformed`, and `duplicate`. A valid
inspection exits zero, including when IDs are missing. Invalid identities
return counts with a failing status. Target, XML, and I/O failures return a
fixed error category and a failing status.

After inspection and operator approval, append `--apply`. Apply takes the
shared lock and repeats validation. It supports XML 1.0 encoded as UTF-8 with
an optional BOM. The root must be unnamespaced `memory`. The tool considers
unnamespaced `client` elements under direct unnamespaced `clients` sections,
including multiple sections. Other elements remain untouched. DTDs, entity
declarations, unsupported encodings, and ambiguous offsets are rejected.
The tool reparses the output and proves that removing only the new ID
attributes recovers the exact original bytes. This byte preservation applies
to migration. Ordinary CRM writes use their existing serializers.

A valid no-op takes the lock and creates no backup or replacement. Before
changing XML, apply creates and verifies a private
`.crm-identity-backup-*.xml` file beside the store and syncs the directory.
It syncs the private replacement file before atomically replacing XML,
syncs the directory again, and checks the persisted bytes under the lock.
Successful apply reports the post-migration counts. Keep verified backups
private and outside Git.

`pre_replacement_failed_original_verified` means the locked original bytes
were verified unchanged after the failure. Other rejected preflight or input
checks should be corrected and inspected again before a new apply.
`post_replacement_uncertain` or `replacement_outcome_uncertain` requires
keeping writers stopped and independently inspecting the current XML and
backup before deciding how to recover. The tool does not retry or restore a
backup. Restore only with separate authorization and after accounting for
any later legitimate writes. Verify final counts and data integrity before
restarting writers.

Development and testing can generate drafts, while SMTP delivery is available
only in production. An Owner must use `/send_last_email` to preview the exact
recipient, subject, and body, then use `/confirm_send_email` in the same chat
within five minutes. An edited draft or changed recipient requires a fresh
preview.

## Migrate an existing production store

1. Schedule downtime and stop the existing production bot and any other writer.
2. As the operator, make a private backup outside Git, then copy the existing XML
   to a dedicated private directory outside all checkouts on the Mac mini. Use a
   regular file, set the production service as owner, and restrict directory and
   file permissions (for example, `0700` and `0600`).
3. As the production service account, verify the source and destination checksums
   match and validate the destination with `app_config.read_settings()` in the
   service environment before starting the bot. Keep credential values and XML
   contents out of terminal output, logs, and Git.
4. Start only the production instance and verify an authorized read-only CRM
   command. Keep the backup private. If rollback is needed, stop the service
   first and preserve the current store before restoring. Account for any CRM
   changes made after cutover.

## Operational limits

Use one bot process per XML store. Atomic writes prevent partial files, while
multiple writers can still overwrite one another’s changes. Explicit path
overrides rely on operator configuration and filesystem permissions, so keep
production files inaccessible to development accounts. Legacy `.env` and
`memory/memory.xml` are no longer automatic defaults. The optional private
`config/agent_profile.json` is ignored and can be based on the generic example.

The safe suite intentionally excludes test_fetch.py: importing that module can
fetch market data and write a cache. Do not use unrestricted test discovery.
Market CSV/raw caches are omitted; market analysis may need a deliberate data
setup/fetch before live use. No live API compatibility was checked during export.
Legacy property deletion still acts immediately for authorized users.

See NATURAL_CRM_MVP.md, NATURAL_CRM_MVP2.md, NATURAL_EMAIL_DRAFT_MVP3_1.md, and
VOICE_DRAFT_DIAGNOSTICS.md for feature scope and operator-only retest instructions.
Draft text is AI-assisted and requires human review. New follow-up drafts never
enter the existing birthday send queue. Synthetic diagnostics are off by default.

### Bilingual voice transcription

`VOICE_TRANSCRIPTION_MODEL` defaults to `gpt-transcribe`, the only allowed
model. `VOICE_ENABLED` defaults to `true`. Set it to `false` and restart to
disable voice downloads and transcription while keeping text and scheduled
workflows available. Both values are validated at startup.

| Provider result | Behavior |
|---|---|
| Simplified or Traditional Chinese with `zh`, or English including accented Latin with `en` | Accept. Preserve wording and names. |
| Mixed Han and Latin with `zh`, optionally with `en` | Accept. English names can appear in Chinese speech. |
| Digits or ordinary punctuation within supported content | Accept when the language checks pass. Pure numbers also require supported metadata, except an active tour can accept an exact option 1–5 with no language detection. |
| Empty or punctuation-only result | Retry once, then offer bilingual guidance. |
| Missing or empty language metadata, or language metadata conflicting with the script | Retry once. Reject if still indeterminate. |
| Unsupported script including Thai, mixed supported and unsupported scripts, or unsupported language code | Reject immediately. |
| Malformed metadata, non-text response, or Unicode controls including line breaks | Reject immediately. |

| Failure | Retry policy |
|---|---|
| Connection failure, timeout, HTTP 408/409 or 5xx | At most one retry within the overall deadline. |
| HTTP 429 | Retry only within the deadline and after the provider's applicable delay. If no delay is specified, wait 250 ms. |
| Other HTTP errors or an accepted result with unrecognized intent | No STT retry. |

The dedicated async client disables SDK retries and reopens the audio for each
attempt. The provisional limits are six seconds per attempt and twelve seconds
overall for STT including client entry and shutdown, with a separate
twelve-second download budget. These are
evaluation settings. One voice upload/download and STT sequence at a time is
admitted per process. Concurrently executing voice handlers receive guidance
while the slot is busy. Telegram and PTB still have their existing update queues.
Telegram must report a duration greater than zero and at most 120 seconds.
Missing reported size is allowed. Reported sizes are checked when present, and
downloads are capped at 10 MiB during streaming. Only HTTPS downloads within
the configured Telegram file base are supported. Local Bot API file paths,
redirects and compressed HTTP responses are rejected.

Script validation cannot prove language, correct speaker intent, or verify
client-name accuracy. A plausible mistranscription can still reach the existing
intent parser. Voice deletion still requires exact client resolution and the
existing scoped confirmation. Audio is sent to the transcription provider and
accepted transcripts may reach the existing intent provider. Locally, only fixed
voice event categories and the existing restricted synthetic diagnostic metadata
are logged. Cancellation prevents routing, but provider-side processing may
continue for audio already submitted.

Read-only voice lookup captures the complete name in supported lookup phrases.
Compound requests and spaces between consecutive Chinese name segments require
a typed `/get_client` request. Legitimate names containing connector characters
such as 和, 与, 與, 及, or 或 can also require typed lookup. The grammar cannot
recover words that transcription omitted or distinguish every possible list of
names from one long name.

A unique exact full-name voice lookup can show a report immediately. Other
matches may show up to three names in an authorized private chat. Use
`/select_client <request_token> <choice>` to open the selected report or
`/cancel_client_lookup <request_token>` to discard the preview. The preview
expires after five minutes, is bound to the original user and chat, and is
cleared by a restart. Candidate selection requires a valid unique CRM ID and
rejects records that were deleted or renamed after the preview. Typed
`/get_client` keeps its existing matching rules.

For grounded voice names containing Han characters, the bot checks the local
OpenCC and pypinyin dictionaries and scans the same XML snapshot used for the
report. It ranks literal exact names first, Simplified/Traditional equivalents
second, and tone-aware Mandarin homophones third. An exact Chinese report
requires a complete scan and a single plausible record with a valid, unique
UUID. An exact spelling alongside a homophone still requires selection in a
private chat. Mixed names preserve their non-Han segments. Prefix and fuzzy
suggestions are used only when a complete scan finds no primary match.

The local matcher allows 80 code points per name, 500 candidate rows,
4,096 distinct Han pronunciation lookups per scan, and eight alternate readings
per character. It asks for typed lookup if the dependencies fail, the scan
cannot complete, or the plausible set contains more than three names,
indistinguishable names, or an invalid identity. It does not truncate those sets
to fit a preview. The matcher does not send customer lists or pronunciation
data to providers. Dictionary readings can miss rare or regional pronunciations.

Before rollout, independently review the offline tests. With separate approval,
use an isolated test bot, disposable synthetic CRM data and consented synthetic
recordings to verify model access and response metadata. Exercise short Simplified
Chinese, Traditional Chinese, English and mixed-language utterances, accented
names, tour digits, silence, Thai and ambiguous audio. Record aggregate results
for metadata, accuracy, retry rate, latency and routing, and verify that
deletion requires confirmation. Review the results before enabling voice in
Production. Deploy with voice disabled if evaluation is pending. For rollback,
set `VOICE_ENABLED=false` and restart to retain text workflows.

Review SNAPSHOT_MANIFEST.json and SNAPSHOT_REVIEW.md before initializing Git.
