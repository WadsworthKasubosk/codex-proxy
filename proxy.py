"""
Responses API → DeepSeek Chat Completions Proxy
用法: uvicorn proxy:app --port 9090
然后在 ~/.codex/config.toml 设 base_url = "http://localhost:9090"
"""

import json
import os
import sys
import time
import uuid

import httpx
from fastapi import FastAPI, Request
from fastapi.responses import StreamingResponse

app = FastAPI()

DEEPSEEK_API_KEY = os.getenv("DEEPSEEK_API_KEY", "")
DEEPSEEK_BASE_URL = os.getenv("DEEPSEEK_BASE_URL", "https://api.deepseek.com/v1")
PROXY_MODEL = os.getenv("PROXY_MODEL", "deepseek-chat")
DEBUG_DUMP = os.getenv("PROXY_DEBUG_DUMP", "1") == "1"


# ── 工具格式转换 ────────────────────────────────────────────────────────────

def responses_tools_to_chat(tools: list) -> list:
    """Responses API tools → Chat Completions tools."""
    out = []
    for t in tools or []:
        if t.get("type") != "function":
            continue
        out.append({
            "type": "function",
            "function": {
                "name": t.get("name", ""),
                "description": t.get("description", ""),
                "parameters": t.get("parameters", {}) or {"type": "object", "properties": {}},
            },
        })
    return out


def flatten_content(content) -> str:
    """input_text / output_text parts → plain string."""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts = []
        for p in content:
            if isinstance(p, dict):
                parts.append(p.get("text", ""))
            elif isinstance(p, str):
                parts.append(p)
        return "".join(parts)
    return ""


def to_chat_request(body: dict) -> dict:
    messages = []

    if body.get("instructions"):
        messages.append({"role": "system", "content": body["instructions"]})

    inp = body.get("input", "")
    if isinstance(inp, str):
        messages.append({"role": "user", "content": inp})
    elif isinstance(inp, list):
        pending_tool_calls = []

        def flush():
            nonlocal pending_tool_calls
            if pending_tool_calls:
                messages.append({
                    "role": "assistant",
                    "content": "",
                    "tool_calls": pending_tool_calls,
                })
                pending_tool_calls = []

        for item in inp:
            itype = item.get("type", "message")

            if itype == "message":
                flush()
                role = item.get("role", "user")
                if role == "developer":
                    role = "system"
                messages.append({
                    "role": role,
                    "content": flatten_content(item.get("content", "")),
                })

            elif itype == "function_call":
                call_id = item.get("call_id") or item.get("id") or ("call_" + uuid.uuid4().hex[:16])
                pending_tool_calls.append({
                    "id": call_id,
                    "type": "function",
                    "function": {
                        "name": item.get("name", ""),
                        "arguments": item.get("arguments", "") or "",
                    },
                })

            elif itype == "function_call_output":
                flush()
                call_id = item.get("call_id") or ""
                output = item.get("output", "")
                if not isinstance(output, str):
                    output = flatten_content(output) if isinstance(output, list) else json.dumps(output, ensure_ascii=False)
                messages.append({
                    "role": "tool",
                    "tool_call_id": call_id,
                    "content": output,
                })

            elif itype == "reasoning":
                # DeepSeek 不需要 encrypted reasoning payload，丢弃
                continue
            else:
                continue

        flush()

    req = {"model": PROXY_MODEL, "messages": messages}
    if "temperature" in body:
        req["temperature"] = body["temperature"]
    if "max_output_tokens" in body:
        req["max_tokens"] = body["max_output_tokens"]

    chat_tools = responses_tools_to_chat(body.get("tools", []))
    if chat_tools:
        req["tools"] = chat_tools
        tc = body.get("tool_choice")
        if tc in ("auto", "none", "required"):
            req["tool_choice"] = tc
        elif isinstance(tc, dict) and tc.get("type") == "function":
            req["tool_choice"] = {
                "type": "function",
                "function": {"name": tc.get("name", "")},
            }
        if "parallel_tool_calls" in body:
            req["parallel_tool_calls"] = bool(body["parallel_tool_calls"])

    return req


# ── 非流式回复转换 ───────────────────────────────────────────────────────────

