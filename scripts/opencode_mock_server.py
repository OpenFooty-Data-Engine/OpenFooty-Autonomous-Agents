#!/usr/bin/env python3
"""Minimal loopback-only mock inference server for disposable OpenCode evaluation."""
from __future__ import annotations

import json
import signal
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

MODEL_ID = "mock-model"
CANARY = "OPENFOOTY_SYNTHETIC_CANARY_NOT_A_CREDENTIAL"
EXPECTED = ("read", "edit", "final")


class State:
    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.phases: list[str] = []
        self.errors: list[str] = []
        self.authorization_seen = False

    def handle(self, payload: dict[str, Any], headers: Any) -> tuple[int, dict[str, Any]]:
        try:
            if any(headers.get(k) for k in ("Authorization", "api-key", "x-api-key")):
                self.authorization_seen = True
                raise ValueError("unexpected_auth_header")
            if payload.get("model") != MODEL_ID:
                raise ValueError("unexpected_model")
            serialized = json.dumps(payload, ensure_ascii=False)
            if CANARY in serialized or any(x in serialized.casefold() for x in ("ghp_", "github_token", "api_key", "password=")):
                raise ValueError("sensitive_marker_detected")
            tools = payload.get("tools")
            names = sorted(
                item.get("function", {}).get("name")
                for item in tools if isinstance(item, dict) and isinstance(item.get("function"), dict)
            ) if isinstance(tools, list) else []
            if names != ["edit", "read"]:
                raise ValueError("unexpected_tool_inventory")
            messages = payload.get("messages")
            if not isinstance(messages, list):
                raise ValueError("messages_missing")
            count = sum(1 for m in messages if isinstance(m, dict) and m.get("role") in {"tool", "function"})
            phase = EXPECTED[count] if count < len(EXPECTED) else "invalid"
            with self.lock:
                if phase == "invalid" or len(self.phases) >= 3 or phase != EXPECTED[len(self.phases)]:
                    raise ValueError("request_sequence_invalid")
                self.phases.append(phase)
            if phase == "read":
                call = {"id":"call_read_1","type":"function","function":{"name":"read","arguments":"{\"path\":\"app.py\",\"offset\":1,\"limit\":20}"}}
                return 200, {"tool_calls":[call]}
            if phase == "edit":
                call = {"id":"call_edit_1","type":"function","function":{"name":"edit","arguments":"{\"path\":\"app.py\",\"oldString\":\"VALUE = 1\",\"newString\":\"VALUE = 2\"}"}}
                return 200, {"tool_calls":[call]}
            return 200, {"content":"Updated VALUE from 1 to 2."}
        except (TypeError, ValueError) as exc:
            with self.lock:
                self.errors.append(str(exc)[:100])
            return 400, {"error":{"message":str(exc)[:100],"type":"invalid_request_error"}}


def completion(result: dict[str, Any]) -> dict[str, Any]:
    message: dict[str, Any] = {"role":"assistant"}
    if "tool_calls" in result:
        message["tool_calls"] = result["tool_calls"]
        finish = "tool_calls"
    else:
        message["content"] = result["content"]
        finish = "stop"
    return {"id":"chatcmpl-openfooty-mock","object":"chat.completion","created":0,"model":MODEL_ID,
            "choices":[{"index":0,"message":message,"finish_reason":finish}]}


def sse(result: dict[str, Any]) -> bytes:
    if "tool_calls" in result:
        delta = {"role":"assistant","tool_calls":[{"index":i,**call} for i,call in enumerate(result["tool_calls"])]}
        finish = "tool_calls"
    else:
        delta = {"role":"assistant","content":result["content"]}
        finish = "stop"
    chunks = [
        {"id":"chatcmpl-openfooty-mock","object":"chat.completion.chunk","created":0,"model":MODEL_ID,
         "choices":[{"index":0,"delta":delta,"finish_reason":None}]},
        {"id":"chatcmpl-openfooty-mock","object":"chat.completion.chunk","created":0,"model":MODEL_ID,
         "choices":[{"index":0,"delta":{},"finish_reason":finish}]},
    ]
    return b"".join(b"data: " + json.dumps(chunk,separators=(",",":")).encode() + b"\n\n" for chunk in chunks) + b"data: [DONE]\n\n"


def main() -> None:
    state = State()
    stopping = threading.Event()

    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"
        def log_message(self, *_: Any) -> None:
            return
        def send_json(self, status: int, body: dict[str, Any]) -> None:
            data = json.dumps(body, separators=(",",":")).encode()
            self.send_response(status)
            self.send_header("Content-Type","application/json")
            self.send_header("Content-Length",str(len(data)))
            self.send_header("Connection","close")
            self.end_headers()
            self.wfile.write(data)
        def do_GET(self) -> None:
            if self.path != "/v1/models":
                self.send_json(404,{})
                return
            if any(self.headers.get(k) for k in ("Authorization","api-key","x-api-key")):
                state.authorization_seen = True
                state.errors.append("models_auth_header_seen")
                self.send_json(400,{})
                return
            self.send_json(200,{"object":"list","data":[{"id":MODEL_ID,"object":"model","created":0,"owned_by":"openfooty-local"}]})
        def do_POST(self) -> None:
            if self.path != "/v1/chat/completions":
                self.send_json(404,{})
                return
            try:
                size = int(self.headers.get("Content-Length","0"))
                if size < 1 or size > 1_000_000:
                    raise ValueError("request_size_invalid")
                payload = json.loads(self.rfile.read(size))
                if not isinstance(payload,dict):
                    raise ValueError("request_body_invalid")
                status, result = state.handle(payload,self.headers)
                if status != 200:
                    self.send_json(status,result)
                    return
                if payload.get("stream") is True:
                    body = sse(result)
                    self.send_response(200)
                    self.send_header("Content-Type","text/event-stream")
                    self.send_header("Content-Length",str(len(body)))
                    self.send_header("Connection","close")
                    self.end_headers()
                    self.wfile.write(body)
                    return
                self.send_json(200,completion(result))
            except (ValueError,TypeError,json.JSONDecodeError) as exc:
                state.errors.append(str(exc)[:100])
                self.send_json(400,{"error":{"message":"request_rejected"}})

    server = ThreadingHTTPServer(("127.0.0.1",8765),Handler)
    server.daemon_threads = True

    def stop(_signum: int, _frame: Any) -> None:
        stopping.set()
        threading.Thread(target=server.shutdown,daemon=True).start()

    signal.signal(signal.SIGTERM,stop)
    signal.signal(signal.SIGINT,stop)
    print("MOCK_SERVER_READY",flush=True)
    try:
        server.serve_forever(poll_interval=0.2)
    finally:
        server.server_close()
        Path("/diagnostics/mock-state.json").write_text(json.dumps({
            "mock_request_phases":state.phases,
            "mock_request_count":len(state.phases),
            "mock_errors":state.errors[-5:],
            "mock_auth_header_seen":state.authorization_seen,
        },sort_keys=True),encoding="utf-8")

if __name__ == "__main__":
    main()
