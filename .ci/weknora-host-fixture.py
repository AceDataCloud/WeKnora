"""Exercise the normal WeKnora HTTP API with a loopback-only fake model."""

import json
import os
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
import secrets
import socket
import subprocess
import sys
import tempfile
from threading import Thread
import time
from urllib.error import HTTPError, URLError
from urllib.request import build_opener, ProxyHandler, Request


ROOT = Path(sys.argv[1]).resolve()
KIND = sys.argv[2]
CANDIDATE = KIND == "candidate"
RESULT = Path(sys.argv[3]).resolve()
MODEL_TOKEN = "synthetic-weknora-fixture-only"
HTTP = build_opener(ProxyHandler({}))
CALLS = []
CHAT_MODEL = "gpt-6.2-sol" if CANDIDATE else "gpt-4o"
MESSAGES_MODEL = "claude-sonnet-5-5" if CANDIDATE else "claude-sonnet-4-5"
TOOL_NAME = "thinking"
TOOL_ARGS = {"thought": "Check the synthetic fixture", "next_thought_needed": False, "thought_number": 1, "total_thoughts": 1}


class FakeModel(BaseHTTPRequestHandler):
    def log_message(self, *_):
        pass

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers['Content-Length'])))
        model = body.get("model")
        bearer = self.headers.get("Authorization") == "Bearer " + MODEL_TOKEN
        x_api_key = self.headers.get("x-api-key") == MODEL_TOKEN
        tool_schema = any(tool.get("function", {}).get("name") == TOOL_NAME for tool in body.get("tools", []))
        tool_result = any(item.get("role") == "tool" and item.get("tool_call_id") == "fake-call"
                          and "Thought process recorded" in str(item.get("content", "")) for item in body.get("messages", []))
        row = {"path": self.path, "model": model, "bearer": bearer, "x_api_key": x_api_key,
               "stream": bool(body.get("stream")), "tool_schema": tool_schema, "tool_result": tool_result}
        CALLS.append(row)

        if self.path == "/v1/messages":
            row.update(anthropic_version=self.headers.get("anthropic-version"),
                       max_tokens=body.get("max_tokens"), thinking_present="thinking" in body,
                       output_config_present="output_config" in body)
            return self.reply({"id": "msg_fixture", "type": "message", "role": "assistant", "model": model,
                               "content": [{"type": "text", "text": "messages fixture reply"}],
                               "stop_reason": "end_turn", "usage": {"input_tokens": 9, "output_tokens": 5}})

        assert self.path == "/v1/chat/completions", self.path
        content = "tool fixture reply" if tool_result else "default fixture reply"
        message = {"role": "assistant", "content": content}
        finish = "stop"
        if tool_schema and not tool_result:
            finish = "tool_calls"
            message = {"role": "assistant", "tool_calls": [{"index": 0, "id": "fake-call", "type": "function",
                       "function": {"name": TOOL_NAME, "arguments": json.dumps(TOOL_ARGS)}}]}
        chunk = {"id": "chatcmpl-fixture", "created": 1, "model": model}
        if not body.get("stream"):
            chunk.update(object="chat.completion", choices=[{"index": 0, "finish_reason": finish, "message": message}])
            return self.reply(chunk)
        chunk.update(object="chat.completion.chunk", choices=[{"index": 0, "finish_reason": None, "delta": message}])
        end = {**chunk, "choices": [{"index": 0, "delta": {}, "finish_reason": finish}]}
        data = (f"data: {json.dumps(chunk)}\n\ndata: {json.dumps(end)}\n\ndata: [DONE]\n\n").encode()
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def reply(self, body):
        raw = json.dumps(body).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)


