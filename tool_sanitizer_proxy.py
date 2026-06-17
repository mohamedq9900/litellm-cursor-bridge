#!/usr/bin/env python3
"""Sanitizing/translating reverse proxy in front of LiteLLM.

Cursor's "Override OpenAI Base URL" feature, when pointed at a Claude model,
actually emits a HYBRID Anthropic-shaped payload on the OpenAI endpoint:

  * tools are FLAT  -> {"name":..., "description":..., "parameters":...}
  * system is a top-level array of text blocks
  * assistant messages carry `tool_use` content blocks
  * user messages carry `tool_result` content blocks
  * tool_choice uses Anthropic shape {"type":"auto"/"any"/"tool"}

LiteLLM expects strict OpenAI Chat Completions input, so multi-turn agent
runs blow up with "invalid content type=tool_result". This proxy rewrites
the body into clean OpenAI format before forwarding, and streams the
response (incl. SSE) straight back.

Listen:  127.0.0.1:4001   ->   forward:  http://127.0.0.1:4000
"""
import json
import urllib.request
import urllib.error
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

UPSTREAM = "http://127.0.0.1:4000"
LISTEN = ("127.0.0.1", 4001)

HOP_BY_HOP = {
    "connection", "keep-alive", "proxy-authenticate", "proxy-authorization",
    "te", "trailers", "transfer-encoding", "upgrade", "content-length", "host",
}


def _text_from_blocks(blocks):
    parts = []
    for b in blocks:
        if isinstance(b, dict) and b.get("type") == "text":
            parts.append(b.get("text", ""))
        elif isinstance(b, str):
            parts.append(b)
    return "\n".join(p for p in parts if p)


def _normalize_tools(tools):
    out = []
    for t in tools:
        if not isinstance(t, dict):
            continue
        fn = t.get("function")
        if isinstance(fn, dict) and isinstance(fn.get("name"), str) and fn["name"].strip():
            out.append(t)
            continue
        name = t.get("name")
        if not (isinstance(name, str) and name.strip()):
            continue  # drop nameless/malformed
        params = t.get("parameters")
        if params is None:
            params = t.get("input_schema")
        if params is None:
            params = {"type": "object", "properties": {}}
        out.append({
            "type": "function",
            "function": {
                "name": name,
                "description": t.get("description", "") or "",
                "parameters": params,
            },
        })
    return out


def _normalize_tool_choice(tc):
    if isinstance(tc, dict):
        t = tc.get("type")
        if t in ("auto", "none"):
            return t
        if t == "any":
            return "required"
        if t == "tool" and tc.get("name"):
            return {"type": "function", "function": {"name": tc["name"]}}
    return tc


def _convert_messages(messages):
    """Anthropic-style message list -> OpenAI message list."""
    out = []
    for m in messages:
        if not isinstance(m, dict):
            continue
        role = m.get("role")
        content = m.get("content")

        if isinstance(content, str) or content is None:
            # Already OpenAI-native (Copilot sends this shape). Preserve the
            # tool-call linkage fields, else Anthropic rejects orphaned
            # tool_result blocks ("no corresponding tool_use").
            msg = {"role": role}
            tool_calls = m.get("tool_calls")
            if isinstance(tool_calls, list) and tool_calls:
                msg["tool_calls"] = tool_calls
                msg["content"] = content  # may be None; valid with tool_calls
            else:
                msg["content"] = content if content is not None else ""
            if role == "tool" and m.get("tool_call_id"):
                msg["tool_call_id"] = m["tool_call_id"]
            if m.get("name"):
                msg["name"] = m["name"]
            out.append(msg)
            continue
        if not isinstance(content, list):
            out.append(m)
            continue

        if role == "assistant":
            text_parts, tool_calls = [], []
            for b in content:
                if not isinstance(b, dict):
                    continue
                bt = b.get("type")
                if bt == "text":
                    text_parts.append(b.get("text", ""))
                elif bt == "tool_use":
                    tool_calls.append({
                        "id": b.get("id"),
                        "type": "function",
                        "function": {
                            "name": b.get("name"),
                            "arguments": json.dumps(b.get("input", {})),
                        },
                    })
                # drop thinking/redacted_thinking blocks from history
            msg = {"role": "assistant", "content": "\n".join(text_parts)}
            if tool_calls:
                msg["tool_calls"] = tool_calls
                if not msg["content"]:
                    msg["content"] = None
            out.append(msg)

        elif role == "user":
            tool_msgs, text_parts = [], []
            for b in content:
                if not isinstance(b, dict):
                    continue
                bt = b.get("type")
                if bt == "tool_result":
                    c = b.get("content")
                    if isinstance(c, list):
                        c = _text_from_blocks(c)
                    if not isinstance(c, str):
                        c = json.dumps(c)
                    tool_msgs.append({
                        "role": "tool",
                        "tool_call_id": b.get("tool_use_id"),
                        "content": c,
                    })
                elif bt == "text":
                    text_parts.append(b.get("text", ""))
                # images and other block types are skipped
            # tool results answer the *previous* assistant tool_calls -> emit first
            out.extend(tool_msgs)
            if text_parts:
                out.append({"role": "user", "content": "\n".join(text_parts)})
            elif not tool_msgs:
                out.append({"role": "user", "content": ""})
        else:
            out.append({"role": role, "content": _text_from_blocks(content)})
    return out


