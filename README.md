# infinall-bridge

An OpenAI-compatible bridge for **Infinall Chat** (`app.infinall.ai`), so the
frontier models inside Infinall can be used from any OpenAI-shaped client or
router — including a 9Router-style panel as a plain custom node.

```
OpenAI client / router ──► infinall-bridge ──► Infinall Chat API
        ▲                  127.0.0.1:18612      (multipart → run_id → SSE)
        └── response `model` = the model that ACTUALLY served the request
```

## Why a bridge at all?

Infinall's chat API is not OpenAI-shaped: sending a message is a multipart
POST that returns a `run_id`, and the answer streams back over a separate SSE
endpoint. No stock router executor can carry that, so the translation lives
here, in one small FastAPI service (`app.py`, stdlib HTTP — no exotic deps).

Two design points worth knowing:

- **Auth is a rotating cookie, not a key.** The durable credential is the
  account's `refresh_token` cookie. It *rotates on every refresh*, so the
  bridge persists each rotation back to disk. Lose the file, lose the account.
- **Routing stays honest.** Infinall has designed fallback chains — if a
  primary model errors, another frontier model may serve the request. The
  platform announces the actually-routed model in its event stream, and the
  bridge forwards that as the response `model` field. A fallback is therefore
  visible in your logs, never silently hidden behind the requested label.
- **Concurrency is threadpool-shaped on purpose.** Upstream responses can
  take 100+ seconds, and all upstream I/O is blocking — so the chat handler
  is a plain sync `def` and Starlette serves requests in parallel from its
  threadpool. One slow chat never queues the others (or `/healthz`) behind
  it.

## Models

| Model id | Name | Platform fallback chain (published) |
|---|---|---|
| `claude-opus-5-5` | Claude Opus 5.5 | opus-5-pool, opus-5, sonnet-5-5, gpt-6-astra |
| `claude-sonnet-5-5` | Claude Sonnet 5.5 | sonnet-5, opus-5, gpt-5.6-sol |
| `claude-fable-5-2` | Claude Fable 5.2 | fable-5-1, fable-5, opus-5-5, gpt-6-astra |
| `gpt-6.2-astra` | GPT-6.2 Astra | gpt-6-astra, 5.6-sol-pool, 5.6-sol, opus-5-5 |
| `gpt-6.2-sol` | GPT-6.2 Sol | 6.2-astra, 6-astra, 5.6-sol, sonnet-5-5 |
| `FW-GLM-5.3` | GLM 5.3 (Zhipu) | Kimi-K3.1-Pro, sonnet-5-5 |
| `Kimi-K3.1-Pro` | Kimi K3.1 Pro (Moonshot) | FW-GLM-5.3, sonnet-5-5 |

All 7 verified end-to-end through a router on 2026-11-29: HTTP 200 with the
served `model` exactly matching the request. A behavioral masking audit
(35/35 probes, 163K-token context test, family style fingerprints) rates
every label **genuine-looking** — details in
[docs/REVERSE-ENGINEERING.md](docs/REVERSE-ENGINEERING.md).

## Quick start

**Prerequisites:** Python 3.12+, an Infinall account (signup is email + OTP
only — see the RE notes).

1. **Capture the credential.** After signup, save the session cookies to
   `credential.json` (shape: [credential.example.json](credential.example.json)).
   The only field the bridge needs is `cookies.refresh_token`.
   `chmod 600 credential.json` — it is a live account credential.

2. **Configure.**

   ```bash
   cp config.example.json config.json
   # set bridge_key to a random local secret, credential_path to your file
   chmod 600 config.json
   ```

3. **Run.**

   ```bash
   pip install -r requirements.txt
   uvicorn app:app --host 127.0.0.1 --port 18612
   ```

   The bridge binds **localhost only** by design. Do not expose it directly;
   put a router or a reverse proxy in front of it.

4. **(Optional) systemd.** `infinall-bridge.service` is the production unit —
   adjust the venv path and working directory, then
   `systemctl enable --now infinall-bridge`.

