# Frontend bridge protocol 1.0

These public, synthetic fixtures are shared by Python and C# contract tests.
They contain no user configuration or credentials. The schema documents the
envelope; the codecs additionally enforce UTF-8 byte limits, depth, duplicate
keys, finite numbers and signed 64-bit integers.

- `valid-messages.jsonl`: one valid UTF-8 message per LF-terminated line.
- `invalid-messages.json`: cases with `name`, literal `frame` and `expected_code`.
- `envelope.schema.json`: the version 1 envelope structure.

The Python parent sends `hello` first. The frontend verifies the session and
major version, then replies with `hello`; capabilities are intersected and the
minor version is the lower supported value. Business requests begin only after
the handshake, and the frontend enables them after `app.bootstrap` succeeds.

Every message has `type`, `protocol_major`, `protocol_minor` and `session_id`.
Requests have `request_id`, `method` and object `payload`; mutations also have
`operation_id`. Successful responses have `ok: true` and object `payload`.
Failed responses have `ok: false` and `error` (`code`, `message`, `actions`).
Events have `event`, `stream_id`, positive integer `sequence` and object
`payload`. Object identity and revision values belong to the application and
are carried in the payload when required by that command.

JSONL frame content is limited to 1,048,576 UTF-8 bytes, excluding its LF and
optional preceding CR. Embedded newlines must be JSON-escaped. Empty lines,
partial EOF frames and untrusted stdout diagnostics are protocol failures.
JSON values are bounded to 32 nested levels, 10,000 array items, 256 fields per
object and 262,144 characters per string. Integers use the signed 64-bit range;
floating-point values must be finite, and booleans cannot be versions,
revisions or sequences. Timecodes used for edits remain integer milliseconds.

The in-memory router retains mutation identities for the entire synthetic
session. New mutations are refused when its operation capacity is exhausted;
existing operations can still be queried or replayed with the same identity.
The combined serialized request/result cache also has a 16 MiB budget. A new
mutation reserves room for one maximum-size reply before dispatch; it is
refused if retained operation results leave insufficient space. Replaceable
request replies may be evicted, and operation fingerprints are fixed-size
SHA-256 values. This is a wire-size budget; bounded object counts additionally
limit Python object overhead.
It makes no durability or exactly-once claim across process restarts or remote
services. Responses are matched by request identity, and a timeout never
authorizes a new operation identity for automatic mutation replay.

Progress can coalesce and is emitted at most once per stream per 100 ms.
Sequences are allocated when dequeued, so coalescing does not create gaps.
Critical events have reserved capacity. Critical overflow explicitly fails the
connection, and a terminal event removes older replaceable progress and rejects
late progress on that stream. The host must react by stopping new work and
cleaning up; an outbox is not itself a lifecycle manager.

## Production-mode additions

`hello.payload.synthetic` is `false` when the host serves real data. Domains register
their methods through `subforge_app/application/routing.py`; the capability list is the
merged method table (up to 512 names). Commands that need a user decision answer with
`{"status": "needs_decision", "decision": {decision_id, scope, options, expires_in_ms}}`
plus an explanatory `message`/`warnings`/`conflicts`; the frontend sends
`decisions.respond` with the same `decision_id` and `scope` and repeats the original
command with `decision_id` added. An answer is valid once, only for that scope, and
expires. Secrets (`api.update` `secrets`) travel only in requests, never in responses,
events or logs. An event may carry `critical: false` inside the host to mark it
replaceable; the wire format is unchanged.

### Speech and online-video domains (stage 2)

Methods: `speech.*` (`state`, `add_files`, `add_alignment`, `remove`, `clear`, `get_params`,
`update_params`, `preflight`, `start`, `stop`, `import_subtitle`; parity additions `reset_advanced`, `retry_timing`,
`direct_output`, `preview_source`, `log`, `clear_log`, `monitor_start`, `monitor_stop`) and `online.*` (`state`, `task_page`, `parse`,
`cancel_parse`, `result`, `remove_result`, `enqueue`, `pause`, `resume`, `suspend`, `cancel`, `retry`,
`remove`, `pause_all`, `resume_all`, `remove_finished`, `import_subtitle`, `queue_media`,
`set_options`, `set_auth`, `refresh_cookies`, `import_cookie_file`, `clear_partials`; parity additions `estimate`,
`task_details`, `reparse`, `partials`). Everything that
changes state is a mutation and needs an `operation_id`.

