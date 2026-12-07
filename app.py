#!/usr/bin/env python3
"""infinall-bridge: OpenAI-compatible bridge to Infinall Chat (app.infinall.ai).

Auth: holds the account refresh_token cookie (credential.json, mode 600),
exchanges it for 15-min access tokens via POST /api/v1/auth/refresh,
persists rotated refresh tokens. Chat: POST /api/v1/chat/api/chat
(multipart) -> run_id, then SSE GET /api/v1/chat/api/runs/<id>/events.
"""
import base64, json, os, threading, time, urllib.request, urllib.error, uuid

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, StreamingResponse

HERE = os.path.dirname(os.path.abspath(__file__))
CFG = json.load(open(os.path.join(HERE, "config.json")))
BRIDGE_KEY = CFG.get("bridge_key", "")
CRED_PATH = CFG.get("credential_path", os.path.expanduser("~/dahl/infinall/credential.json"))
APP_API = "https://app.infinall.ai/api/v1"
UA = "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/140.0.0.0 Safari/537.36"

MODELS = [
    ("claude-opus-5-5", "Claude Opus 5.5"),
    ("claude-sonnet-5-5", "Claude Sonnet 5.5"),
    ("claude-fable-5-2", "Claude Fable 5.2"),
    ("gpt-6.2-astra", "GPT-6.2 Astra"),
    ("gpt-6.2-sol", "GPT-6.2 Sol"),
    ("FW-GLM-5.3", "GLM 5.3"),
    ("Kimi-K3.1-Pro", "Kimi K3.1 Pro"),
]
MODEL_IDS = {m for m, _ in MODELS}

# ---------------- token manager ----------------
_tok_lock = threading.Lock()
_tok = {"access": None, "exp": 0}

def _load_refresh():
    cred = json.load(open(CRED_PATH))
    for c in cred.get("cookies", []):
        if c.get("name") == "refresh_token":
            return c["value"]
    raise RuntimeError("no refresh_token in credential file")

def _save_refresh(value):
    cred = json.load(open(CRED_PATH))
    cred["cookies"] = [{"name": "refresh_token", "value": value,
                        "domain": "app.infinall.ai", "path": "/", "expires": None}]
    tmp = CRED_PATH + ".tmp"
    with open(tmp, "w") as f:
        json.dump(cred, f, indent=1)
    os.chmod(tmp, 0o600)
    os.replace(tmp, CRED_PATH)

def _jwt_exp(tok):
    try:
        payload = tok.split(".")[1]
        payload += "=" * (-len(payload) % 4)
        return json.loads(base64.urlsafe_b64decode(payload)).get("exp", 0)
    except Exception:
        return 0

def get_token(force=False):
    with _tok_lock:
        now = time.time()
        if not force and _tok["access"] and _tok["exp"] - now > 120:
            return _tok["access"]
        rt = _load_refresh()
        req = urllib.request.Request(APP_API + "/auth/refresh", data=b"", method="POST",
                                     headers={"User-Agent": UA, "Cookie": f"refresh_token={rt}"})
        with urllib.request.urlopen(req, timeout=30) as r:
            body = json.loads(r.read().decode())
            setc = r.headers.get_all("Set-Cookie") or []
        access = body["data"]["accessToken"]
        for c in setc:
            if c.startswith("refresh_token="):
                new_rt = c.split(";")[0].split("=", 1)[1]
                if new_rt and new_rt != rt:
                    _save_refresh(new_rt)
        _tok["access"] = access
        _tok["exp"] = _jwt_exp(access)
        return access

# ---------------- upstream chat ----------------
class UpstreamError(Exception):
    def __init__(self, status, body):
        super().__init__(f"upstream {status}")
        self.status = status
        self.body = body

def _multipart(fields):
    boundary = "----infbridge" + uuid.uuid4().hex[:12]
    parts = []
    for k, v in fields.items():
        parts.append(f"--{boundary}\r\nContent-Disposition: form-data; name=\"{k}\"\r\n\r\n{v}\r\n")
    body = ("".join(parts) + f"--{boundary}--\r\n").encode()
    return body, f"multipart/form-data; boundary={boundary}"

