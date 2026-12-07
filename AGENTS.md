# AGENTS.md — working on infinall-bridge

Guidance for any AI agent (or human) maintaining this bridge. Read this before
touching code, config, or the production service.

## What this is

A single-file FastAPI bridge (`app.py`) that translates OpenAI-shaped chat
requests into Infinall Chat's native flow (multipart POST → `run_id` → SSE
event stream) and back. It holds **one** Infinall account session and serves
on `127.0.0.1:18612`. In production it sits behind a router as a custom node
(prefix `inf`).

## Hard rules

1. **Credentials never enter this repo, a log line, or a chat message.**
   `config.json` (bridge key), `credential.json` (the account's
   `refresh_token` cookie) and `account.json` stay on the host at mode `600`,
   gitignored. Refer to them by path only. If a task seems to require printing
   a credential value, the task is wrong — find another way.
2. **The refresh token rotates on use — persistence is sacred.** Every
   `/api/v1/auth/refresh` exchange returns a new `refresh_token` cookie and
   the bridge writes it back to `credential.json` immediately. Never run a
   second copy of the bridge against the same credential file, never copy an
   old `credential.json` over a newer one, and never "test the refresh by
   hand" outside the bridge — you can strand the account (the previous token
   only has a short grace window).
3. **Localhost only.** The service binds `127.0.0.1`. Do not change the bind,
   add CORS, or expose it publicly. Callers go through the router.
4. **Verification standard: the served `model` field.** A model counts as
   working only when a chat completion through the *router* returns HTTP 200
   **and** the response `model` equals the requested upstream id. A 200
   alone proves nothing (this platform silently degrades unknown ids to
   Opus, and fallback chains can substitute models — the bridge forwards the
   platform's routed-model report precisely so this check stays meaningful).
5. **No router/combo surgery without an explicit owner order.** Pairing the
   node, registering models, and wiring combos are separate decisions. A
   bridge change does not authorize catalog changes.
6. **The chat handler must stay a plain `def` — never `async def`.** All
   upstream I/O in this bridge is blocking (urllib + SSE reads that can run
   100+ seconds). Inside an `async def` handler that freezes the event loop:
   every other request — including `/healthz` — queues behind one slow chat
   until clients time out. As a sync `def`, Starlette runs the handler in the
   threadpool and requests proceed in parallel. This bug shipped once
   (2026-11-29) and took the bridge down under member load; the fix is commit
   `56c7252`. Do not "modernize" it back.

## Architecture in 60 seconds

- `app.py` — everything: config load, token refresh thread/lock, SSE
  translation, `/healthz`, `/readyz`, `/v1/models`,
  `/v1/chat/completions` (stream + non-stream).
- Upstream base: `https://app.infinall.ai/api/v1`
  - `POST /auth/refresh` — cookie → 15-min access token (+ rotated cookie)
  - `POST /chat/api/chat` — multipart → `run_id`
  - `GET /chat/api/runs/<id>/events` — SSE; the `{"type":"model", …}` event
    names the model that actually served
  - `GET /chat/api/models` — upstream catalog source of truth
- Config: `config.json` → `{bridge_key, credential_path, port}`.
- Tool calls are a **prompt-level shim** (`build_tool_preamble` /
  `parse_tool_calls` in `app.py`): the upstream has NO native client-tool
  channel (a multipart `tools` field is silently ignored — probed
  2026-12-01). Do not go looking for one; extend the shim instead. The model
  is told it is an **action planner** whose client executes the actions, and
  it emits fenced ` ```action ` blocks (` ```tool_call ` is also accepted).
  Keep that planner framing: tool-availability/policy wording makes the
  upstream system prompt win and the model refuses.
- Model list is a constant in `app.py` (`MODELS`) — keep it in sync with the
  upstream catalog and with the router's registered custom models.

## Common tasks

**Add a model**
1. Confirm the id exists in `GET /api/v1/chat/api/models` upstream.
2. Add it to `MODELS` in `app.py`; restart the service.
3. Register the same id as a custom model on the router node.
4. Verify per rule 4 (router call, served model exact). Only then call it
   done.

**Swap / add an account**
1. Sign up (email + OTP; a fresh address per account is mandatory).
2. Write the new `credential.json` (shape in `credential.example.json`),
   mode `600`.
3. Point `credential_path` at it (or run a second instance on another port
   for a second account — one instance holds exactly one session).
4. `GET /readyz` must report ready before routing traffic to it.

**Restart safely**
`systemctl restart infinall-bridge` — the service re-reads `credential.json`
on boot; the persisted rotation survives restarts. Check `/healthz` and
`/readyz` afterwards, then one router probe.

**Diagnose a failure**
- `/readyz` not ready → credential file missing/stale; check the journal for
  refresh errors before assuming the account died.
- Router 4xx "unknown model" → the id is not in `MODELS` or not registered
  on the node (remember: upstream never says this — the bridge does).
- Sudden 503s on one model → known platform behavior (per-model windows,
  ~15 min). Wait and re-probe before changing anything.
- Everything 401 from upstream → the refresh chain broke; the fix is a fresh
  signup session, not code changes.

## Testing checklist (before claiming any change works)

- [ ] `GET /healthz` → ok, `GET /readyz` → ready
- [ ] `GET /v1/models` lists exactly the intended ids
- [ ] Router chat call per changed model → 200 + served `model` exact
- [ ] One streaming call → proper OpenAI chunk stream
- [ ] One `tools` request → `tool_calls` with `finish_reason: "tool_calls"`, and a follow-up carrying the tool result answers from it
- [ ] `credential.json` mtime updated after a refresh (rotation persisted)
- [ ] `git status` shows no `config.json` / `credential.json` staged — ever

## Known quirks (do not "fix" these blindly)

- **Fallback chains are the platform's design**, including cross-provider
  ones. Transparency (forwarding the routed model) is our mitigation — do
  not suppress it.
- **Unknown ids degrade to Opus upstream.** The bridge's own model check is
  the only thing standing between a typo and a silently wrong answer.
- **Identity probes are meaningless** — the platform injects a system prompt
  that makes every model claim to be "Infinall Chat by OriMind". Judge models
  by behavior and metadata, never by self-report.
- **Promo economics expire.** The 0-credit Black Friday window ends
  2026-11-30; afterwards each account has 1,000 credits/month. Any capacity
  plan written during the promo is wrong by default.