Events carry a **complete snapshot** (the latest one wins, so progress may coalesce):
`speech.changed` and `online.changed` (stream `app`; their payloads deliberately have no top-level
`state` key, which the outbox would read as a terminal marker), plus the critical one-off events
`speech.handoff` and `online.notice`. A page must request `speech.state` / `online.state` when it is
shown: the queues change while the page is not (for example a download handing its media over).
Cookie contents never appear in any response or event; only a configured/valid status does.

Speech parity: `speech.get_params` also returns `advanced_spec` (the host's parameter table: key, group, label, kind,
range, default) and `advanced` (the saved values); `speech.update_params` accepts those keys and validates them with the
table's ranges. `speech.add_alignment` takes `text_source` (`{kind: file|paste|preview, ...}`); `speech.start` may carry
`audio_track` (1-based) and `output_dir` (alignment runs). `speech.log` returns the merged or one file's recent lines.
Snapshots add `monitor` (folder monitoring state) and `can_retry_timing` per item. Online parity: `online.task_page`
also takes `state_filter`, `query` and `sort` (the host filters before paging; `task_matched` is the filtered count),
`online.set_options` takes the access/POT/subtitle options (`po_token` is write-only: only `po_token_configured` is
ever returned), and `online.notice` may carry `navigate` (`translation` or `speech`) for the automatic page switch.

Hand-off notices (C-H06): `speech.handoff` and `online.notice` are shown by the shell, not by a page (a page may no longer be showing when
the event arrives). Besides their earlier fields (`speech.handoff`: `item_id`, `name`, `imported`, `started`, `document_id`, `message`;
`online.notice`: `task_id`, `title`, `message`, `kind`, `imported`, `started`, `navigate`) both carry `severity` (`info`, `success`,
`warning` or `error`), `page` (where the result is: `translation`, `speech` or `online`), `id` (the de-duplication key: one notice per
event kind and object, so a repeated hand-off updates it) and `cost` (an automatic translation started, which uses the translation
API). A front end must fall back to the earlier behaviour when a field is missing: success when `imported` and a warning otherwise,
an id made from `item_id` / `task_id`, no "go to" button, no cost sentence.

Speech and online workspace fields (W7; every one is optional for a client, which falls back to the earlier behaviour when it is
missing):

- `speech.changed` / `speech.state`: every item adds `action` (`components` = the failure is a missing component, model or runtime and
  the component page installs it; empty otherwise), `error_code` (`components_missing`, `preflight_failed`, `process_exit`, `failed`;
  empty unless failed) and `stage_label` (the step of a running item, apart from `detail`); the snapshot adds `progress_overall`
  `{done, total, percent|null}` (finished of all queued items, a running item counted by its own progress). A failed preflight
  check from `speech.preflight` carries `action: "components"` when it names something the component page installs.
- `speech.get_params`: `advanced_spec` entries add `depends_on` (list of `{key, equals}`: the entry is meaningful only while every
  condition holds; `key` is another entry or one of the basic parameters `vad_enabled`, `whisper_output_format`), `max_ref` (another
  entry whose value is this entry's upper limit), `zero_label` (what the value 0 means, e.g. "官方默认（32）") and `unit` (the label no
  longer ends with the unit in parentheses); the reply adds `whisper_languages` and `backend_hints` (per compute device).
- Rejected settings: an error whose message is about one field adds the action `field:<key>` (`speech.update_params` keys, also
  `online.set_options` keys). The error object keeps its three members; the field is one entry of `actions`.
- `online.parse` takes `result_id` (a failed or cancelled result) with `use_cookies` instead of `urls`: the host parses that link again
  and replaces the old row. Failed results add `error_kind` (the classified media error code) and `recovery_actions`
  (`retry_without_cookies`, `refresh_cookies`, `reparse`); the snapshot adds `parse_progress` `{total, done, current}` for the batch being parsed.
- Download tasks add `speed` and `eta` (display text, empty unless trustworthy), `error_kind` and `recovery_actions`
  (`retry_without_cookies`, `reparse`; only what can help).
- `online.pause`, `resume`, `suspend`, `cancel`, `retry`, `reparse` and `remove` take `task_ids` (1 to 200 distinct ids) instead of
  `task_id`: one request, one snapshot, reply `{results: [{task_id, ok, error, code?}], snapshot}`; a task that refuses does not stop
  the others. `task_id` keeps working and keeps its earlier reply.