def run_chat(model, message, history, user_seq, title, token):
    fields = {
        "message": message,
        "conversation_id": "conversation-" + str(uuid.uuid4()),
        "model": model,
        "history": json.dumps(history),
        "doc_ids": "[]",
        "user_seq": str(user_seq),
        "brand_id": "",
        "web_search": "false",
        "title": title,
        "time_zone": "Asia/Jakarta",
    }
    body, ctype = _multipart(fields)
    req = urllib.request.Request(APP_API + "/chat/api/chat", data=body, method="POST",
                                 headers={"User-Agent": UA, "Authorization": "Bearer " + token,
                                          "Content-Type": ctype})
    try:
        with urllib.request.urlopen(req, timeout=90) as r:
            resp = json.loads(r.read().decode())
    except urllib.error.HTTPError as e:
        raise UpstreamError(e.code, e.read().decode("utf-8", "replace")[:800])
    run_id = resp.get("run_id")
    if not run_id:
        raise UpstreamError(502, f"no run_id in response: {str(resp)[:300]}")
    ev_req = urllib.request.Request(APP_API + f"/chat/api/runs/{run_id}/events?after=0",
                                    headers={"User-Agent": UA, "Authorization": "Bearer " + token})
    try:
        resp_ev = urllib.request.urlopen(ev_req, timeout=900)
    except urllib.error.HTTPError as e:
        raise UpstreamError(e.code, e.read().decode("utf-8", "replace")[:800])
    return resp_ev

def parse_events(resp_ev):
    """Yield (kind, value): ('text', str) ('model', id) ('context', dict) ('end', status) ('error', dict)"""
    buf = ""
    while True:
        chunk = resp_ev.read(4096)
        if not chunk:
            break
        buf += chunk.decode("utf-8", "replace")
        while "\n" in buf:
            line, buf = buf.split("\n", 1)
            line = line.strip()
            if not line.startswith("data:"):
                continue
            payload = line[5:].strip()
            if payload == "[DONE]":
                return
            try:
                obj = json.loads(payload)
            except Exception:
                continue
            if isinstance(obj, str):
                yield ("text", obj)
            elif isinstance(obj, dict):
                t = obj.get("type")
                if t == "model":
                    yield ("model", obj.get("model"))
                elif t == "context":
                    yield ("context", obj)
                elif t == "run_end":
                    yield ("end", obj.get("status"))
                elif t == "error":
                    yield ("error", obj)
                # other event types (thinking/tool/etc.) are ignored for chat text

def do_chat(model, message, history, user_seq, title):
    """Returns generator of events with one auth retry."""
    token = get_token()
    try:
        ev = run_chat(model, message, history, user_seq, title, token)
    except UpstreamError as e:
        if e.status == 401:
            token = get_token(force=True)
            ev = run_chat(model, message, history, user_seq, title, token)
        else:
            raise
    return parse_events(ev)

# ---------------- tool calls (prompt-level shim) ----------------
# The upstream chat API has NO native client-tool channel: a `tools` field in
# the multipart body is silently ignored (probed 2026-12-01 — the model answered
# from memory and said it had no tool). Tool calling is therefore implemented
# at the bridge: definitions are described as a client-side "action planner"
# (the model picks the action, the client executes it) appended to the current
# user turn. The model emits fenced ```action blocks, and the bridge
# translates them into OpenAI `tool_calls` (and renders tool results back into
# the history on the next request).
#
# Wording matters here: framings that ask the model to "use a tool" make it
# answer "that tool is not available in this environment" and refuse, because
# the upstream system prompt asserts no tools. The planner framing plus a
# concrete example makes it comply (~100% in live probes vs ~50% before).
# Do not reintroduce tool-availability/policy framing.
TOOL_BLOCK = "```action"
TOOL_TAGS = ("```action", "```tool_call")

def find_block_marker(text, start=0):
    """Return (index, tag) of the earliest action/tool_call fence, or (-1, None)."""
    best, best_tag = -1, None
    for tag in TOOL_TAGS:
        j = text.find(tag, start)
        if j >= 0 and (best < 0 or j < best):
            best, best_tag = j, tag
    return best, best_tag

def _example_args(params):
    props = (params or {}).get("properties") or {}
    required = set((params or {}).get("required") or [])
    out = {}
    for key, spec in props.items():
        if required and key not in required:
            continue
        t = (spec or {}).get("type")
        out[key] = {"string": "", "number": 0, "integer": 0, "boolean": False,
                    "array": [], "object": {}}.get(t, None)
    return out