def sanitize_body(raw: bytes) -> bytes:
    try:
        data = json.loads(raw)
    except Exception:
        return raw
    if not isinstance(data, dict):
        return raw
    if "messages" not in data:
        return raw

    # 1) Fold top-level Anthropic `system` into a leading system message.
    sys = data.pop("system", None)
    sys_msg = None
    if sys:
        text = _text_from_blocks(sys) if isinstance(sys, list) else (sys if isinstance(sys, str) else "")
        if text:
            sys_msg = {"role": "system", "content": text}

    # 2) Convert messages to OpenAI shape.
    msgs = _convert_messages(data.get("messages", []))
    if sys_msg:
        msgs = [sys_msg] + msgs
    data["messages"] = msgs

    # 3) Normalize tools + tool_choice.
    if isinstance(data.get("tools"), list):
        norm = _normalize_tools(data["tools"])
        if norm:
            data["tools"] = norm
        else:
            data.pop("tools", None)
            data.pop("tool_choice", None)
    if "tool_choice" in data:
        data["tool_choice"] = _normalize_tool_choice(data["tool_choice"])

    # 4) Drop Anthropic-only metadata that the OpenAI route doesn't expect.
    data.pop("metadata", None)

    try:
        return json.dumps(data).encode("utf-8")
    except Exception:
        return raw


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def _proxy(self, method: str):
        length = int(self.headers.get("Content-Length", 0) or 0)
        body = self.rfile.read(length) if length else b""
        if body and method in ("POST", "PUT", "PATCH"):
            try:
                body = sanitize_body(body)
            except Exception:
                pass

        headers = {}
        for k, v in self.headers.items():
            if k.lower() in HOP_BY_HOP:
                continue
            headers[k] = v
        if body:
            headers["Content-Length"] = str(len(body))

        url = UPSTREAM + self.path
        req = urllib.request.Request(url, data=body or None, headers=headers, method=method)
        try:
            resp = urllib.request.urlopen(req, timeout=600)
        except urllib.error.HTTPError as e:
            resp = e
        except Exception as e:
            self.send_response(502)
            self.send_header("Connection", "close")
            self.end_headers()
            self.wfile.write(str(e).encode())
            return

        # Signal end-of-body by closing the connection (no re-framing).
        self.close_connection = True
        self.send_response(resp.status)
        for k, v in resp.headers.items():
            if k.lower() in HOP_BY_HOP:
                continue
            self.send_header(k, v)
        self.send_header("Connection", "close")
        self.end_headers()
        try:
            while True:
                chunk = resp.read(8192)
                if not chunk:
                    break
                self.wfile.write(chunk)
                self.wfile.flush()
        except Exception:
            pass

    def do_POST(self):
        self._proxy("POST")

    def do_GET(self):
        self._proxy("GET")

    def do_PUT(self):
        self._proxy("PUT")

    def do_DELETE(self):
        self._proxy("DELETE")

    def log_message(self, *a):
        pass


if __name__ == "__main__":
    print(f"sanitizer proxy: http://{LISTEN[0]}:{LISTEN[1]}  ->  {UPSTREAM}")
    ThreadingHTTPServer(LISTEN, Handler).serve_forever()