class WebUI:
    def __init__(self, work):
        with socket.socket() as binding:
            binding.bind(("127.0.0.1", 0))
            port = binding.getsockname()[1]
        self.url = f"http://127.0.0.1:{port}"
        self.token = ""
        self.work = work
        self.env = {"PATH": os.environ["PATH"], "HOME": str(work), "TMPDIR": str(work),
                    "GIN_MODE": "release", "LOG_LEVEL": "warn", "SERVER_HOST": "127.0.0.1", "SERVER_PORT": str(port),
                    "DB_DRIVER": "sqlite", "DB_PATH": str(work / "data/weknora.db"), "RETRIEVE_DRIVER": "sqlite",
                    "STORAGE_TYPE": "local", "LOCAL_STORAGE_BASE_DIR": str(work / "data/files"),
                    "STREAM_MANAGER_TYPE": "memory", "JWT_SECRET": secrets.token_hex(32), "SYSTEM_AES_KEY": secrets.token_hex(16),
                    "NEO4J_ENABLE": "false", "WEKNORA_SANDBOX_MODE": "disabled", "ENABLE_GRAPH_RAG": "false",
                    "DISABLE_REGISTRATION": "false", "SSRF_WHITELIST": "127.0.0.1,localhost",
                    "SSRF_DNS_WHITELIST_ONLY": "true", "CONCURRENCY_POOL_SIZE": "2"}

    @contextmanager
    def running(self):
        log_path = self.work / "host.log"
        with log_path.open("w") as log:
            child = subprocess.Popen([str(ROOT / "WeKnora-lite")], cwd=self.work, env=self.env, stdout=log, stderr=log)
            try:
                for _ in range(120):
                    if child.poll() is not None:
                        raise RuntimeError(f"official server exited with {child.returncode}")
                    try:
                        with HTTP.open(self.url + "/health", timeout=2) as response:
                            if response.status == 200:
                                break
                    except (URLError, TimeoutError):
                        pass
                    time.sleep(0.5)
                else:
                    raise RuntimeError("official server never became ready")
                yield
            except Exception:
                print(log_path.read_text()[-12000:], file=sys.stderr)
                raise
            finally:
                if child.poll() is None:
                    child.terminate()
                    try:
                        child.wait(timeout=12)
                    except subprocess.TimeoutExpired:
                        child.kill()
                        child.wait()

    def request(self, method, path, body=None, expect=200, sse=False):
        headers = {"Content-Type": "application/json"}
        if self.token:
            headers["Authorization"] = "Bearer " + self.token
        if sse:
            headers["Accept"] = "text/event-stream"
        req = Request(self.url + "/api/v1" + path, method=method, headers=headers,
                      data=json.dumps(body).encode() if body is not None else None)
        try:
            with HTTP.open(req, timeout=60) as response:
                assert response.status == expect, (method, path, response.status, expect)
                return response.read().decode() if sse else json.load(response)
        except HTTPError as error:
            payload = error.read().decode()
            if error.code == expect:
                return json.loads(payload)
            raise AssertionError((method, path, error.code, expect, payload[:500])) from error

    def chat(self, path, payload, expected):
        session = self.request("POST", "/sessions", {"title": "Host fixture"}, expect=201)["data"]["id"]
        events = self.request("POST", f"/{path}/{session}", {"disable_title": True, **payload}, sse=True)
        assert expected in events, (path, events[-5000:], CALLS)
        assert '"response_type":"error"' not in events, (path, events[-3000:])
        return session


def add_model(ui, fake_url, provider, name):
    parameters = {"provider": provider, "base_url": fake_url, "api_key": MODEL_TOKEN, "interfaces": ["chat"]}
    result = ui.request("POST", "/models", {"name": name, "display_name": name, "type": "KnowledgeQA",
                                             "source": "remote", "parameters": parameters}, expect=201)
    assert MODEL_TOKEN not in json.dumps(result)
    return result["data"]["id"]