def build_tool_preamble(tools, tool_choice):
    lines = [
        "## Action planner",
        "",
        "The client that sent this request can perform the actions below. You are the planner: choose the action(s) and the client executes them. You never need to own, host, or run them yourself.",
        "",
        "Actions:",
    ]
    first_name, first_args = None, {}
    for t in tools or []:
        fn = (t or {}).get("function") or {}
        name = fn.get("name")
        if not name:
            continue
        lines.append(f"- {name}: {fn.get('description', '')}".rstrip())
        params = fn.get("parameters")
        if params:
            lines.append("  Input schema (JSON): " + json.dumps(params))
        if first_name is None:
            first_name, first_args = name, _example_args(params)
    example_name = first_name or "<action name>"
    lines += [
        "",
        "Reply with ONLY fenced blocks in this exact format (one block per action, nothing else in the reply):",
        "",
        TOOL_BLOCK,
        json.dumps({"name": example_name, "arguments": first_args}),
        "```",
        "",
        "The client runs every action you emit and returns the results to you. Do not discuss tools or capabilities in the reply; just emit the action.",
        "If the request needs one of these actions, emit it instead of answering yourself. If no action is needed, answer normally in plain text.",
    ]
    if tool_choice == "required":
        lines.append("You MUST emit at least one action in your next reply.")
    elif isinstance(tool_choice, dict):
        fname = ((tool_choice.get("function") or {}).get("name")
                 or tool_choice.get("name"))
        if fname:
            lines.append(f"You MUST emit an action for {fname} in your next reply.")
    return "\n".join(lines)

def _extract_call(obj, tool_names):
    """Normalize one {name/action, arguments} dict into a call, or None."""
    if not isinstance(obj, dict):
        return None
    name = obj.get("name") or obj.get("action") or obj.get("tool")
    if name not in tool_names:
        return None
    args = obj.get("arguments", obj.get("parameters", {}))
    if isinstance(args, str):
        try: args = json.loads(args)
        except Exception: args = {}
    return {"name": name, "arguments": args if isinstance(args, dict) else {}}

def parse_tool_calls(text, tool_names):
    """Extract ```action / ```tool_call blocks -> (clean_text, [{name, arguments}])."""
    calls, out, i = [], [], 0
    while True:
        j, tag = find_block_marker(text, i)
        if j < 0:
            out.append(text[i:])
            break
        k = text.find("```", j + len(tag))
        if k < 0:
            out.append(text[i:])
            break
        out.append(text[i:j])
        raw = text[j + len(tag):k].strip()
        try:
            obj = json.loads(raw)
            items = obj if isinstance(obj, list) else [obj]
            for it in items:
                call = _extract_call(it, tool_names)
                if call:
                    calls.append(call)
        except Exception:
            out.append(text[j:k + 3])  # not valid JSON: keep as plain text
        i = k + 3
    clean = "".join(out).strip()
    if not calls and clean.startswith("{"):
        # Fallback: the whole reply is one bare JSON call object.
        try:
            obj = json.loads(clean)
            call = _extract_call(obj, tool_names)
            if call:
                calls.append(call)
                clean = ""
        except Exception:
            pass
    return clean, calls

def openai_tool_calls(calls):
    return [{"id": "call_" + uuid.uuid4().hex[:24], "type": "function",
             "function": {"name": c["name"], "arguments": json.dumps(c["arguments"])}}
            for c in calls]

# ---------------- message shaping ----------------
def flatten(content):
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        out = []
        for p in content:
            if isinstance(p, dict) and p.get("type") in ("text", "input_text"):
                out.append(p.get("text", ""))
            elif isinstance(p, str):
                out.append(p)
        return "\n".join(out)
    return str(content or "")

def split_messages(messages, tool_preamble=""):
    system_parts, convo = [], []
    id_to_name = {}
    for m in messages:
        role = m.get("role")
        text = flatten(m.get("content"))
        if role in ("system", "developer"):
            if text.strip():
                system_parts.append(text)
        elif role == "assistant":
            for tc in m.get("tool_calls") or []:
                fn = (tc or {}).get("function") or {}
                if tc.get("id") and fn.get("name"):
                    id_to_name[tc["id"]] = fn["name"]
                if fn.get("name"):
                    text += (("\n" if text else "")
                             + f"[Tool call: {fn['name']} with arguments {fn.get('arguments', '{}')}]")
            convo.append({"role": role, "content": text})
        elif role in ("tool", "function"):
            name = m.get("name") or id_to_name.get(m.get("tool_call_id", ""), "tool")
            label = "Tool result" if role == "tool" else "Function result"
            convo.append({"role": "user",
                          "content": f"[{label} from {name}]: {text}"})
        elif role == "user":
            convo.append({"role": role, "content": text})
    last_user = -1
    for i, m in enumerate(convo):
        if m["role"] == "user":
            last_user = i
    if last_user < 0:
        return None, None, None
    message = convo[last_user]["content"]
    history = convo[:last_user] + convo[last_user + 1:]
    if system_parts:
        preamble = "\n\n".join(system_parts)
        # Infinall ignores system entries in history; fold into first user turn.
        folded = False
        for m in history:
            if m["role"] == "user":
                m["content"] = preamble + "\n\n" + m["content"]
                folded = True
                break
        if not folded:
            message = preamble + "\n\n" + message
    if tool_preamble:
        # Most recent instruction wins: put the tool protocol after the user turn.
        message = message + "\n\n" + tool_preamble
    user_seq = sum(1 for m in history if m["role"] == "user")
    title_src = next((m["content"] for m in convo if m["role"] == "user"), message)
    return message, history, (user_seq, title_src[:60])