## Endpoints

| Route | Notes |
|---|---|
| `GET /healthz` | Liveness → `{"status":"ok"}` |
| `GET /readyz` | Session readiness (account loaded, token fresh) |
| `GET /v1/models` | The 7 chat models, OpenAI-shaped |
| `POST /v1/chat/completions` | Streaming and non-streaming; requires `Authorization: Bearer <bridge_key>` |

## Tool calls

OpenAI-style `tools` / `tool_choice` and legacy `functions` / `function_call`
are supported, streaming and non-streaming — implemented as a **prompt-level
shim**, because the upstream chat API has no native client-tool channel: a
`tools` field in its multipart body is silently ignored (probed live on
2026-12-01 — the model answered from memory and said it had no tool). So the
bridge:

- describes the client's tools as a client-side **action planner** — the model
  chooses actions, the client executes them — appended to the current user
  turn, with a concrete example;
- asks the model to emit calls as fenced ` ```action ` blocks (` ```tool_call `
  is also accepted);
- translates those blocks into OpenAI `tool_calls`
  (`finish_reason: "tool_calls"`), and renders assistant `tool_calls` and
  `tool`/`function`-role results back into the conversation history on
  follow-up requests.

The planner framing is deliberate: asking the model to "use a tool" made it
answer "that tool is unavailable" and refuse about half the time, because the
upstream system prompt asserts that no tools exist. The planner framing plus a
concrete example was 100% across live probes (3 models × 2 trials, plus
parallel calls and follow-ups).

`tool_choice: "none"` disables the shim; `"required"` and named-function
choices are passed through as instructions in the preamble.

Other client-compatibility details handled by the bridge: `developer` role
treated as `system`, `stream_options.include_usage` (final usage chunk), an
opening assistant-role stream delta, `GET /v1/models/{id}`, and ignored
sampling parameters (`temperature`, `max_tokens`, `top_p`, `stop`, `seed`, and
friends — the upstream API does not expose them).

## Pairing with a router (9Router-style panel)

Create a custom node and mirror this shape — the executor reads the upstream
URL from the connection's `providerSpecificData`, so it must mirror the node:

- Node: `prefix = inf`, `apiType = chat`, `baseUrl = http://127.0.0.1:18612/v1`
- Connection: `authType = apikey`, `apiKey = <bridge_key>`,
  `providerSpecificData = {baseUrl, apiType, prefix, nodeName, …}` mirrored
  from the node
- Register each model id above as a custom model under the node

## Economics & limits (2026-11-29)

- Black Friday promo until **2026-11-30**: all models unlimited at 0 credits
  (verified live). After that, the Free plan carries **1,000 credits/month**
  per account; per-chat prices only become visible once the promo ends.
- One bridge instance = one Infinall account. Scale by running more accounts,
  not by tuning this service.
- Upstream quirks: unknown model ids silently degrade to Opus instead of
  erroring; per-model 503 windows happen (minutes, self-healing); access
  tokens live ~15 minutes and are refreshed automatically.

## Security

- **No credentials live in this repo.** `config.json`, `credential.json`,
  `account.json` and `*.env` are gitignored; only `*.example.json` shapes are
  committed. If you ever see a real token in a diff, stop and rotate the
  account session.
- On the host, keep `config.json` and `credential.json` at mode `600`.
- The bridge key only guards localhost callers; the real secret is the
  refresh-token cookie. Treat it like a password.

## Layout

```
app.py                     the whole bridge (FastAPI, ~13 KB)
config.example.json        bridge config template
credential.example.json    account credential template
infinall-bridge.service    production systemd unit
docs/REVERSE-ENGINEERING.md  upstream mechanics, auth flow, masking audit
```

## Status

Production since 2026-11-29, serving a router catalog behind a combo layer.
Image/video/audio surfaces were catalogued during the RE but are **not**
bridged — chat only.

*This project was made using [REA Bridge](https://github.com/keicodex/rea-bridge).*