Download snapshots contain one bounded task page plus whole-queue `counts` and `task_total`.
`task_offset`, nullable `task_previous_offset` and nullable `task_next_offset` are host cursors;
`online.task_page` accepts a nonnegative `offset` and changes the selected page for later snapshots.
Clients retain task identity when refreshing and use the returned cursors, rather than assuming
that every page contains the maximum number of rows. Internal recovery parses may exceed the
visible parse-summary limit; their download tasks remain reachable through task pagination.
The online default `output_dir` is saved with the complete online-video settings transaction.

`documents.rows` similarly returns `next_offset` based on the rows actually emitted within the
UTF-8 byte budget. `has_more` determines whether to continue; `next_offset` advances within
the filtered result, rather than the original document positions. A row that cannot fit alone
fails explicitly with `row_too_large` instead of returning a nonadvancing page.

### Submission, terms, components and API tools (stage 3)

Methods: `submission.*` (`state`, `options`, `entry`, `add_videos`, `remove`, `update`, `update_source`, `reapply`,
`refresh_media`, `apply_tag_group`, `recommend`, `adopt`, `dismiss_suggestion`, `validate`, `submit`, `resubmit`,
`cancel`, `remove_task`, `clear_finished`, `save_draft`, `load_draft`, `delete_draft`, `test_login`,
`import_browser`, `import_cookie_file`, `logout`, `qr_start`, `qr_cancel`, `refresh_categories`, `set_defaults`,
`set_templates`), `terms.*` (`state`, `list`, `upsert`, `delete`, `set_enabled`, `move`, `import_file`,
`export_file`, `preset_activate|create|copy|rename|delete`), `components.*` (`state`, `resolve`, `check`,
`install`, `cancel`, `retry_official`, `approve_fallback`, `import_local`), `api.tools_state|check|fetch_models`
and the read-only `app.busy` (names of domains with running work; the front end asks before closing during an
upload).

Decisions (`needs_decision`, repeated with `decision_id`): `submission.submit`/`resubmit` (kind `submit`, bound to a
digest of exactly what will be sent plus the account fingerprint), `terms.*` saves (kind `common_words`, options
`disable`/`proceed`/`cancel`, valid for that one save) and `components.approve_fallback` (kind `fallback`, scoped to
one operation id and never remembered). A result may carry `labels` (option -> button text), `warnings` and `note`.

Events with complete snapshots: `submission.changed` (account, QR matrix while a login code is live, entry
summaries, queue, drafts), `components.changed` (only the changed components) and `api.tools_changed`, plus the
critical `components.notice`. Cookies, tokens and the QR link never appear; the QR code travels as rows of `0`/`1`.

#### Stage 3 additions (submission session, term drafts, component management)

- `submission.set_recommendation_options` (`auto_category`, `auto_tags`, `compact_prompt`; saved in the shared
  `bili_recommendations` settings group) and the read-only `submission.preview_templates` (renders unsaved
  templates and tag groups against one entry or sample data). `submission.options` returns `recommendations`;
  validations carry `issues` (`field` + `message`) and `issue_fields` in form order; `submission.changed` carries
  `active_entry_id` and `session_notice`. The host keeps the entry list in its own WinUI session file
  (`local_data/video_submission/winui_submission_session.json`, no credentials) and restores it at start-up.
- Whole-table term drafts: `terms.stage_rows` (chunks of at most 1000 rows) then `terms.replace_table`
  (`staging_id`, `count`, `expected_digest` from `terms.list`); `terms.import_preview`/`terms.import_rows` read a
  file for the draft without saving. A `common_words` decision lists the rows (`risks`, `risks_complete`); the
  repeated command may carry `disabled_rows` (a subset of the listed enabled rows) together with option `disable`.
- Components: `components.check_all`, `components.set_auto_check`, `components.set_override` (global FFmpeg),
  `components.versions`, `components.opencode` (`check|install|import|cancel`) and the read-only
  `components.details`/`components.links`. `components.changed` may carry `updates` and `opencode`; a
  `components.notice` may carry `level: "info"`. Scheduled and "check all" runs use the official source only.