# ---------------- app ----------------
app = FastAPI(title="infinall-bridge")

def check_key(req: Request):
    if BRIDGE_KEY:
        auth = req.headers.get("authorization", "")
        if auth != "Bearer " + BRIDGE_KEY:
            return JSONResponse({"error": {"message": "invalid bridge key", "type": "auth_error"}}, status_code=401)
    return None

@app.get("/healthz")
def healthz():
    return {"status": "ok"}

@app.get("/readyz")
def readyz():
    try:
        get_token()
        return {"status": "ready"}
    except Exception as e:
        return JSONResponse({"status": "not_ready", "error": str(e)[:120]}, status_code=503)

@app.get("/v1/models")
def models(req: Request):
    bad = check_key(req)
    if bad: return bad
    return {"object": "list", "data": [{"id": m, "object": "model", "created": 0, "owned_by": "infinall"} for m, _ in MODELS]}

@app.get("/v1/models/{model_id}")
def model_detail(model_id: str, req: Request):
    bad = check_key(req)
    if bad: return bad
    if model_id not in MODEL_IDS:
        return JSONResponse({"error": {"message": f"unknown model: {model_id}", "type": "invalid_request_error"}}, status_code=404)
    return {"id": model_id, "object": "model", "created": 0, "owned_by": "infinall"}