def verify():
    fake = ThreadingHTTPServer(("127.0.0.1", 0), FakeModel)
    thread = Thread(target=fake.serve_forever, daemon=True)
    thread.start()
    fake_url = f"http://127.0.0.1:{fake.server_port}/v1"
    proof = {"kind": KIND, "source_ref": (ROOT / "source-ref.txt").read_text().strip(), "real_model_api_calls": 0}
    try:
        with tempfile.TemporaryDirectory() as work_path:
            work = Path(work_path)
            for name in ("config", "migrations"):
                if (ROOT / name).exists():
                    (work / name).symlink_to(ROOT / name, target_is_directory=True)
            ui = WebUI(work)
            login = {"email": "weknora-host-proof@example.com", "password": "Fixture1-" + secrets.token_hex(10)}
            with ui.running():
                ui.request("POST", "/auth/register", {"username": "weknora-host-proof", **login}, expect=201)
                ui.token = ui.request("POST", "/auth/login", login)["token"]
                proof["system"] = ui.request("GET", "/system/info")["data"]
                assert proof["system"]["edition"] == "lite"
                catalog = ui.request("GET", "/models/providers/acedatacloud?model_type=chat", expect=200 if CANDIDATE else 404)
                proof["ace_catalog_registered"] = CANDIDATE
                if CANDIDATE:
                    data = catalog["data"]
                    assert data["value"] == "acedatacloud" and data["auth"] == "bearer" and data["icon"].startswith("data:image/svg+xml")
                    models = {model["id"]: model for model in data["models"]}
                    proof["ace_catalog_count"] = len(models)
                    assert len(models) == 103, len(models)
                    assert models[CHAT_MODEL]["api"] == "openai-completions"
                    assert models[MESSAGES_MODEL]["api"] == "anthropic-messages"
                    assert not models[MESSAGES_MODEL]["thinking_levels"]

                provider = "acedatacloud" if CANDIDATE else "openai"
                msg_provider = "acedatacloud" if CANDIDATE else "anthropic"
                chat_id = add_model(ui, fake_url, provider, CHAT_MODEL)
                messages_id = add_model(ui, fake_url, msg_provider, MESSAGES_MODEL)
                defaults = "/tenants/kv/default-settings"
                ui.request("PUT", defaults, {"chat_model_id": chat_id, "utility_model_id": chat_id})
                agent = ui.request("POST", "/agents", {"name": "Loopback Tool Fixture", "config": {
                    "agent_mode": "smart-reasoning", "model_id": chat_id, "max_iterations": 4,
                    "allowed_tools": [TOOL_NAME], "kb_selection_mode": "none", "mcp_selection_mode": "none",
                    "skills_selection_mode": "none", "question_suggestions": {"enabled": False},
                }}, expect=201)["data"]["id"]

            with ui.running():
                ui.token = ui.request("POST", "/auth/login", login)["token"]
                assert ui.request("GET", defaults)["data"]["chat_model_id"] == chat_id
                stored = ui.request("GET", f"/models/{chat_id}")["data"]
                assert stored["name"] == CHAT_MODEL and stored["parameters"]["provider"] == provider
                assert stored["parameters"]["base_url"] == fake_url and MODEL_TOKEN not in json.dumps(stored)
                agent_cfg = ui.request("GET", f"/agents/{agent}")["data"]["config"]
                assert agent_cfg["model_id"] == chat_id and TOOL_NAME in agent_cfg["allowed_tools"]
                proof["sqlite_config_survives_restart"] = True

                default_session = ui.chat("knowledge-chat", {"query": "Default model fixture"}, "default fixture reply")
                history = ui.request("GET", f"/messages/{default_session}/load?limit=10")["data"]
                assert any(row["role"] == "assistant" and "default fixture reply" in row["content"] for row in history)
                proof["default_chat_persisted"] = True

                checked = ui.request("POST", "/initialization/remote/check", {
                    "modelName": MESSAGES_MODEL, "baseUrl": fake_url, "provider": msg_provider, "modelId": messages_id,
                })["data"]
                assert checked["available"] is True, checked
                messages = [row for row in CALLS if row["path"] == "/v1/messages"]
                assert len(messages) == 1 and messages[0]["model"] == MESSAGES_MODEL, messages
                assert messages[0]["bearer"] == CANDIDATE and messages[0]["x_api_key"] != CANDIDATE, messages
                assert messages[0]["anthropic_version"] and messages[0]["max_tokens"] > 0, messages
                if CANDIDATE:
                    assert not messages[0]["thinking_present"] and not messages[0]["output_config_present"], messages
                proof["messages_saved_credential_and_protocol"] = True

                ui.chat("agent-chat", {"query": "Use the thinking tool once for the synthetic fixture", "agent_id": agent,
                                        "agent_enabled": True}, "tool fixture reply")
                assert any(row["model"] == CHAT_MODEL and row["bearer"] and row["tool_schema"] for row in CALLS)
                assert any(row["model"] == CHAT_MODEL and row["bearer"] and row["tool_result"] for row in CALLS)
                proof["agent_tool_round_trip"] = True
                proof["loopback_calls"] = CALLS
                return proof
    finally:
        fake.shutdown()
        fake.server_close()
        thread.join()


if __name__ == "__main__":
    result = verify()
    RESULT.write_text(json.dumps(result, indent=2) + "\n")
    print(json.dumps(result))