- Settings and components page (W8, D-H8, D-H9): each `api.get` provider adds `kind` (`codex`, `opencode` = a local CLI without address and
  key, `compatible` = an OpenAI-style endpoint that may take `json_schema` and a reasoning effort, `hosted`); `local_cli` stays. A
  front end that gets no `kind` derives it from the provider name. Every `components.state` / `components.changed` component item adds
  `severity` (`ok|info|warn|error`: a failed operation or broken files is `error`, a failed official source waiting for the user's
  decision, an update or a repair is `warn`, working, not yet checked or simply not installed is `info`) and `last_checked_at` (epoch
  seconds of the last local inventory or finished check; `0` = never). Each `components.state` group adds `selector` (true for the groups
  with many near-identical entries, `whisper_models` and `hunspell`: one searchable selector and one card) and `unavailable` (why a group with
  no entries is empty, for example a resource lock that cannot be read; such a group is listed with `items: []` instead of being dropped).
  A front end without these fields falls back to the old behaviour (every entry a card, severity worked out from `phase`, `error` and
  `awaiting_consent`). `components.resolve` takes any list of ids, so a selector page checks only the entry it shows.

### Translation parity, window state and diagnostics (T01-T18, W06-W07, A01-A05)

Methods: `documents.import_folder`, `documents.merge_rows|delete_rows` (ids are renumbered; stale row revisions then
conflict), `documents.records|restore_record|discard_records|clear_finished` (removed files keep a restorable record),
`documents.resolve_source` (`keep_saved|reload` after the source SRT changed), `documents.link_video|relink_video`,
`documents.refresh_derived`; `translation.append|prioritize|pause|retry_checkpoint` act on the running task;
`translation.start` also accepts `scope: "documents"` with `document_ids`; `subtitles.check|check_stop|check_state|suggest|
add_term|dictionaries` (local subtitle check; `add_term` repeats the `terms.upsert` decision flow);
`window.get_state|save_state` (WinUI window rectangle and maximized flag) and `diagnostics.ui_stall|state` (UI-thread
stall reports; only a page identifier and a duration are logged).

Events: `documents.changed` (summaries with source and video-link state) and `subtitles.check_changed` (complete check
state, bounded to 1000 rows per tab). Task views gain `checkpoint`, `exports` and `auto_export`. `api.tools_state` also
returns `efforts` per side and model (Codex catalog), and `settings.get` returns `appearance_presets`, `accent_presets`
and `preview_density`.

### Submission page parity (W9, D-H1..D-H5)

- `submission.changed` / `submission.state` task views (D-H1) add `video_name`, `phase_index`/`phase_count` (position of
  `phase` in the host's stage order), `filename`, `uploaded_bytes`, `total_bytes`, `speed_bps`, `eta_seconds`
  (finite non-negative numbers or `null`), `indeterminate` (running without a percentage), `copyright`, `tid`,
  `tid_label`, `updated_at` (seconds since the epoch of the task's last change, or `null`), `archive_url`
  (host-built `https://www.bilibili.com/video/<bvid>` for a finished upload only), `suspected_archive_url` (the same
  for a "to be verified" task whose `published_bvid` is known) and `can_edit`. Existing fields are unchanged.
- `submission.task_to_entry` (D-H2, `task_id`) loads a failed or cancelled task into a new entry without queueing:
  `{entry_id, already_open, state, resume}` where `resume = {from_task_id, has_resume, published_hint}`; calling it
  again for the same task returns the same entry. The entry detail carries the same `resume` object. The uploaded
  parts stay in host memory and are reused by the next `submission.submit` (no video re-upload); a task with
  `published_hint` makes that submit use the stronger confirmation below. Other states raise `invalid_task_state`.
  The command changes host state, so it is a side-effect method.
- Submit decisions (D-H3, kind `submit`) add `facts` (`[{label, value}]`: account, title, video file name, category,
  type, reprint source, cover file name, subtitles) next to `message` and `warnings`, and `labels.proceed`
  (`确认投稿`; `我已确认不存在，仍要投稿` when the task's publish result is unknown). Facts hold file names only.
  A real submission still needs the one-use decision.
- `submission.options` category rows (D-H4) add `parent_tid`, `parent_name`, `child_name` (a first-level category
  without children is its own parent and has an empty `child_name`).
- Suggestions (D-H5): the entry's `suggestion` object always has `state` (`ok`, `empty`, `failed`, `cancelled`),
  `error` (redacted text for `failed`, else empty), `kinds` (still adoptable kinds; empty unless `ok`) and
  `requested_kinds`. Only `ok` counts for `has_suggestion`; `dismiss_suggestion` clears it (cancelling a request in
  flight leaves `cancelled`). `submission.adopt` keeps `kind` and optionally takes `tags` (a non-empty subset of the
  suggested tags, only with kind `tags`) or `tid` (a listed category instead of the suggested one, only with kind
  `category`); anything else raises `invalid_argument`.