@app.post("/v1/chat/completions")
def chat_completions(payload: dict, req: Request):
    bad = check_key(req)
    if bad: return bad
    body = payload
    model = body.get("model", "")
    if model not in MODEL_IDS:
        return JSONResponse({"error": {"message": f"unknown model: {model}", "type": "invalid_request_error"}}, status_code=400)
    tools = body.get("tools") or []
    if not tools and body.get("functions"):
        # Legacy 2023-era function calling: accept it so older clients work.
        tools = [{"type": "function", "function": f} for f in body["functions"] if isinstance(f, dict)]
    tool_choice = body.get("tool_choice", body.get("function_call", "auto"))
    tool_names = {((t or {}).get("function") or {}).get("name") for t in tools}
    tool_names.discard(None)
    tools_active = bool(tool_names) and tool_choice != "none"
    tool_preamble = build_tool_preamble(tools, tool_choice) if tools_active else ""
    message, history, meta = split_messages(body.get("messages") or [], tool_preamble)
    if message is None:
        return JSONResponse({"error": {"message": "no user message", "type": "invalid_request_error"}}, status_code=400)
    user_seq, title = meta
    stream = bool(body.get("stream"))
    cid = "chatcmpl-" + uuid.uuid4().hex[:24]
    created = int(time.time())
    t0 = time.time()

    if stream:
        def gen():
            routed, err = model, None
            buf, in_block, n_calls = "", False, 0
            block_tag = TOOL_BLOCK
            max_hold = max(len(t) for t in TOOL_TAGS) - 1
            ctx_used, out_chars = 0, 0
            include_usage = bool((body.get("stream_options") or {}).get("include_usage"))

            def content_chunk(text):
                nonlocal out_chars
                out_chars += len(text)
                return f"data: {json.dumps({'id': cid, 'object': 'chat.completion.chunk', 'created': created, 'model': routed, 'choices': [{'index': 0, 'delta': {'content': text}, 'finish_reason': None}]})}\n\n"

            def tool_chunk(idx, tc):
                nonlocal out_chars
                out_chars += len(tc["function"]["name"]) + len(tc["function"]["arguments"])
                delta = {"tool_calls": [{"index": idx, "id": tc["id"], "type": "function",
                                         "function": tc["function"]}]}
                return f"data: {json.dumps({'id': cid, 'object': 'chat.completion.chunk', 'created': created, 'model': routed, 'choices': [{'index': 0, 'delta': delta, 'finish_reason': None}]})}\n\n"

            # OpenAI streams open with an assistant-role delta; some SDKs rely on it.
            yield f"data: {json.dumps({'id': cid, 'object': 'chat.completion.chunk', 'created': created, 'model': routed, 'choices': [{'index': 0, 'delta': {'role': 'assistant', 'content': ''}, 'finish_reason': None}]})}\n\n"

            try:
                for kind, val in do_chat(model, message, history, user_seq, title):
                    if kind == "model" and val:
                        routed = val
                    elif kind == "text":
                        if not tools_active:
                            yield content_chunk(val)
                            continue
                        buf += val
                        # Drain buf: emit plain text, translate tool blocks.
                        while True:
                            if not in_block:
                                j, tag = find_block_marker(buf)
                                if j < 0:
                                    hold = max_hold
                                    if len(buf) > hold:
                                        yield content_chunk(buf[:-hold])
                                        buf = buf[-hold:]
                                    break
                                if j > 0:
                                    yield content_chunk(buf[:j])
                                buf = buf[j:]
                                block_tag = tag
                                in_block = True
                            else:
                                k = buf.find("```", len(block_tag))
                                if k < 0:
                                    break
                                block, buf = buf[:k + 3], buf[k + 3:]
                                _, calls = parse_tool_calls(block, tool_names)
                                if calls:
                                    for tc in openai_tool_calls(calls):
                                        yield tool_chunk(n_calls, tc)
                                        n_calls += 1
                                else:
                                    yield content_chunk(block)
                                in_block = False
                    elif kind == "context" and isinstance(val, dict):
                        ctx_used = val.get("used") or 0
                    elif kind == "error":
                        err = val
                        break
            except Exception as e:
                err = {"message": str(e)[:300]}
            if err:
                yield f"data: {json.dumps({'error': {'message': str(err)[:300], 'type': 'upstream_error'}})}\n\n"
            else:
                if tools_active and buf.strip():
                    yield content_chunk(buf)
                finish = "tool_calls" if n_calls else "stop"
                chunk = {"id": cid, "object": "chat.completion.chunk", "created": created,
                         "model": routed, "choices": [{"index": 0, "delta": {}, "finish_reason": finish}]}
                yield f"data: {json.dumps(chunk)}\n\n"
                if include_usage:
                    completion = max(1, out_chars // 4)
                    usage = {"prompt_tokens": ctx_used, "completion_tokens": completion,
                             "total_tokens": ctx_used + completion}
                    yield f"data: {json.dumps({'id': cid, 'object': 'chat.completion.chunk', 'created': created, 'model': routed, 'choices': [], 'usage': usage})}\n\n"
            yield "data: [DONE]\n\n"
            print(f"[inf] stream {model} routed={routed} {round(time.time()-t0,1)}s tool_calls={n_calls}", flush=True)
        return StreamingResponse(gen(), media_type="text/event-stream")

    routed, texts, ctx_used, err = model, [], 0, None
    try:
        for kind, val in do_chat(model, message, history, user_seq, title):
            if kind == "model" and val:
                routed = val
            elif kind == "text":
                texts.append(val)
            elif kind == "context" and isinstance(val, dict):
                ctx_used = val.get("used") or 0
            elif kind == "error":
                err = val
                break
    except UpstreamError as e:
        return JSONResponse({"error": {"message": f"infinall upstream {e.status}: {e.body[:300]}", "type": "upstream_error"}}, status_code=502)
    except Exception as e:
        return JSONResponse({"error": {"message": f"bridge error: {str(e)[:300]}", "type": "upstream_error"}}, status_code=502)
    if err:
        return JSONResponse({"error": {"message": f"infinall run error: {str(err)[:300]}", "type": "upstream_error"}}, status_code=502)
    content = "".join(texts)
    finish, msg = "stop", {"role": "assistant", "content": content}
    if tools_active:
        clean, calls = parse_tool_calls(content, tool_names)
        if calls:
            finish = "tool_calls"
            msg = {"role": "assistant", "content": clean,
                   "tool_calls": openai_tool_calls(calls)}
    print(f"[inf] {model} routed={routed} {round(time.time()-t0,1)}s chars={len(content)} finish={finish}", flush=True)
    return {"id": cid, "object": "chat.completion", "created": created, "model": routed,
            "choices": [{"index": 0, "message": msg, "finish_reason": finish}],
            "usage": {"prompt_tokens": ctx_used, "completion_tokens": max(1, len(content) // 4),
                      "total_tokens": ctx_used + max(1, len(content) // 4)}}
