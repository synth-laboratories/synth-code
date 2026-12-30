# Local event views

This example projects one synthetic Whiteboard question in Python, TypeScript and Lua.
The same payload and version reach each reader. The preview requires Python with the
Synth Code dependencies, a Node runtime with TypeScript type stripping and Lua.
Run `PYTHONPATH=python python3 examples/event_views/preview.py` in the checkout.
No model, network address or outside account is involved.

Use the SDK's `board_events()` or `observation_events()` as small reference catalogs.
The host supplies an authenticated `EventScope` and a private `EventLedger`.
A package gets access to scoped operations through its host. Keep the raw database
connection and the ability to grant or revoke permissions inside the trusted host.

## Authoring

Declare `EventContract(name, version, arguments, payload)` using closed object
schemas. The required `resource` argument selects one object under the enrolled
identity. `EventCatalog.preview` validates a sample without opening the ledger.
Version 1 uses the declared name. Breaking versions receive a new wire name
such as `board.question.created.v2`. Preserve the original definition and rule
while admitted work still needs them. A missing pin blocks a claim.

Choose a durable occurrence for a committed change. Publish ephemeral presence as a
push-only transient signal, or use push-only latest state when a new reader needs
the current value. Both stay in memory and reach live MCP peers only.
Mounted routes require durable occurrences and refuse volatile subscriptions
with `occurrence_required`. An ordinary observation defaults to
`EventAction.PROJECT`. Authorize wake, forwarding, edits and spending separately.
Events carry no grants. Keep raw pointer streams, recordings and private draft
data out of the source contract.

## Host lifecycle

1. Bind the account, installation, workspace, resource, session and grant generation
   from the authenticated host. Construct the catalog and ledger. Advance the
   generation whenever permissions, account binding or role ownership change.
2. Register a consumer for each destination with `subscribe`. For a local mutation
   call `commit` with the SQL callback that writes the change. The callback uses
   the supplied connection and performs no transaction control or external I/O.
3. Pass only the intended consumer its claim. An operation ID remains stable
   through retries. Treat every claimed operation as uncertain until the effect
   owner returns a receipt. A lost reply requires reconciliation. Only confirmed
   non-application permits retry. Supply the claim's attempt number to `finish`.
   Never let untrusted payloads supply the provider receipt or retry decision.
4. For observations, read a replacement snapshot through the host's current
   authorization. A refresh hint carries only its revision. Apply the snapshot
   with `finish`. Recheck the selection before saving a proposed edit.
5. Restore `pending` operations after restart. Keep uncertain operations held.
   A resync requires an authorized snapshot and its matching position.
   Stop a subscription by revoking the scope and cancelling the transport.
   A new grant generation never silently resumes old effects.

## Transport

`synth_code.plugin_events.mcp_adapter.EventServer` serves an explicitly attached
stdio session. Its `handle` and `tick` methods also work in a host event loop.
`EventClient` returns requests to an already authenticated host transport.
The host controls polling cadence, request deadlines, credentials and cancellation.
Neither adapter initiates a connection by itself. Discovery needs the extension,
and the producer requires an external publishing grant. The host must identify
the actual server and principal independently of the server's self-description.

The implementation targets the [MCP Events Beta](https://github.com/modelcontextprotocol/ext-events/blob/537c03d0815f422ce2b347651185164d53abbd32/specification/beta/events/events.mdx)
with MCP 2026-07-28. Synth uses namespaced occurrence metadata for the producer,
revision, cause and optional actor role. The verified peer contract uses finite
catalogs, one-page lists and exactly matching JSON schemas. Poll and push are
supported. Webhook-only subscriptions are unavailable.

Standalone peer processes can run in either direction over stdio, and the host
ledger covers callback failure, replay and restore without exposing raw frames
or transport handles.

## Managed discovery

Bundle `events.ts` and `question.ts` alongside the usual plugin manifest and Python
projection. The package needs an approved `event_subscribe` grant and a projection
named `question` whose source events include `board.question.created`. The basename
of the re-export in `events.ts` identifies that projection. Use the exact two-export
form shown here, with the contract expressed as a JSON literal. The host rejects
computed declarations and unexpected statements. Discovery never evaluates package
code. A TypeScript view imports `project` from `./events.ts`. The host continues to
deliver to the mounted Python projection through its confined worker.

An embedding host with the MCP feature can discover this package by its enabled id.
The example assumes an authenticated `exchange` returning one response per request,
an authorized `scope`, and a ledger with the matching contract.

```python
from synth_code.plugin_events.managed import ManagedSubscription

view = ManagedSubscription(ledger, scope, workspace, "questions")
[listing] = view.accept(exchange(view.discover()))
view.accept(exchange(listing))
request = view.subscribe()
```

Send the returned request over the same transport. Pass every reply or notification
to `view.accept`, including the stream activation. Send any follow-up requests it
returns. The client prefers push and falls back to mutually supported polling.
For each entry in `view.receipts`, call `view.route.deliver(ledger, entry.operation)`
from the trusted dispatcher. Use `view.trace()` for a redacted summary. Keep raw
frames, operation objects and paths private. This API opens no listener and grants
no authority to run TypeScript on the host.