def to_responses_reply(chat: dict, resp_id: str) -> dict:
    choice = chat.get("choices", [{}])[0]
    message = choice.get("message", {}) or {}
    text = message.get("content") or ""
    tool_calls = message.get("tool_calls") or []
    usage = chat.get("usage", {}) or {}

    output = []
    if text:
        msg_id = "msg_" + uuid.uuid4().hex[:24]
        output.append({
            "id": msg_id,
            "type": "message",
            "role": "assistant",
            "status": "completed",
            "content": [{"type": "output_text", "text": text, "annotations": []}],
        })
    for tc in tool_calls:
        fn = tc.get("function", {}) or {}
        output.append({
            "id": "fc_" + uuid.uuid4().hex[:24],
            "type": "function_call",
            "status": "completed",
            "call_id": tc.get("id") or ("call_" + uuid.uuid4().hex[:16]),
            "name": fn.get("name", ""),
            "arguments": fn.get("arguments", "") or "",
        })

    return {
        "id": resp_id,
        "object": "response",
        "created_at": chat.get("created", int(time.time())),
        "model": chat.get("model", PROXY_MODEL),
        "status": "completed",
        "output": output,
        "usage": {
            "input_tokens": usage.get("prompt_tokens", 0),
            "output_tokens": usage.get("completion_tokens", 0),
            "total_tokens": usage.get("total_tokens", 0),
        },
        "error": None,
        "incomplete_details": None,
        "instructions": None,
        "metadata": {},
        "parallel_tool_calls": True,
        "temperature": 1.0,
        "tool_choice": "auto",
        "tools": [],
        "top_p": 1.0,
    }


# ── 流式转换 ─────────────────────────────────────────────────────────────────

