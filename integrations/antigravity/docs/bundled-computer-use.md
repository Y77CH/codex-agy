# Bundled computer-use investigation (2026-12-01)

AGY currently receives only the codex-history MCP server from `Session.connect`.
It has no forwarding route to the app's `cua_repl` tools. The installed app bundles
`unified-computer-use`, `@oai/cua`, `@oai/sky`, a Node REPL, and signed native Sky
service/client executables. Presence of those files is not an authorization grant.

## Observed test

A read-only call through this chat's existing, app-managed `cua_repl` tool,
`await cua.getState()`, failed for both surfaces:

- Native apps: `Sky Computer Use native pipe startup failed`.
- Browsers: `native pipe closed before response`.

The desktop log at 2026-12-01 12:05:53 UTC recorded repeated
`dynamic_app_tools_peer_rejected reason=missing-code-signing-identity` messages.
`codesign -dv` reports the custom host as ad-hoc signed with no TeamIdentifier;
the bundled Codex CLI has TeamIdentifier `2DC432GLL2`.
No UI was changed, no permission prompt was approved, and no test chat was created.

## Route and boundary

The viable architecture to investigate once the app accepts the custom host is
an owner-scoped relay from AGY's MCP calls back to the native chat's registered
`cua_repl` tools. The relay must use normal host tool dispatch, preserving tool
instructions, permissions, media results, cancellation, manual takeover, and
browser completion. It must not launch an independent unrestricted desktop
controller or copy another chat's authorization context.

The normal native route is currently rejected even before adding the AGY relay.
The existing supported Local Work executor override already points to the signed
bundled CLI; it does not repair this chat's computer-use native-pipe connection.
No supported custom-host authorization/delegation route was established in this
inspection. A working AGY computer-use implementation is therefore not shipped.
No signing checks, app bundle files, or browser authorization identities were changed.

Next prerequisite: a supported app-managed authorization route for the custom
host (or vendor support for an external inference backend within its signed host).
After that, implement the scoped relay and verify it first with read-only app/tab
inventory before advertising computer-use tools to AGY.
