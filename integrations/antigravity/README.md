# Codex AGY compatibility host

This is a direct source fork of [OpenAI Codex](https://github.com/openai/codex).
Codex lives at the repository root. Rust changes are committed directly in
`codex-rs/`; this directory contains the Python bridge, packaging and tests.
There is no Codex submodule, generated source patch, or duplicate Rust module.

**Known desktop limitation:** the installed desktop can reject native-tool
connections from the custom runtime with `missing-code-signing-identity`.
This can affect browser access from the custom model host. Local Work's separate
executor is now explicitly routed to the bundled CLI; desktop acceptance after
restart is still required for task-workspace creation. The integration does
not disable or modify the app's signing checks. Automated engine tests do not
establish compatibility with these native desktop services. See the [bundled computer-use investigation](docs/bundled-computer-use.md) for the observed native-pipe rejection and the prerequisites for an authorized AGY relay.

This project adds Gemini Neon and Carbon to native Codex chats through a separately installed Codex host build and a local Antigravity service. ChatGPT's desktop and mobile clients are unchanged. The bundled Codex CLI and normal terminal `codex` executable are not replaced. Agent Companion and DSH are independent projects and are not modified.

The host implementation passes 72 Python tests, two Rust catalog tests, two configuration-routing unit tests, 39 native protocol scenarios, and 14 scenarios against real AGY and GPT engines. An additional backend check verifies all three permission presets and a Full access downgrade against real AGY. Release packaging verifies the exact executable and runtime against the native and live-engine results. Desktop/mobile acceptance still requires restarting the app onto the installed host and checking the native UI; automated reports do not establish that result. See local `artifacts/` for observed results, including exact disposable chat IDs and cleanup checks; those reports are excluded from Git.

## Ownership and source boundary

| Responsibility | Owner | Our change |
| --- | --- | --- |
| Chat identity, sidebar, native history, unread/completion UI, mobile transport | Stock Codex/ChatGPT | None to client code or native database schema |
| GPT inference, authentication, tools, compaction | Upstream Codex | Original execution path retained |
| Additional model/effort entries | Codex models manager | Merge two exact AGY model IDs into picker and metadata paths |
| Selecting an engine for the next turn | Codex core | Exact model allowlist dispatch before GPT sampling/compaction |
| AGY sessions, execution, engine permissions | Official `agy acp` | No AGY binary changes |
| AGY turn state, approval IDs, native-session mapping, history cursor | `codex_agy` service | New private SQLite database and replayable event log |
| Native progress and approval presentation | Codex core adapter | Project AGY events into existing native lifecycle events |
| Cross-engine history | Adapter and service | Message-only context handoff; detailed evidence available through `read_chat_history` |
| Distribution and rollback | This project's scripts | Versioned release directory, host launcher, user launch agent |

`upstream.lock.json` records the upstream base revision and matching desktop
version. The fork's commits preserve upstream ancestry. `scripts/release_inputs.py`
hashes the actual Codex source and bridge runtime; packaging also records the fork
revision. Source changes are not reconstructed from a patch.

The app bundle and its stock CLI remain untouched. The launcher rejects a
mismatched bundled CLI version. A local build stages the matching app's unchanged
`codex-code-mode-host` helper and verifies `runtime-assets.json`; that helper is
not included in Git or intended as a public binary redistribution.

## Behavior

- `agy-gemini-neon` and `agy-gemini-carbon` route only to AGY. All other model IDs retain the GPT path.
- Intensity options come from AGY's advertised configuration. Verified with AGY 1.5.20: Neon low/medium/high/xhigh, Carbon low/medium/high. Unsupported choices fail before dispatch.
- Native permission presets map to AGY per chat: **Ask for approval → `accept-edits`**, **Approve for me → `auto`**, and **Full access → `--dangerously-skip-permissions`**. AGY owns permission enforcement; these choices do not reproduce Codex's sandbox inside AGY. Custom/read-only profiles and `never` with a restricted sandbox are rejected before AGY dispatch rather than treated as Full access.
- Permission changes apply to the next settled turn. Entering or leaving Full access replaces only that chat's ACP process and loads its existing session without replaying a prompt. Plan mode selects AGY's advertised Plan mode and disables the bypass flag; leaving Plan applies the currently selected permission preset. Older hosts that omit the mapping retain AGY `default` and never inherit bypass from an earlier turn.
- Engine changes apply to a new settled turn. An unresolved AGY operation blocks the same chat from starting work on either engine. Independent chats can continue.
- Workspace migration must preserve the same native AGY session and delivery cursor. Active or uncertain turns block a move; history lookups cannot move another chat. Retrying an already recorded turn must never restore its old workspace or replay its prompt. AGY 1.5.20/1.5.21 ignore a changed `cwd` during `session/load`, so the bridge closes the old worker, backs up the native session database, atomically updates only its saved workspace metadata, and loads the same session in the new directory. Transcript tables and unknown metadata stay unchanged. Backups are private files under the bridge state directory’s `workspace-backups`; a durable native-workspace cursor makes recovery after a crash idempotent. This adapter checks the exact verified AGY version and database schema and refuses incompatible formats before prompting. Live validation checks actual command execution after moving and returning.
- The receiving AGY session receives ordered user/assistant messages, a bounded snapshot reference, and the current request. Tool traces and private reasoning are not injected as instructions. Detailed tool evidence is paginated and readable on demand.
- AGY answers are persisted as native assistant messages, so GPT receives them through its normal conversation history. The native history reader exposes AGY tool records without fabricating GPT tool calls. Raw rollout messages and native UI projections are reconciled by turn and ordered occurrence, retaining original event IDs/cursors and genuine repeated messages. Existing duplicate caches are reconciled when read; native transcripts are never rewritten.
- Parent/side-chat lineage is recorded separately. Parent messages are reference context; a side chat is instructed to answer only its current request. Side-chat results do not automatically continue or merge into the parent.
- Local image bytes are supported when AGY advertises images. Uploaded image IDs are resolved by Codex's native attachment store and downloaded through its policy-aware client; credentials and signed URLs are not forwarded to AGY. Downloads are capped at 8 MiB per image, with a 16 MiB total control-message limit. Unsupported or unresolved attachments fail explicitly. Audio is not advertised by AGY 1.5.20. Remote execution workspaces are not treated as local Mac paths.
- Command approvals that fit AGY's exact one-time allow/deny choices use a native human-command approval card. The adapter recognizes real AGY `run_command` payloads (`kind: execute`, `rawInput.CommandLine`) and the legacy `command` field. Other actions use Codex's native tool-approval interface with structured arguments. The dedicated `mcp_codex-history_read_chat_history` tool is preauthorized for `messages`, `search`, `event`, and `status` in every mode; the bridge selects its exact one-time allow choice and records `approval.autoAllowed`, without displaying a human card. This exception does not apply to arbitrary tools or commands. Broader AGY scopes use a native permission form with the exact backend choices; the adapter never invents a remembered approval. Conflicting command fields use tool approval rather than presenting an ambiguous command. Decisions are scoped and idempotent; they do not confer Codex sandbox permissions on AGY. Other requests AGY still emits in `auto` mode go directly to a human, without a second Codex reviewer. Read-only history inspection accepts any local chat ID, including links discovered inside another chat; it never resumes, edits, archives, or approves work in that chat.

The native app receives AGY activity as ordinary tool activity, not an MCP connector/source. The presentation conversion also applies to saved history; original events and IDs remain intact. Only this adapter’s `Antigravity` + `agy-tool-` records without connector/plugin attribution are converted, and no client tool-execution request is generated.

Tool cards use AGY's `toolSummary` (falling back to the tool name) and display actual text/image/diff output rather than a serialized ACP envelope. Full original events remain available through history reads. The known AGY terminal network-warning chunk is classified as a failed turn and excluded from assistant prose, even when AGY reports `end_turn`. Partial progress is retained. Read-only bridge event polling reconnects up to five times using native Codex retry notifications and the existing event cursor; it never resubmits `session/prompt`. A terminal model-server failure is shown as an error requiring retry/continuation, not a false “retrying” status.

## Durability and recovery

The bridge owns a private Unix socket and SQLite WAL database, in a directory owned by the local user. Files are private to that user. It does not read or rewrite Codex credentials, and strips Codex API credential environment variables from the AGY process.

Every accepted turn is durably recorded before dispatch. A unique active-turn constraint prevents overlapping work in a chat. Reconnecting clients read events by cursor. Native turn recovery looks up the existing bridge turn instead of resending its prompt. Repeated approval responses with the same decision are harmless; changed, expired, or detached approvals are rejected.

Cancellation is a request until AGY confirms a terminal result. Codex's task-abort cleanup waits for that confirmation; if it cannot confirm, it reports the uncertainty and retains a durable route guard. A service crash marks in-flight work uncertain and does not retry it. Acknowledging uncertainty is an explicit reconciliation action, never an instruction to replay effects.

State is separate from Codex's storage. Rollback preserves native transcripts and bridge state. Unresolved work must be reconciled before switching or stopping the service for deployment.

Idle ACP processes are released after 15 minutes or when the idle cache grows beyond eight execution sessions. Saved native session IDs are retained. The catalog is refreshed every 30 minutes; its disposable probe session is deleted by exact ID and checked against AGY's saved-chat list. A refresh failure preserves the last catalog, while every actual dispatch still verifies the model and effort with AGY.

## Build and validation

Clone normally:

```sh
git clone https://github.com/Y77CH/codex-agy.git
cd codex-agy
git remote add upstream https://github.com/openai/codex.git
cd integrations/antigravity
```

Python 3.11+ is required, with no runtime package dependencies. Install the pinned
Rust toolchain into `.toolchain` (`CARGO_HOME=.toolchain/cargo` and
`RUSTUP_HOME=.toolchain/rustup`), or set `CODEX_AGY_TOOLCHAIN` to an existing toolchain
root with `cargo/` and `rustup/` directories. The Rust version is in
`upstream.lock.json`. `scripts/cargo.py` normalizes the upstream release's local
workspace package versions in Cargo.lock with before/after hash verification.
External dependency versions and checksums are unchanged.

Run from this integration directory:

```sh
PYTHONPATH=src python3 -m unittest discover -s tests -v
python3 scripts/cargo.py test -p codex-models-manager --release --lib agy_catalog --locked
python3 scripts/cargo.py build -p codex-cli --release --locked
python3 scripts/stage_runtime.py --binary ../../codex-rs/target/release/codex
python3 scripts/validate_host.py --binary ../../codex-rs/target/release/codex
python3 scripts/validate_live_host.py --binary ../../codex-rs/target/release/codex
```

`scripts/validate_host.py` uses the real custom Codex host with fixture engines and isolated native storage. `scripts/validate_live_host.py` uses real AGY and GPT authentication for echo and read-only fixture checks, then archives its recorded native Codex chats and removes its AGY sessions. `scripts/validate_native.py` is an additional ACP-only diagnostic. Exact IDs are recorded before cleanup and checked against active/saved-chat lists. Production and active development chats must never be cleaned up by title matching.

Packaging requires successful native protocol and live-engine reports for the exact executable SHA-256 and runtime fingerprint, with test-chat cleanup complete. Desktop/mobile acceptance follows activation; these reports do not substitute for testing the app UI.

Automatic build/test CI triggers are disabled at the repository owner's
request. The Antigravity, blocking, postmerge, full Rust CI and V8 canary workflows
retain manual/reusable entry points; pushes and pull requests no longer launch
those test suites automatically. Release and issue workflows are unchanged.
The Antigravity workflow can be run manually for Linux/macOS fixture tests and
Rust formatting. Upstream's broader workflows require additional runners and
CI services; they are not claimed as passing. Local native build, real-engine
validation and disposable-chat cleanup remain release requirements.

Release acceptance includes:

1. Unified model catalogs preserve the original GPT models, with both AGY profiles and truthful efforts.
2. Native AGY streaming, tool progress, plans, approval/rejection, final completion, and cancellation.
3. GPT regression through its original engine, including authentication and tool execution.
4. Same-chat GPT → AGY → GPT handoff; no duplicated requests, lost messages, or replayed tool actions.
5. GPT main/AGY side chat and the reverse, preserving independent models and reference-only inheritance.
6. Host/client reconnect, service crash, stale approvals, uncertain-effect handling, and no duplicate execution.
7. Native history survives restart; large trajectories can be read in chunks on demand.
8. Native phone picker, new chat, effort selection, approval, completion/unread indication, and switching back to GPT.
9. Matching-version install, idle upgrade, rollback, and rejection of an incompatible app update.
10. Every disposable test chat is archived or removed, with exact-ID verification recorded.
11. Real `CommandLine` requests use command approval cards; Full access downgrades restore approval, preserve the AGY session, and cannot affect another chat. Plan suppresses bypass and restricted profiles cannot become Full access.
12. Dedicated history reads complete without human approval in all modes; linked-chat reads are not blocked by a direct-reference allowlist. Other non-command permissions use native tool approval rather than question cards. Cancel, reject, reconnect, and invalid widened-scope replies cannot silently grant permission.
13. Native history refresh does not duplicate messages; existing duplicates, attached images, repeated text, pagination, snapshot bounds, and delivery cursors are covered by regression checks.

## Installation

After building and validating the host:

```sh
python3 scripts/package.py --binary ../../codex-rs/target/release/codex
python3 scripts/manage.py install dist/BUILD_ID
python3 scripts/manage.py activate
```

Installation uses `~/.local/share/codex-agy/releases/BUILD_ID`, an atomic `current` symlink, and `~/.local/bin/codex-agy`. The service runs under a user launch agent. Desktop activation uses the app's existing `CODEX_CLI_PATH` override. Already running app processes must be restarted when their work is settled. For an upgrade that enables history preauthorization, `python3 scripts/approve_pending_history.py` applies that policy to matching pending history cards from the older service without restarting work; it does not approve any other tool. No original terminal command, app bundle, or GPT provider setting is overwritten.

Activation also sets the app's dedicated `CODEX_TPP_LOCAL_EXECUTOR_CLI_PATH` to
the unchanged bundled CLI. Without that separate setting, the desktop inherits
the custom model-host override for its Local Work executor too. Workspace
preparation then crosses a native service boundary that checks executable signing
identity. Model turns remain on the AGY-capable host; the separate executor uses
the app's original implementation and permissions. Activation refuses an
unrelated existing executor override, records the prior value, and restores both
routes on failure or rollback. Login restoration preserves a later user edit.
Changing this setting requires restarting the desktop; a healthy model chat does
not prove that the separate executor has switched.

```sh
python3 scripts/manage.py status
python3 scripts/manage.py rollback
# These commands also travel with an installed release:
~/.local/bin/codex-agy --agy-status
~/.local/bin/codex-agy --agy-rollback
```

Rollback restores the previous desktop override and stops the managed bridge when idle. Restart the desktop app afterward to use the bundled host again. Release files and conversation state remain available for recovery.

## New-chat configuration compatibility

If ChatGPT displays “Local Work cannot use a REPL CLI path set in env”, check for a literal `CODEX_CLI_PATH` under `[mcp_servers.node_repl.env]`. New-chat setup rejects that override. The app already supplies its selected host through `CODEX_APP_RUNTIME_CLI_PATH`, inherited by the registered REPL's `env_vars`.

For a conflicting literal that points to this project's `~/.local/bin/codex-agy`, run `python3 scripts/repair_local_work.py --apply`. It backs up the configuration privately and removes only that setting after checking runtime inheritance. It refuses to remove an unrelated CLI override. Omit `--apply` to inspect whether a repair is needed.

The desktop can recreate that literal during startup. The fork now normalizes
configuration writes atomically: when `CODEX_AGY_LAUNCHER` identifies the managed
launcher and runtime inheritance already exists, it removes only that launcher's
literal from `node_repl` or `cua_repl`. Unrelated overrides remain untouched.
Normal managed-config restrictions and version checks still apply. The host
protocol suite repeats registration across restarts to check persistence.

This fixes configuration persistence; it does not grant an unsigned runtime
access to signed desktop services. Restarting alone does not resolve that issue.

## Updating from upstream

`main` is the maintained integration branch, based on the upstream release
matching the supported desktop. `upstream-main` preserves the pristine upstream
tip present when this fork was created; it is a snapshot, not an automatically
updated mirror. The full upstream history is retained.

Keep `upstream` pointed at `https://github.com/openai/codex.git` and `origin` at
this fork. Start an upgrade branch from the maintained fork branch, fetch upstream
tags, and merge the release matching the intended desktop version. Resolve
conflicts directly in the source, update the compatibility pins, rebuild, and
run the tests above plus desktop/mobile acceptance before merging the upgrade.
Do not discard fork changes using a force-sync/reset operation.

The initial migration preserves the upstream base and the implementation from
legacy private-repository commit `9d3f4702c92318fa61eb5153ff3a67af494796a9`.
Only source is migrated: conversations, logs, credentials, runtime assets and test
evidence are excluded. The previous GitHub repository was deleted by its owner; its local checkout is retained for recovery.