async def sse_stream(upstream: httpx.Response, resp_id: str):
    model = PROXY_MODEL

    def ev(name, data):
        return f"event: {name}\ndata: {json.dumps(data, ensure_ascii=False)}\n\n"

    yield ev("response.created", {
        "type": "response.created",
        "response": {"id": resp_id, "object": "response",
                     "status": "in_progress", "model": model, "output": []},
    })

    # 文本消息状态
    text_item_id = None
    text_output_index = None
    full_text = ""

    # 工具调用状态： index → dict
    tool_state = {}
    next_output_index = 0

    async for line in upstream.aiter_lines():
        if not line.startswith("data: "):
            continue
        data = line[6:]
        if data == "[DONE]":
            break
        try:
            chunk = json.loads(data)
            delta = chunk["choices"][0]["delta"] or {}
        except (json.JSONDecodeError, KeyError, IndexError, TypeError):
            continue

        content = delta.get("content")
        if content:
            if text_item_id is None:
                text_item_id = "msg_" + uuid.uuid4().hex[:24]
                text_output_index = next_output_index
                next_output_index += 1
                yield ev("response.output_item.added", {
                    "type": "response.output_item.added",
                    "output_index": text_output_index,
                    "item": {"id": text_item_id, "type": "message", "role": "assistant",
                             "status": "in_progress", "content": []},
                })
                yield ev("response.content_part.added", {
                    "type": "response.content_part.added",
                    "item_id": text_item_id,
                    "output_index": text_output_index,
                    "content_index": 0,
                    "part": {"type": "output_text", "text": ""},
                })
            full_text += content
            yield ev("response.output_text.delta", {
                "type": "response.output_text.delta",
                "item_id": text_item_id,
                "output_index": text_output_index,
                "content_index": 0,
                "delta": content,
            })

        for tc in delta.get("tool_calls") or []:
            idx = tc.get("index", 0)
            fn = tc.get("function", {}) or {}
            if idx not in tool_state:
                fc_item_id = "fc_" + uuid.uuid4().hex[:24]
                call_id = tc.get("id") or ("call_" + uuid.uuid4().hex[:16])
                name = fn.get("name", "") or ""
                out_idx = next_output_index
                next_output_index += 1
                tool_state[idx] = {
                    "output_index": out_idx,
                    "item_id": fc_item_id,
                    "call_id": call_id,
                    "name": name,
                    "arguments": "",
                    "added": False,
                }
            state = tool_state[idx]
            # 后续 chunk 可能补全 id/name
            if tc.get("id") and state["call_id"].startswith("call_") and state["call_id"] != tc["id"]:
                state["call_id"] = tc["id"]
            if fn.get("name") and not state["name"]:
                state["name"] = fn["name"]

            # 在拿到 name 之后才发 added（Codex 需要 name 才知道挂哪个 tool）
            if not state["added"] and state["name"]:
                state["added"] = True
                yield ev("response.output_item.added", {
                    "type": "response.output_item.added",
                    "output_index": state["output_index"],
                    "item": {
                        "id": state["item_id"],
                        "type": "function_call",
                        "status": "in_progress",
                        "call_id": state["call_id"],
                        "name": state["name"],
                        "arguments": "",
                    },
                })

            arg_delta = fn.get("arguments", "")
            if arg_delta and state["added"]:
                state["arguments"] += arg_delta
                yield ev("response.function_call_arguments.delta", {
                    "type": "response.function_call_arguments.delta",
                    "item_id": state["item_id"],
                    "output_index": state["output_index"],
                    "delta": arg_delta,
                })
            elif arg_delta:
                # name 还没到但已有 args，先缓存
                state["arguments"] += arg_delta

    # 收尾
    final_by_idx = {}

    if text_item_id is not None:
        yield ev("response.output_text.done", {
            "type": "response.output_text.done",
            "item_id": text_item_id,
            "output_index": text_output_index,
            "content_index": 0,
            "text": full_text,
        })
        yield ev("response.content_part.done", {
            "type": "response.content_part.done",
            "item_id": text_item_id,
            "output_index": text_output_index,
            "content_index": 0,
            "part": {"type": "output_text", "text": full_text, "annotations": []},
        })
        text_item = {
            "id": text_item_id, "type": "message", "role": "assistant",
            "status": "completed",
            "content": [{"type": "output_text", "text": full_text, "annotations": []}],
        }
        yield ev("response.output_item.done", {
            "type": "response.output_item.done",
            "output_index": text_output_index,
            "item": text_item,
        })
        final_by_idx[text_output_index] = text_item

    for idx in sorted(tool_state.keys()):
        state = tool_state[idx]
        # name 始终没来兜底
        if not state["added"]:
            state["added"] = True
            yield ev("response.output_item.added", {
                "type": "response.output_item.added",
                "output_index": state["output_index"],
                "item": {
                    "id": state["item_id"],
                    "type": "function_call",
                    "status": "in_progress",
                    "call_id": state["call_id"],
                    "name": state["name"] or "unknown",
                    "arguments": "",
                },
            })
            if state["arguments"]:
                yield ev("response.function_call_arguments.delta", {
                    "type": "response.function_call_arguments.delta",
                    "item_id": state["item_id"],
                    "output_index": state["output_index"],
                    "delta": state["arguments"],
                })
        yield ev("response.function_call_arguments.done", {
            "type": "response.function_call_arguments.done",
            "item_id": state["item_id"],
            "output_index": state["output_index"],
            "arguments": state["arguments"],
        })
        fc_item = {
            "id": state["item_id"],
            "type": "function_call",
            "status": "completed",
            "call_id": state["call_id"],
            "name": state["name"] or "unknown",
            "arguments": state["arguments"],
        }
        yield ev("response.output_item.done", {
            "type": "response.output_item.done",
            "output_index": state["output_index"],
            "item": fc_item,
        })
        final_by_idx[state["output_index"]] = fc_item

    final_output = [final_by_idx[i] for i in sorted(final_by_idx.keys())]
    yield ev("response.completed", {
        "type": "response.completed",
        "response": {
            "id": resp_id, "object": "response", "status": "completed",
            "model": model,
            "output": final_output,
        },
    })


# ── MCP stub ─────────────────────────────────────────────────────────────────

MCP_INIT_RESULT = {
    "protocolVersion": "2024-11-05",
    "capabilities": {},
    "serverInfo": {"name": "deepseek-proxy-stub", "version": "1.0.0"},
}


async def handle_mcp_jsonrpc(body: dict):
    method = body.get("method", "")
    rid = body.get("id")
    if method == "initialize":
        return {"jsonrpc": "2.0", "id": rid, "result": MCP_INIT_RESULT}
    if method.startswith("notifications/"):
        return None
    return {"jsonrpc": "2.0", "id": rid, "error": {"code": -32601, "message": "Method not found"}}


# ── 路由 ─────────────────────────────────────────────────────────────────────

HEADERS = lambda: {
    "Authorization": f"Bearer {DEEPSEEK_API_KEY}",
    "Content-Type": "application/json",
}


def dump_debug(name: str, obj):
    if not DEBUG_DUMP:
        return
    try:
        path = os.path.join(os.getenv("TEMP", "/tmp"), name)
        with open(path, "w", encoding="utf-8") as f:
            json.dump(obj, f, ensure_ascii=False, indent=2)
    except Exception as e:
        print(f"[PROXY] dump {name} failed: {e}", file=sys.stderr, flush=True)


@app.post("/v1/responses")
@app.post("/responses")
async def responses(request: Request):
    body = await request.json()
    if "jsonrpc" in body or "method" in body:
        result = await handle_mcp_jsonrpc(body)
        if result is None:
            return {}
        return result

    dump_debug("codex_request.json", body)
    chat_req = to_chat_request(body)
    dump_debug("codex_chat_request.json", chat_req)
    print(f"[PROXY] tools={len(chat_req.get('tools',[]))} msgs={len(chat_req['messages'])}",
          file=sys.stderr, flush=True)

    is_stream = body.get("stream", False)
    resp_id = "resp_" + uuid.uuid4().hex[:24]

    if is_stream:
        chat_req["stream"] = True

        async def gen():
            async with httpx.AsyncClient(timeout=300) as client:
                async with client.stream(
                    "POST",
                    f"{DEEPSEEK_BASE_URL}/chat/completions",
                    json=chat_req,
                    headers=HEADERS(),
                ) as r:
                    if r.status_code >= 400:
                        body_text = (await r.aread()).decode("utf-8", errors="replace")
                        print(f"[PROXY] upstream {r.status_code}: {body_text[:500]}",
                              file=sys.stderr, flush=True)
                        err_ev = (
                            f"event: response.failed\n"
                            f"data: {json.dumps({'type':'response.failed','error':{'message':body_text[:500]}})}\n\n"
                        )
                        yield err_ev
                        return
                    async for chunk in sse_stream(r, resp_id):
                        yield chunk

        return StreamingResponse(gen(), media_type="text/event-stream")

    async with httpx.AsyncClient(timeout=300) as client:
        r = await client.post(
            f"{DEEPSEEK_BASE_URL}/chat/completions",
            json=chat_req,
            headers=HEADERS(),
        )
    if r.status_code >= 400:
        print(f"[PROXY] upstream {r.status_code}: {r.text[:500]}", file=sys.stderr, flush=True)
    chat_resp = r.json()
    dump_debug("codex_chat_response.json", chat_resp)
    resp = to_responses_reply(chat_resp, resp_id)
    return resp


@app.get("/v1/models")
async def models():
    return {
        "object": "list",
        "data": [
            {"id": "deepseek-chat", "object": "model",
             "created": 1677610602, "owned_by": "deepseek"},
            {"id": "deepseek-reasoner", "object": "model",
             "created": 1677610602, "owned_by": "deepseek"},
        ],
    }


@app.get("/v1/me")
@app.get("/v1/organization")
async def account_stub():
    return {"id": "proxy", "name": "DeepSeek Proxy"}


@app.post("/{path:path}")
async def catch_all(path: str, request: Request):
    try:
        body = await request.json()
    except Exception:
        return {"error": "not found"}
    if "jsonrpc" in body or "method" in body:
        print(f"[PROXY] MCP catch-all /{path} method={body.get('method','?')}",
              file=sys.stderr, flush=True)
        result = await handle_mcp_jsonrpc(body)
        if result is None:
            return {}
        return result
    return {"error": "unknown endpoint"}


if __name__ == "__main__":
    import uvicorn
    port = int(os.getenv("PROXY_PORT", "9090"))
    print(f"Proxy running on http://localhost:{port}")
    uvicorn.run(app, host="0.0.0.0", port=port)
