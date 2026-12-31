#!/usr/bin/env python3
"""tools/dsh/mcp_server.py 的零外部依赖单元测试。"""

from __future__ import annotations

import http.client
import json
import os
import re
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch
from urllib.parse import urlparse

if __package__:
    from . import mcp_server
else:
    import mcp_server

REPO_ROOT = Path(__file__).resolve().parent
MCP_SERVER = REPO_ROOT / "mcp_server.py"

MOCK_SDK_DSH_CODE = r'''#!/usr/bin/env python3
import json
import os
import sys
import threading
import time
from pathlib import Path

STATE_FILE = os.environ.get("MOCK_DSH_STATE_FILE")
STDOUT_LOCK = threading.Lock()


def send(obj):
    raw = (json.dumps(obj, ensure_ascii=False) + "\n").encode("utf-8")
    with STDOUT_LOCK:
        sys.stdout.buffer.write(raw)
        sys.stdout.buffer.flush()


def read_frame():
    raw = sys.stdin.buffer.readline()
    if not raw:
        return None
    line = raw.decode("utf-8", errors="replace").strip()
    if not line:
        return {}
    return json.loads(line)


def load_persisted(sid):
    if not STATE_FILE:
        return None
    p = Path(STATE_FILE)
    if not p.exists():
        return None
    data = json.loads(p.read_text(encoding="utf-8"))
    return data.get(sid)


def save_persisted(sid, val):
    if not STATE_FILE:
        return
    p = Path(STATE_FILE)
    data = json.loads(p.read_text(encoding="utf-8")) if p.exists() else {}
    data[sid] = val
    p.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")


def append_event_record(key, val):
    if not STATE_FILE:
        return
    p = Path(STATE_FILE)
    data = json.loads(p.read_text(encoding="utf-8")) if p.exists() else {}
    lst = data.setdefault(key, [])
    lst.append(val)
    p.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")


initialized_info = None
sessions = {}
resumed_sessions = set()
cancel_events = {}
state_lock = threading.Lock()
is_companion_patch = any(a.endswith("all_presets.yml") for a in sys.argv[1:])
companion_enabled = os.environ.get("MOCK_DSH_COMPANION") == "1" and is_companion_patch
companion_fail = os.environ.get("MOCK_DSH_COMPANION_FAIL") == "1" and is_companion_patch

# 将收到的命令行与关键环境变量记录到 state 以便断言
argv_record = sys.argv[1:]
perm_mode = os.environ.get("DSH_PERMISSION_MODE")
recursion_flag = os.environ.get("DSH_SUBAGENT_ACTIVE")

while True:
    frame = read_frame()
    if frame is None:
        break
    if not frame:
        continue
    req_id = frame.get("id")
    method = frame.get("method")
    params = frame.get("params") or {}

    if method == "initialize":
        if companion_fail:
            send({"jsonrpc": "2.0", "id": req_id, "error": {"code": -32000, "message": "companion boot failed"}})
            continue
        initialized_info = {
            "pid": os.getpid(),
            "params": params,
            "argv": argv_record,
            "DSH_PERMISSION_MODE": perm_mode,
            "DSH_SUBAGENT_ACTIVE": recursion_flag,
        }
        result = {"serverInfo": {"name": "deepseek-harness-sdk-runtime", "version": "0.0.1"}}
        if companion_enabled:
            result = {
                "serverInfo": {"name": "dsh-companion", "version": "1.0.0"},
                "capabilities": {
                    "multiSession": True,
                    "sessionCancel": True,
                    "sessionClose": True,
                    "perSessionPreset": True,
                    "perSessionEffort": True,
                    "perSessionCwd": True,
                },
            }
        send({
            "jsonrpc": "2.0",
            "id": req_id,
            "result": result,
        })
    elif method == "session/resume":
        sid = params["sessionId"]
        resumed_sessions.add(sid)
        prev = load_persisted(sid) or "none"
        with state_lock:
            sessions[sid] = {
                "history": [prev],
                "agentPreset": params.get("agentPreset"),
                "reasoningEffort": params.get("reasoningEffort"),
                "permissionMode": params.get("permissionMode"),
                "cwd": params.get("cwd"),
            }
        send({"jsonrpc": "2.0", "id": req_id, "result": {}})
    elif method == "session/cancel":
        sid = params["sessionId"]
        with state_lock:
            ev = cancel_events.get(sid)
        cancelled = False
        if ev is not None:
            ev.set()
            cancelled = True
        append_event_record("__cancelled_sessions__", sid)
        send({"jsonrpc": "2.0", "id": req_id, "result": {"cancelled": cancelled}})
    elif method == "session/close":
        sid = params["sessionId"]
        with state_lock:
            ev = cancel_events.pop(sid, None)
            if ev is not None:
                ev.set()
            existed = sessions.pop(sid, None) is not None
        append_event_record("__closed_sessions__", sid)
        send({"jsonrpc": "2.0", "id": req_id, "result": {"closed": existed}})
    elif method == "session/query":
        sid = params["sessionId"]
        text = params["contentBlocks"][0]["text"]
        if os.environ.get("MOCK_DSH_REJECT_COMPACT") == "1":
            send({"jsonrpc": "2.0", "id": req_id, "error": {"code": -32601, "message": "session/query not supported"}})
        else:
            sess = sessions.setdefault(sid, {"history": []})
            sess["compacted"] = sess.get("compacted", 0) + 1
            send({
                "jsonrpc": "2.0",
                "method": "session.event",
                "params": {"sessionId": sid, "event": {"type": "compaction/start", "data": {"command": text}}},
            })
            send({"jsonrpc": "2.0", "id": req_id, "result": {"compacted": True, "command": text, "count": sess["compacted"]}})
    elif method == "session/prompt":
        sid = params["sessionId"]
        text = params["contentBlocks"][0]["text"]
        with state_lock:
            sess = sessions.setdefault(sid, {"history": []})
            sess["last_prompt"] = text
            sess["history"].append(text)
            sess.update({k: params[k] for k in ("provider", "model") if k in params})
            if "agentPreset" in params:
                sess["agentPreset"] = params.get("agentPreset")
            if "reasoningEffort" in params:
                sess["reasoningEffort"] = params.get("reasoningEffort")
            if "permissionMode" in params:
                sess["permissionMode"] = params.get("permissionMode")
            if "cwd" in params:
                sess["cwd"] = params.get("cwd")
        save_persisted(sid, text)
        send({"jsonrpc": "2.0", "id": req_id, "result": {"messageId": "msg-1"}})
    elif method == "session/wait":
        sid = params["sessionId"]
        if companion_enabled:
            def _run_companion_wait(w_req_id, w_sid):
                ev = threading.Event()
                with state_lock:
                    cancel_events[w_sid] = ev
                    sess = dict(sessions[w_sid])
                prompt = sess["last_prompt"]
                try:
                    if prompt.startswith("SLOW:"):
                        delay = float(prompt.split(":", 1)[1])
                        ev.wait(timeout=delay)
                    if ev.is_set():
                        send({"jsonrpc": "2.0", "id": w_req_id, "result": {"cancelled": True}})
                        return
                    info = {
                        "pid": os.getpid(),
                        "agentPreset": sess.get("agentPreset"),
                        "provider": sess.get("provider"),
                        "model": sess.get("model"),
                        "reasoningEffort": sess.get("reasoningEffort"),
                        "permissionMode": sess.get("permissionMode"),
                        "cwd": sess.get("cwd"),
                        "prompt": prompt,
                        "argv": argv_record,
                    }
                    send({
                        "jsonrpc": "2.0",
                        "method": "session.event",
                        "params": {"sessionId": w_sid, "event": {"type": "step/start", "data": {"turn": 1, "step": 1}}},
                    })
                    send({
                        "jsonrpc": "2.0",
                        "method": "session.event",
                        "params": {
                            "sessionId": w_sid,
                            "event": {
                                "type": "assistant/message",
                                "data": {
                                    "usage": {"totalTokens": 42},
                                    "message": {"content": [{"type": "text", "text": json.dumps(info, ensure_ascii=False)}]},
                                },
                            },
                        },
                    })
                    send({"jsonrpc": "2.0", "id": w_req_id, "result": {}})
                finally:
                    with state_lock:
                        if cancel_events.get(w_sid) is ev:
                            cancel_events.pop(w_sid, None)

            threading.Thread(target=_run_companion_wait, args=(req_id, sid), daemon=True).start()
            continue

        sess = sessions[sid]
        prompt = sess["last_prompt"]

        if prompt.startswith("SLOW:"):
            time.sleep(float(prompt.split(":", 1)[1]))

        if prompt == "TRIGGER_APPROVAL":
            send({
                "jsonrpc": "2.0",
                "method": "session.event",
                "params": {"sessionId": sid, "event": {"type": "step/start", "data": {"turn": 1, "step": 1}}},
            })
            send({
                "jsonrpc": "2.0",
                "method": "session.event",
                "params": {
                    "sessionId": sid,
                    "event": {
                        "type": "tool/call",
                        "data": {"callId": "call_bash_1", "name": "pwsh", "arguments": "{\"command\":\"echo hi\"}"},
                    },
                },
            })
            send({
                "jsonrpc": "2.0",
                "id": "srv_apr_1",
                "method": "approval/request",
                "params": {
                    "sessionId": sid,
                    "toolName": "pwsh",
                    "callId": "call_bash_1",
                    "reason": "Need permission outside sandbox",
                },
            })
            resp = read_frame()
            outcome = (resp or {}).get("result", {}).get("outcome")
            send({
                "jsonrpc": "2.0",
                "method": "session.event",
                "params": {
                    "sessionId": sid,
                    "event": {
                        "type": "assistant/message",
                        "data": {
                            "usage": {"totalTokens": 120},
                            "message": {
                                "content": [
                                    {"type": "reasoning", "text": "SECRET_THINKING_" + ("X" * 3000)},
                                    {"type": "text", "text": f"APPROVAL_OUTCOME:{outcome}"},
                                ]
                            },
                        },
                    },
                },
            })
            send({"jsonrpc": "2.0", "id": req_id, "result": {}})
        elif prompt == "TRIGGER_QUESTION":
            send({
                "jsonrpc": "2.0",
                "id": "srv_q_1",
                "method": "user-question/ask",
                "params": {
                    "requestId": "uq-99",
                    "sessionId": sid,
                    "questions": [{"id": "q1", "prompt": "Choose mode", "options": ["A", "B"]}],
                },
            })
            resp = read_frame()
            ans = (resp or {}).get("result", {})
            send({
                "jsonrpc": "2.0",
                "method": "session.event",
                "params": {
                    "sessionId": sid,
                    "event": {
                        "type": "assistant/message",
                        "data": {
                            "usage": {"inputTokens": 30, "outputTokens": 20},
                            "message": {"content": [{"type": "text", "text": "ANSWER:" + json.dumps(ans, ensure_ascii=False)}]},
                        },
                    },
                },
            })
            send({"jsonrpc": "2.0", "id": req_id, "result": {}})
        elif prompt == "INSPECT_INIT":
            send({
                "jsonrpc": "2.0",
                "method": "session.event",
                "params": {"sessionId": sid, "event": {"type": "step/start", "data": {"turn": 1, "step": 1}}},
            })
            send({
                "jsonrpc": "2.0",
                "method": "session.event",
                "params": {
                    "sessionId": sid,
                    "event": {
                        "type": "tool/call",
                        "data": {"callId": "c1", "name": "read", "arguments": "{\"path\":\"a.txt\"}"},
                    },
                },
            })
            send({
                "jsonrpc": "2.0",
                "method": "session.event",
                "params": {
                    "sessionId": sid,
                    "event": {
                        "type": "tool/result",
                        "data": {"message": {"toolCallId": "c1", "content": [{"type": "text", "text": "BIG_TOOL_BLOB_" + ("T" * 4000)}]}},
                    },
                },
            })
            send({
                "jsonrpc": "2.0",
                "method": "session.event",
                "params": {
                    "sessionId": sid,
                    "event": {
                        "type": "assistant/message",
                        "data": {
                            "usage": {"totalTokens": 777},
                            "message": {
                                "content": [
                                    {"type": "reasoning", "text": "INTERNAL_COT_" + ("R" * 4000)},
                                    {"type": "text", "text": json.dumps(initialized_info, ensure_ascii=False)},
                                ]
                            },
                        },
                    },
                },
            })
            send({"jsonrpc": "2.0", "id": req_id, "result": {}})
        elif prompt == "RICH_TELEMETRY_AND_PATCH":
            send({
                "jsonrpc": "2.0",
                "method": "session.event",
                "params": {"sessionId": sid, "event": {"type": "step/start", "data": {"turn": 1, "step": 1}}},
            })
            # 重复读取同一文件 3 次 + 另一文件 1 次 => unique=2, duplicate=2
            for idx, fp_name in enumerate(["src/domain/a.gd", "src/domain/a.gd", "src/domain/a.gd", "src/domain/b.gd"]):
                cid = f"rd_{idx}"
                send({
                    "jsonrpc": "2.0",
                    "method": "session.event",
                    "params": {
                        "sessionId": sid,
                        "event": {
                            "type": "tool/call",
                            "data": {"callId": cid, "name": "read", "arguments": json.dumps({"file_path": fp_name})},
                        },
                    },
                })
                send({
                    "jsonrpc": "2.0",
                    "method": "session.event",
                    "params": {
                        "sessionId": sid,
                        "event": {
                            "type": "tool/result",
                            "data": {"message": {"toolCallId": cid, "content": [{"type": "text", "text": "ok"}]}},
                        },
                    },
                })
            # 一个成功的 apply_patch（包含 Add File 与 Update File）
            patch_input = (
                "*** Begin Patch\n"
                "*** Add File: src/domain/state/potion_payload.gd\n"
                "+class_name PotionPayload\n"
                "+extends RefCounted\n"
                "+const SCHEMA_VERSION := 2\n"
                "+var label: StringName = &\"\"\n"
                "+func to_data() -> Dictionary:\n"
                "+\treturn {\"label\": String(label)}\n"
                "*** Update File: src/domain/state/item_stack.gd\n"
                "@@ func stack_key() -> String:\n"
                "-\treturn String(item_id)\n"
                "+\treturn \"%s:%s\" % [String(item_id), String(potion_tag)]\n"
                "@@ func _helper() -> void:\n"
                "-\tpass\n"
                "+\tvar x := 1\n"
                "*** End Patch\n"
            )
            send({
                "jsonrpc": "2.0",
                "method": "session.event",
                "params": {
                    "sessionId": sid,
                    "event": {
                        "type": "tool/call",
                        "data": {"callId": "wp_ok", "name": "apply_patch", "arguments": json.dumps({"input": patch_input})},
                    },
                },
            })
            send({
                "jsonrpc": "2.0",
                "method": "session.event",
                "params": {
                    "sessionId": sid,
                    "event": {
                        "type": "tool/result",
                        "data": {"message": {"toolCallId": "wp_ok", "isError": False, "content": [{"type": "text", "text": "patched"}]}},
                    },
                },
            })
            # 一个失败的 write_file，不应污染 dsh_changes
            send({
                "jsonrpc": "2.0",
                "method": "session.event",
                "params": {
                    "sessionId": sid,
                    "event": {
                        "type": "tool/call",
                        "data": {"callId": "wp_err", "name": "write", "arguments": json.dumps({"file_path": "src/domain/failed_file.gd", "content": "func nope(): pass"})},
                    },
                },
            })
            send({
                "jsonrpc": "2.0",
                "method": "session.event",
                "params": {
                    "sessionId": sid,
                    "event": {
                        "type": "tool/result",
                        "data": {"message": {"toolCallId": "wp_err", "isError": True, "content": [{"type": "text", "text": "permission denied"}]}},
                    },
                },
            })
            send({
                "jsonrpc": "2.0",
                "method": "session.event",
                "params": {"sessionId": sid, "event": {"type": "compaction/prune", "data": {}}},
            })
            send({
                "jsonrpc": "2.0",
                "method": "session.event",
                "params": {"sessionId": sid, "event": {"type": "compaction/start", "data": {}}},
            })
            send({
                "jsonrpc": "2.0",
                "method": "session.event",
                "params": {
                    "sessionId": sid,
                    "event": {
                        "type": "assistant/message",
                        "data": {
                            "usage": {"inputTokens": 10000, "cacheReadTokens": 40000, "outputTokens": 500, "totalTokens": 50500},
                            "message": {"content": [{"type": "text", "text": "step1"}]},
                        },
                    },
                },
            })
            send({
                "jsonrpc": "2.0",
                "method": "session.event",
                "params": {"sessionId": sid, "event": {"type": "step/start", "data": {"turn": 1, "step": 2}}},
            })
            send({
                "jsonrpc": "2.0",
                "method": "session.event",
                "params": {
                    "sessionId": sid,
                    "event": {
                        "type": "assistant/message",
                        "data": {
                            "usage": {"inputTokens": 2000, "cacheReadTokens": 88000, "outputTokens": 300, "totalTokens": 90300},
                            "message": {"content": [{"type": "text", "text": "自然语言最终汇报：已完成药剂载荷与堆叠键改动。"}]},
                        },
                    },
                },
            })
            send({"jsonrpc": "2.0", "id": req_id, "result": {}})
        else:
            resumed_tag = "resumed" if sid in resumed_sessions else "fresh"
            send({
                "jsonrpc": "2.0",
                "method": "session.event",
                "params": {"sessionId": sid, "event": {"type": "step/start", "data": {"turn": 1, "step": 1}}},
            })
            send({
                "jsonrpc": "2.0",
                "method": "session.event",
                "params": {
                    "sessionId": sid,
                    "event": {
                        "type": "assistant/message",
                        "data": {
                            "usage": {"totalTokens": 55},
                            "message": {
                                "content": [
                                    {
                                        "type": "text",
                                        "text": f"ECHO({resumed_tag}):{prompt}|HIST={','.join(sess['history'])}",
                                    }
                                ]
                            },
                        },
                    },
                },
            })
            send({"jsonrpc": "2.0", "id": req_id, "result": {}})
    elif method == "shutdown":
        send({"jsonrpc": "2.0", "id": req_id, "result": {}})
        break
    else:
        send({"jsonrpc": "2.0", "id": req_id, "error": {"code": -32601, "message": "unknown"}})
'''


class _McpClient:
    def __init__(
        self,
        *,
        dsh_bin: str,
        log_dir: Path,
        extra_env: dict[str, str] | None = None,
        extra_args: list[str] | None = None,
    ) -> None:
        env = os.environ.copy()
        if extra_env:
            env.update(extra_env)
        cmd = [
            sys.executable,
            str(MCP_SERVER),
            "--dsh-bin",
            dsh_bin,
            "--log-dir",
            str(log_dir),
            "--repo-root",
            str(REPO_ROOT),
            *(extra_args or []),
        ]
        self.proc = subprocess.Popen(
            cmd,
            cwd=str(REPO_ROOT),
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env=env,
        )
        self._id = 0
        self.notifications: list[dict[str, Any]] = []

    def request(self, method: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
        assert self.proc.stdin is not None and self.proc.stdout is not None
        self._id += 1
        req_id = self._id
        frame: dict[str, Any] = {"jsonrpc": "2.0", "id": req_id, "method": method}
        if params is not None:
            frame["params"] = params
        self.proc.stdin.write((json.dumps(frame, ensure_ascii=False) + "\n").encode("utf-8"))
        self.proc.stdin.flush()
        while True:
            raw = self.proc.stdout.readline()
            if not raw:
                stderr = self.proc.stderr.read().decode("utf-8", errors="replace") if self.proc.stderr else ""
                raise AssertionError(f"MCP server closed stdout unexpectedly; stderr={stderr}")
            msg = json.loads(raw.decode("utf-8"))
            if "id" not in msg:
                self.notifications.append(msg)
                continue
            return msg

    def send_request_async(self, method: str, params: dict[str, Any] | None = None) -> int:
        assert self.proc.stdin is not None
        self._id += 1
        req_id = self._id
        frame: dict[str, Any] = {"jsonrpc": "2.0", "id": req_id, "method": method}
        if params is not None:
            frame["params"] = params
        self.proc.stdin.write((json.dumps(frame, ensure_ascii=False) + "\n").encode("utf-8"))
        self.proc.stdin.flush()
        return req_id

    def read_frame(self) -> dict[str, Any]:
        assert self.proc.stdout is not None
        raw = self.proc.stdout.readline()
        if not raw:
            stderr = self.proc.stderr.read().decode("utf-8", errors="replace") if self.proc.stderr else ""
            raise AssertionError(f"MCP server closed stdout unexpectedly; stderr={stderr}")
        return json.loads(raw.decode("utf-8"))

    def notify(self, method: str, params: dict[str, Any] | None = None) -> None:
        assert self.proc.stdin is not None
        frame: dict[str, Any] = {"jsonrpc": "2.0", "method": method}
        if params is not None:
            frame["params"] = params
        self.proc.stdin.write((json.dumps(frame, ensure_ascii=False) + "\n").encode("utf-8"))
        self.proc.stdin.flush()

    def call_tool(
        self,
        name: str,
        arguments: dict[str, Any],
        *,
        meta: dict[str, Any] | None = None,
    ) -> tuple[str, bool]:
        params: dict[str, Any] = {"name": name, "arguments": arguments}
        if meta is not None:
            params["_meta"] = meta
        resp = self.request("tools/call", params)
        if "error" in resp:
            raise AssertionError(f"Unexpected JSON-RPC error: {resp['error']}")
        result = resp["result"]
        return result["content"][0]["text"], bool(result.get("isError", False))

    def close(self) -> int:
        if self.proc.stdin:
            try:
                self.proc.stdin.close()
            except OSError:
                pass
        rc = self.proc.wait(timeout=10)
        for p in (self.proc.stdout, self.proc.stderr):
            if p:
                try:
                    p.close()
                except OSError:
                    pass
        return rc


def _parse_header(report: str) -> tuple[dict[str, str], str]:
    header, _, body = report.partition("\n---\n")
    fields: dict[str, str] = {}
    for token in header.split():
        if "=" in token:
            k, v = token.split("=", 1)
            fields[k] = v
    return fields, body


WAIT_PENDING_PREFIX = "[dsh] pending_task_ids="


def _split_wait_output(report: str) -> tuple[str, list[str]]:
    lines = report.splitlines()
    if not lines or not lines[-1].startswith(WAIT_PENDING_PREFIX):
        raise AssertionError(f"dsh_wait 输出末行缺少 pending_task_ids: {report!r}")
    raw_pending = lines[-1][len(WAIT_PENDING_PREFIX):]
    try:
        pending = json.loads(raw_pending)
    except json.JSONDecodeError as exc:
        raise AssertionError(f"dsh_wait pending_task_ids 不是合法 JSON: {lines[-1]!r}") from exc
    if not isinstance(pending, list) or not all(isinstance(item, str) for item in pending):
        raise AssertionError(f"dsh_wait pending_task_ids 应为字符串列表: {pending!r}")
    return "\n".join(lines[:-1]), pending


def _parse_wait_blocks(report: str) -> tuple[list[str], list[str]]:
    rest, pending = _split_wait_output(report)
    blocks = [
        part.rstrip("\n")
        for part in re.split(r"(?m)(?=^\[dsh\] task_id=)", rest)
        if part.strip()
    ]
    return blocks, pending


class McpServerTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp_dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp_dir.cleanup)
        self.tmp_path = Path(self.tmp_dir.name)
        self.mock_dsh = self.tmp_path / "mock_sdk_dsh.py"
        self.mock_dsh.write_text(MOCK_SDK_DSH_CODE, encoding="utf-8")
        self.log_dir = self.tmp_path / "logs"
        self.state_file = self.tmp_path / "mock_state.json"

    def _new_client(
        self,
        extra_env: dict[str, str] | None = None,
        dsh_bin: str | None = None,
        extra_args: list[str] | None = None,
    ) -> _McpClient:
        env = {"MOCK_DSH_STATE_FILE": str(self.state_file)}
        if extra_env:
            env.update(extra_env)
        client = _McpClient(
            dsh_bin=dsh_bin if dsh_bin is not None else str(self.mock_dsh),
            log_dir=self.log_dir,
            extra_env=env,
            extra_args=extra_args,
        )
        init = client.request("initialize", {"protocolVersion": "2025-03-26", "capabilities": {}})
        self.assertEqual(init["result"]["protocolVersion"], "2025-03-26")
        self.assertEqual(init["result"]["serverInfo"]["name"], "dsh-subagent")
        client.notify("notifications/initialized")
        return client

    def test_model_catalog_and_invalid_combinations(self) -> None:
        client = self._new_client()
        self.addCleanup(client.close)
        raw, failed = client.call_tool("dsh_models", {})
        self.assertFalse(failed, raw)
        self.assertNotIn("apiKeyEnv", raw)
        self.assertNotIn("baseURL", raw)
        catalog = json.loads(raw)
        self.assertEqual(len(catalog["models"]), 4)
        self.assertEqual(catalog["default"], {"provider": "opencode-go", "model": "deepseek-v4.1-flash"})
        for item in catalog["models"]:
            deepseek = item["model"].startswith("deepseek")
            self.assertEqual(item["reasoning_efforts"], ["low", "max"] if deepseek else ["low", "medium", "high"])
        for name in ("dsh_run", "dsh_spawn"):
            for opts in (
                {"reasoning_effort": "high"},
                {"model": "deepseek-v4.1-flash-1214", "reasoning_effort": "high"},
                {"model": "kimi-k3.2-flash", "reasoning_effort": "max"},
                {"provider": "opencode-go", "model": "kimi-k3.2-flash"},
                {"provider": "open-design"}, {"model": "unknown"},
                {"provider": ""}, {"model": "   "}, {"reasoning_effort": ""},
            ):
                resp = client.request("tools/call", {"name": name, "arguments": {"task": "X", **opts}})
                self.assertEqual(resp["error"]["code"], -32602, resp)
        # why: OpenAI strict-mode 会显式传 null 给所有可选字段，验证 provider/model/reasoning_effort 为 null 时按未传放行。
        for opts in (
            {"provider": None},
            {"model": None},
            {"reasoning_effort": None},
            {"provider": None, "model": None, "reasoning_effort": None},
        ):
            rep, failed = client.call_tool("dsh_run", {"task": "INSPECT_INIT", "mode": "read-only", **opts})
            self.assertFalse(failed, rep)
            params = json.loads(_parse_header(rep)[1])["params"]
            self.assertEqual(params["provider"], "opencode-go")
            self.assertEqual(params["model"], "deepseek-v4.1-flash")
        self.assertTrue(self.state_file.exists())

    def test_low_only_catalog_controls_schema_patch_and_dispatch(self) -> None:
        path = self.tmp_path / "custom.json"
        spec = {"contextWindow": 8000, "maxTokens": 500, "input": ["text"], "reasoningEfforts": ["low"]}
        config = {"default": {"provider": "custom", "model": "new"},
                  "providers": {"custom": {"apiKeyEnv": "CUSTOM_KEY", "models": {"new": spec}}}}
        path.write_text(json.dumps(config), encoding="utf-8")
        client = self._new_client(extra_env={"DSH_MODELS_CONFIG": str(path)})
        self.addCleanup(client.close)
        for tool in client.request("tools/list")["result"]["tools"][:2]:
            props = tool["inputSchema"]["properties"]
            self.assertEqual(props["reasoning_effort"]["enum"], ["low"])
            self.assertEqual(props["model"]["enum"], ["new"])
            for effort in ("medium", "high", "max", "LOW"):
                resp = client.request("tools/call", {"name": tool["name"],
                                      "arguments": {"task": "X", "reasoning_effort": effort}})
                self.assertEqual(resp["error"]["code"], -32602)
        report, failed = client.call_tool("dsh_run", {"task": "INSPECT_INIT", "mode": "read-only"})
        self.assertFalse(failed, report)
        payload = json.loads(_parse_header(report)[1])
        self.assertEqual(payload["params"]["model"], "new")
        self.assertEqual(payload["params"]["reasoningEffort"], "low")
        patch = Path(next(arg for arg in payload["argv"] if arg.endswith("models.yml")))
        models = json.loads(patch.read_text("utf-8"))[-1]["config"]["providers"]["custom"]["models"]
        self.assertEqual(models[0]["reasoningEfforts"], {"low": "low"})
        spec["defaultEffort"] = "high"
        path.write_text(json.dumps(config), encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "defaultEffort"):
            mcp_server.ModelCatalog(path)

    def test_explicit_model_and_resume_across_restart(self) -> None:
        client = self._new_client()
        args = {"task": "INSPECT_INIT", "mode": "read-only"}
        try:
            for model, effort in (("kimi-k3.2-flash-eco", "low"), ("kimi-k3.2-flash", "high")):
                report, failed = client.call_tool("dsh_run", dict(args, provider="open-design", model=model))
                self.assertFalse(failed, report)
                meta, body = _parse_header(report)
                params = json.loads(body)["params"]
                self.assertEqual((params["provider"], params["model"], params["reasoningEffort"]),
                                 ("open-design", model, effort))
        finally:
            client.close()
        client = self._new_client()
        self.addCleanup(client.close)
        args["session_id"] = meta["session_id"]
        for opts in ({"provider": "opencode-go"}, {"reasoning_effort": "max"}):
            _, failed = client.call_tool("dsh_spawn", dict(args, **opts))
            self.assertTrue(failed)
        for opts, effort in (({}, "high"), ({"reasoning_effort": "medium"}, "medium")):
            report, failed = client.call_tool("dsh_run", dict(args, **opts))
            self.assertFalse(failed, report)
            meta, body = _parse_header(report)
            self.assertEqual(meta["model"], "kimi-k3.2-flash")
            self.assertEqual(json.loads(body)["params"]["reasoningEffort"], effort)

    def test_codex_isolated_startup(self) -> None:
        result = subprocess.run(
            [sys.executable, "-I", "-B", str(MCP_SERVER), "--help"],
            cwd=self.tmp_path, capture_output=True, timeout=15,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn(b"--dsh-bin", result.stdout)

    def test_handshake_tools_and_unknown_method(self) -> None:
        client = self._new_client()
        try:
            self.assertEqual(client.request("ping")["result"], {})
            tools_resp = client.request("tools/list")
            names = [t["name"] for t in tools_resp["result"]["tools"]]
            self.assertEqual(
                names,
                ["dsh_run", "dsh_spawn", "dsh_wait", "dsh_approve", "dsh_answer", "dsh_manage", "dsh_changes", "dsh_models"],
            )
            unk = client.request("nonexistent/method")
            self.assertEqual(unk["error"]["code"], -32601)
        finally:
            self.assertEqual(client.close(), 0)

    def test_workspace_delta_preserves_existing_edits(self) -> None:
        subprocess.run(["git", "init", "-q"], cwd=self.tmp_path, check=True)
        probe = self.tmp_path / "probe.txt"
        probe.write_text("existing\n", encoding="utf-8")
        (self.tmp_path / ".gitignore").write_text("ignored.txt\n", encoding="utf-8")
        for mode in ("minimal", "ptc"):
            before = mcp_server._workspace_state(self.tmp_path)
            with probe.open("a", encoding="utf-8") as stream:
                stream.write(mode + "\n")
            (self.tmp_path / "ignored.txt").write_text(mode, encoding="utf-8")
            after = mcp_server._workspace_state(self.tmp_path)
            changes = mcp_server._workspace_delta(before, after)
            self.assertEqual([r["path"] for r in changes], ["probe.txt"])
            self.assertEqual(changes[0]["added"], 1)
            self.assertEqual(changes[0]["removed"], 0)
            self.assertIn("+" + mode, changes[0]["diff"])

    def test_workspace_delta_batches_git_reads_and_preserves_fallback(self) -> None:
        root = self.tmp_path / "repo"
        root.mkdir()
        subprocess.run(["git", "init", "-q"], cwd=root, check=True)
        original = {
            "empty.txt": b"",
            "a space 中文.txt": b"old\nline\n",
            "binary.bin": b"a\0b",
            "large.txt": b"x" * (mcp_server.MAX_DIFF_BYTES_PER_TASK + 1),
            "last.txt": b"no final newline",
            "excluded.txt": b"old",
        }
        for name, data in original.items():
            (root / name).write_bytes(data)
        subprocess.run(["git", "-c", "core.autocrlf=false", "add", "."], cwd=root, check=True)
        subprocess.run(
            ["git", "-c", "user.name=Test", "-c", "user.email=test@example.invalid",
             "-c", "commit.gpgsign=false", "commit", "-qm", "base"],
            cwd=root, check=True,
        )
        # 排序后这些未变化的文件夹在变更路径之间，不应把一次批量读取拆成多次。
        for i in range(mcp_server.GIT_BLOB_BATCH_SIZE):
            (root / f"dirty{i}.txt").write_bytes(b"existing")
        before = mcp_server._workspace_state(root)
        for name in original:
            (root / name).write_bytes(b"new\n")
        (root / "new empty.txt").write_bytes(b"")
        after = mcp_server._workspace_state(root)
        excluded = {"excluded.txt"}
        with patch.object(subprocess, "check_output", wraps=subprocess.check_output) as git:
            changes = mcp_server._workspace_delta(before, after, exclude_paths=excluded)
        self.assertEqual([c.args[0][2] for c in git.call_args_list], ["--batch-check", "--batch"])
        self.assertNotIn(b"excluded.txt", git.call_args_list[0].kwargs["input"])
        by_path = {c["path"]: c for c in changes}
        self.assertEqual(by_path["empty.txt"]["action"], "modified")
        self.assertEqual(by_path["new empty.txt"]["action"], "added")
        self.assertEqual(by_path["a space 中文.txt"]["removed"], 2)
        self.assertNotIn("diff", by_path["binary.bin"])
        self.assertNotIn("diff", by_path["large.txt"])
        with patch.object(mcp_server, "_git_batch_blobs", side_effect=OSError("unavailable")):
            self.assertEqual(mcp_server._workspace_delta(before, after, exclude_paths=excluded), changes)

    def test_workspace_baselines_batch_boundaries_and_special_paths(self) -> None:
        root = self.tmp_path
        before = mcp_server.WorkspaceState(root, "abc", {"dirty": (0, 3, b"old")})
        paths = [f"new{i}" for i in range(mcp_server.GIT_BLOB_BATCH_SIZE + 2)]
        paths.extend(["dirty", "line\nbreak"])
        with (
            patch.object(
                mcp_server, "_git_batch_blobs", side_effect=lambda _, rev, ps: dict.fromkeys(ps, (False, b""))
            ) as batch,
            patch.object(mcp_server, "_git_show_blob", return_value=(True, b"special")) as single,
        ):
            items = list(mcp_server._workspace_baselines(before, paths))
        self.assertEqual(batch.call_count, 2)
        single.assert_called_once_with(root, "abc", "line\nbreak")
        self.assertEqual(items[:-2], [(p, False, b"") for p in paths[:-2]])
        self.assertEqual(items[-2:], [("dirty", True, b"old"), ("line\nbreak", True, b"special")])

    def test_agent_modes_and_session_binding(self) -> None:
        client = self._new_client()
        try:
            for tool in client.request("tools/list")["result"]["tools"][:2]:
                schema = tool["inputSchema"]["properties"]["agent_mode"]
                self.assertEqual(schema["enum"], ["minimal", "standard", "ptc"])
            for role, expected in (("recon", "minimal"), ("verify", "minimal"), ("implement", "minimal")):
                report, err = client.call_tool("dsh_run", {"task": "CHECK", "role": role})
                self.assertFalse(err, report)
                self.assertEqual(_parse_header(report)[0]["agent_mode"], expected)
            report, err = client.call_tool("dsh_run", {
                "task": "INSPECT_INIT", "agent_mode": "ptc", "mode": "read-only",
            })
            self.assertFalse(err, report)
            meta, body = _parse_header(report)
            self.assertTrue(any(p.endswith("ptc.yml") for p in json.loads(body)["argv"]))
            args = {"task": "CHECK", "session_id": meta["session_id"]}
            msg, err = client.call_tool("dsh_run", dict(args, session_id="session-legacy"))
            self.assertTrue(err, msg)
            self.assertIn("agent_mode", msg)
            for bad in ("minimal", "standard"):
                msg, err = client.call_tool("dsh_spawn", dict(args, agent_mode=bad))
                self.assertTrue(err, msg)
                self.assertIn("agent_mode", msg)
            report, err = client.call_tool("dsh_spawn", args)
            self.assertFalse(err, report)
            self.assertEqual(_parse_header(report)[0]["agent_mode"], "ptc")
        finally:
            self.assertEqual(client.close(), 0)

    def test_graceful_degradation_when_dsh_missing(self) -> None:
        # 使用 PATH 为空且传入不存在的 dsh 路径，验证 initialize/tools/list 仍正常
        client = self._new_client(extra_env={"PATH": ""}, dsh_bin="")
        try:
            tools_resp = client.request("tools/list")
            self.assertEqual(len(tools_resp["result"]["tools"]), 8)
            text, is_error = client.call_tool("dsh_run", {"task": "hello"})
            self.assertTrue(is_error)
            self.assertIn("dsh", text)
        finally:
            self.assertEqual(client.close(), 0)

    def test_run_strips_thinking_and_tool_blobs_and_records_logs(self) -> None:
        client = self._new_client()
        try:
            report, is_err = client.call_tool(
                "dsh_run",
                {"task": "INSPECT_INIT", "mode": "read-only"},
            )
            self.assertFalse(is_err)
            self.assertNotIn("INTERNAL_COT_", report)
            self.assertNotIn("BIG_TOOL_BLOB_", report)

            meta, body = _parse_header(report)
            self.assertEqual(meta["status"], "completed")
            self.assertEqual(meta["mode"], "read-only")
            self.assertEqual(meta["steps"], "1")
            self.assertEqual(meta["tool_calls"], "1")
            self.assertEqual(meta["tokens"], "777")

            payload = json.loads(body)
            self.assertEqual(payload["params"]["provider"], "opencode-go")
            self.assertEqual(payload["params"]["model"], "deepseek-v4.1-flash")
            self.assertEqual(payload["params"]["reasoningEffort"], "low")
            self.assertTrue(payload["params"]["approvalRequests"])
            self.assertTrue(payload["params"]["capabilities"]["userQuestions"])
            self.assertEqual(payload["DSH_PERMISSION_MODE"], "read-only")
            self.assertEqual(payload["DSH_SUBAGENT_ACTIVE"], "1")
            self.assertIn("sdk-preset", payload["argv"])
            self.assertEqual(meta["agent_mode"], "minimal")
            self.assertTrue(any(p.endswith("minimal.yml") for p in payload["argv"]))
            self.assertTrue(any(p.endswith("models.yml") for p in payload["argv"]))
            self.assertTrue(any(p.endswith("sdk_subagent.yml") for p in payload["argv"]))

            log_file = Path(meta["log"])
            self.assertTrue(log_file.exists())
            raw_log = log_file.read_text(encoding="utf-8")
            self.assertIn("INTERNAL_COT_", raw_log)
            self.assertIn("BIG_TOOL_BLOB_", raw_log)
        finally:
            self.assertEqual(client.close(), 0)

    def test_interactive_approval_allow_and_reject(self) -> None:
        client = self._new_client()
        try:
            report, is_err = client.call_tool("dsh_run", {"task": "TRIGGER_APPROVAL"})
            self.assertFalse(is_err)
            meta, body = _parse_header(report)
            self.assertEqual(meta["status"], "needs_approval")
            self.assertIn("pwsh", body)
            self.assertIn("call_bash_1", body)
            self.assertIn("echo hi", body)

            # 提取 request_id
            req_id = next(
                line.split('"request_id": "')[1].split('"')[0]
                for line in body.splitlines()
                if '"request_id":' in line
            )
            resumed, err2 = client.call_tool(
                "dsh_approve",
                {"task_id": meta["task_id"], "request_id": req_id, "decision": "allow", "wait": True},
            )
            self.assertFalse(err2)
            meta2, body2 = _parse_header(resumed)
            self.assertEqual(meta2["status"], "completed")
            self.assertEqual(body2.strip(), "APPROVAL_OUTCOME:allowed-once")
            self.assertNotIn("SECRET_THINKING_", resumed)

            # 热复用同一会话测试 reject 分支：新回合分配新 task_id，旧 ID 保留历史结果
            report2, _ = client.call_tool(
                "dsh_run",
                {"task": "TRIGGER_APPROVAL", "session_id": meta["session_id"]},
            )
            meta3, body3 = _parse_header(report2)
            self.assertEqual(meta3["session_id"], meta["session_id"])
            self.assertNotEqual(meta3["task_id"], meta["task_id"])
            old_status, err_old = client.call_tool(
                "dsh_manage",
                {"action": "status", "task_id": meta["task_id"]},
            )
            self.assertFalse(err_old, old_status)
            old_meta, old_body = _parse_header(old_status)
            self.assertEqual(old_meta["task_id"], meta["task_id"])
            self.assertEqual(old_meta["status"], "completed")
            self.assertEqual(old_body.strip(), "APPROVAL_OUTCOME:allowed-once")
            req_id2 = next(
                line.split('"request_id": "')[1].split('"')[0]
                for line in body3.splitlines()
                if '"request_id":' in line
            )
            resumed2, _ = client.call_tool(
                "dsh_approve",
                {"task_id": meta3["task_id"], "request_id": req_id2, "decision": "reject", "wait": True},
            )
            meta4, body4 = _parse_header(resumed2)
            self.assertEqual(meta4["status"], "completed")
            self.assertEqual(body4.strip(), "APPROVAL_OUTCOME:rejected")
        finally:
            self.assertEqual(client.close(), 0)

    def test_interactive_user_question_answer(self) -> None:
        client = self._new_client()
        try:
            report, is_err = client.call_tool("dsh_run", {"task": "TRIGGER_QUESTION"})
            self.assertFalse(is_err)
            meta, body = _parse_header(report)
            self.assertEqual(meta["status"], "needs_input")
            self.assertIn("uq-99", body)
            self.assertIn("Choose mode", body)

            resumed, err2 = client.call_tool(
                "dsh_answer",
                {
                    "task_id": meta["task_id"],
                    "request_id": "uq-99",
                    "answers": [{"id": "q1", "selected": ["A"]}],
                    "wait": True,
                },
            )
            self.assertFalse(err2)
            meta2, body2 = _parse_header(resumed)
            self.assertEqual(meta2["status"], "completed")
            self.assertEqual(body2.strip(), 'ANSWER:{"answers": [{"id": "q1", "selected": ["A"]}]}')
        finally:
            self.assertEqual(client.close(), 0)

    def test_spawn_wait_manage_warm_reuse_and_cold_resume(self) -> None:
        client = self._new_client()
        try:
            r1, err1 = client.call_tool("dsh_spawn", {"task": "SLOW:0.2", "label": "worker1"})
            self.assertFalse(err1, r1)
            r2, err2 = client.call_tool("dsh_spawn", {"task": "FAST_JOB", "label": "worker2", "mode": "read-only"})
            self.assertFalse(err2, r2)
            m1, _ = _parse_header(r1)
            m2, _ = _parse_header(r2)
            self.assertEqual(m1["status"], "running")
            self.assertEqual(m2["status"], "running")

            listed, _ = client.call_tool("dsh_manage", {"action": "list"})
            self.assertEqual(len(json.loads(listed)), 2)

            waited_all, err_w = client.call_tool(
                "dsh_wait",
                {"task_ids": [m1["task_id"], m2["task_id"]], "wait_all": True, "timeout_sec": 30},
            )
            self.assertFalse(err_w)
            waited_blocks, waited_pending = _parse_wait_blocks(waited_all)
            self.assertEqual(waited_pending, [])
            self.assertEqual(len(waited_blocks), 2)
            self.assertIn("ECHO(fresh):SLOW:0.2", waited_all)
            self.assertIn("ECHO(fresh):FAST_JOB", waited_all)

            # 热复用同一 session_id（不触发 session/resume）：每轮分配新 task_id，旧 ID 保留历史结果
            warm, _ = client.call_tool(
                "dsh_run",
                {"task": "FOLLOWUP_WARM", "session_id": m2["session_id"]},
            )
            m_warm, b_warm = _parse_header(warm)
            self.assertEqual(m_warm["status"], "completed")
            self.assertEqual(m_warm["session_id"], m2["session_id"])
            self.assertNotEqual(m_warm["task_id"], m2["task_id"])
            self.assertEqual(b_warm.strip(), "ECHO(fresh):FOLLOWUP_WARM|HIST=FAST_JOB,FOLLOWUP_WARM")
            old_m2_status, err_old_m2 = client.call_tool(
                "dsh_manage",
                {"action": "status", "task_id": m2["task_id"]},
            )
            self.assertFalse(err_old_m2, old_m2_status)
            old_m2_meta, _ = _parse_header(old_m2_status)
            self.assertEqual(old_m2_meta["task_id"], m2["task_id"])
            self.assertEqual(old_m2_meta["status"], "completed")
            self.assertEqual(old_m2_status, waited_blocks[1])

            # 测试 cancel
            r3, _ = client.call_tool("dsh_spawn", {"task": "SLOW:5.0"})
            m3, _ = _parse_header(r3)
            cancelled, _ = client.call_tool("dsh_manage", {"action": "cancel", "task_id": m3["task_id"]})
            mc, _ = _parse_header(cancelled)
            self.assertEqual(mc["status"], "cancelled")
        finally:
            self.assertEqual(client.close(), 0)

        # 新起一个 MCP server 实例，验证冷启动 session/resume
        client2 = self._new_client()
        try:
            cold, err_cold = client2.call_tool(
                "dsh_run",
                {"task": "COLD_CONTINUE", "session_id": m2["session_id"]},
            )
            self.assertFalse(err_cold)
            m_cold, b_cold = _parse_header(cold)
            self.assertEqual(m_cold["status"], "completed")
            self.assertEqual(m_cold["mode"], "danger-full-access")
            self.assertEqual(m_cold["session_id"], m2["session_id"])
            self.assertNotEqual(m_cold["task_id"], m_warm["task_id"])
            self.assertEqual(b_cold.strip(), "ECHO(resumed):COLD_CONTINUE|HIST=FOLLOWUP_WARM,COLD_CONTINUE")
        finally:
            self.assertEqual(client2.close(), 0)

    def test_resolve_dsh_from_path(self) -> None:
        with patch.object(mcp_server.shutil, "which", return_value="dsh.cmd"):
            self.assertEqual(mcp_server.resolve_dsh_argv(), ["dsh.cmd"])

    def test_resume_applies_permissions_and_directories(self) -> None:
        client = self._new_client()
        session: dict[str, str] = {}

        def inspect(**options: Any) -> tuple[dict[str, str], dict[str, Any]]:
            report, error = client.call_tool("dsh_run", {"task": "INSPECT_INIT", **session, **options})
            self.assertFalse(error, report)
            meta, body = _parse_header(report)
            self.assertEqual(meta["status"], "completed")
            self.assertEqual(meta["session_id"], session.setdefault("session_id", meta["session_id"]))
            return meta, json.loads(body)

        try:
            writable, init = inspect(mode="workspace-write")
            self.assertEqual(init["DSH_PERMISSION_MODE"], "workspace-write")
            readonly, init = inspect(mode="read-only")
            self.assertEqual(init["DSH_PERMISSION_MODE"], "read-only")
            readonly_payload = init
            self.assertNotEqual(readonly["task_id"], writable["task_id"])
            warm, init = inspect()
            self.assertEqual(init["DSH_PERMISSION_MODE"], "read-only")
            self.assertEqual(warm["session_id"], readonly["session_id"])
            self.assertNotEqual(warm["task_id"], readonly["task_id"])
            readonly_status, err_readonly = client.call_tool(
                "dsh_manage",
                {"action": "status", "task_id": readonly["task_id"]},
            )
            self.assertFalse(err_readonly, readonly_status)
            readonly_old_meta, readonly_old_body = _parse_header(readonly_status)
            self.assertEqual(readonly_old_meta["task_id"], readonly["task_id"])
            self.assertEqual(readonly_old_meta["status"], "completed")
            self.assertEqual(json.loads(readonly_old_body), readonly_payload)
            report, error = client.call_tool("dsh_run", {"task": "CHECK", **session})
            self.assertFalse(error, report)
            self.assertIn("ECHO(resumed):CHECK|HIST=INSPECT_INIT,INSPECT_INIT,INSPECT_INIT,CHECK", report)
            _, init = inspect(cwd=str(self.tmp_path))
            self.assertEqual(Path(init["params"]["cwd"]), self.tmp_path.resolve())
            _, init = inspect(mode="workspace-write")
            self.assertEqual(init["DSH_PERMISSION_MODE"], "workspace-write")
            self.assertEqual(Path(init["params"]["cwd"]), self.tmp_path.resolve())
            baseline = init["argv"]
            _, init = inspect(add_dirs=[str(REPO_ROOT)])
            self.assertEqual(init["argv"].count("--patch"), baseline.count("--patch") + 1)
            _, init = inspect(add_dirs=[])
            self.assertEqual(init["argv"], baseline)
        finally:
            self.assertEqual(client.close(), 0)

    def test_wait_after_warm_worker_eviction(self) -> None:
        client = self._new_client()
        ids: list[str] = []
        blocks: list[str] = []
        try:
            # 并发 spawn MAX_WARM_WORKERS + 2 个只读任务，强制拉起多个独立进程以触发温进程上限淘汰
            total = mcp_server.MAX_WARM_WORKERS + 2
            for i in range(total):
                spawned, err = client.call_tool("dsh_spawn", {"task": "SLOW:1.5", "mode": "read-only"})
                self.assertFalse(err, spawned)
                meta, _ = _parse_header(spawned)
                ids.append(meta["task_id"])
            waited, err = client.call_tool("dsh_wait", {"task_ids": ids, "wait_all": True, "timeout_sec": 30})
            self.assertFalse(err, waited)
            blocks, pending = _parse_wait_blocks(waited)
            self.assertEqual(len(blocks), total)
            self.assertEqual(pending, [])

            # 触发一次新任务（不同 effort 以触发 _launch 中的 _prune_idle_locked 淘汰最早的温进程）
            extra, err = client.call_tool(
                "dsh_run", {"task": "TRIGGER_PRUNE", "mode": "read-only", "reasoning_effort": "max"}
            )
            self.assertFalse(err, extra)

            active, _ = client.call_tool("dsh_manage", {"action": "list"})
            self.assertNotIn(ids[0], [item["task_id"] for item in json.loads(active)])
            results, err = client.call_tool("dsh_wait", {"task_ids": ids, "wait_all": True})
            self.assertFalse(err, results)
            result_blocks, pending = _parse_wait_blocks(results)
            self.assertEqual(pending, [])
            self.assertEqual(result_blocks, blocks)
            short, _ = client.call_tool("dsh_wait", {"task_ids": ids[:1], "max_final_chars": 4})
            short_blocks, short_pending = _parse_wait_blocks(short)
            self.assertEqual(short_pending, [])
            self.assertEqual(len(short_blocks), 1)
            self.assertIn("ECHO\n\n[truncated:", short_blocks[0])
            status, err = client.call_tool("dsh_manage", {"action": "status", "task_id": ids[0]})
            self.assertFalse(err, status)
            self.assertEqual(status, blocks[0])
            first, _ = _parse_header(status)
            resumed, err = client.call_tool("dsh_run", {"session_id": first["session_id"], "task": "NEXT"})
            self.assertFalse(err, resumed)
            self.assertIn("mode=read-only", resumed)
            self.assertIn("ECHO(resumed):NEXT|HIST=SLOW:1.5,NEXT", resumed)
        finally:
            self.assertEqual(client.close(), 0)

    def test_wait_all_early_return_on_interrupt_with_pending_and_timing(self) -> None:
        client = self._new_client()
        try:
            approval_report, err = client.call_tool("dsh_spawn", {"task": "TRIGGER_APPROVAL"})
            self.assertFalse(err, approval_report)
            approval_meta, _ = _parse_header(approval_report)

            slow_report, err = client.call_tool("dsh_spawn", {"task": "SLOW:5", "mode": "read-only"})
            self.assertFalse(err, slow_report)
            slow_meta, _ = _parse_header(slow_report)
            self.assertEqual(slow_meta["status"], "running")
            self.assertNotEqual(approval_meta["task_id"], slow_meta["task_id"])

            started = time.monotonic()
            waited, err = client.call_tool(
                "dsh_wait",
                {
                    "task_ids": [approval_meta["task_id"], slow_meta["task_id"]],
                    "wait_all": True,
                    "timeout_sec": 30,
                },
            )
            wait_elapsed = time.monotonic() - started
            self.assertFalse(err, waited)
            self.assertLess(wait_elapsed, 3.0)

            blocks, pending = _parse_wait_blocks(waited)
            self.assertEqual(pending, [slow_meta["task_id"]])
            self.assertEqual(len(blocks), 2)
            by_id: dict[str, tuple[dict[str, str], str]] = {}
            for block in blocks:
                meta, body = _parse_header(block)
                by_id[meta["task_id"]] = (meta, body)
                self.assertIn("elapsed_sec", meta)
                self.assertIn("last_event_age_sec", meta)
                self.assertGreaterEqual(int(meta["elapsed_sec"]), 0)
                self.assertGreaterEqual(int(meta["last_event_age_sec"]), 0)
            self.assertEqual(by_id[approval_meta["task_id"]][0]["status"], "needs_approval")
            self.assertEqual(by_id[slow_meta["task_id"]][0]["status"], "running")
            self.assertNotIn(approval_meta["task_id"], pending)

            listed, err = client.call_tool("dsh_manage", {"action": "list"})
            self.assertFalse(err, listed)
            for item in json.loads(listed):
                self.assertIn("elapsed_sec", item)
                self.assertIn("last_event_age_sec", item)
                self.assertGreaterEqual(int(item["elapsed_sec"]), 0)
                self.assertGreaterEqual(int(item["last_event_age_sec"]), 0)

            for task_id in (slow_meta["task_id"], approval_meta["task_id"]):
                client.call_tool("dsh_manage", {"action": "cancel", "task_id": task_id})
        finally:
            self.assertEqual(client.close(), 0)

    def test_cancel_notification_run_vs_wait(self) -> None:
        client = self._new_client()

        def dispatch(name: str, **args: Any) -> int:
            client._id += 1
            frame = {"jsonrpc": "2.0", "id": client._id, "method": "tools/call",
                     "params": {"name": name, "arguments": args}}
            assert client.proc.stdin
            client.proc.stdin.write((json.dumps(frame) + "\n").encode())
            client.proc.stdin.flush()
            return client._id

        try:
            req = dispatch("dsh_run", task="SLOW:2")
            deadline = time.monotonic() + 3
            while True:
                items = json.loads(client.call_tool("dsh_manage", {"action": "list"})[0])
                if items:
                    break
                self.assertLess(time.monotonic(), deadline)
                time.sleep(0.02)
            tid = items[0]["task_id"]
            client.notify("notifications/cancelled", {"requestId": req})
            report, err = client.call_tool("dsh_wait", {"task_ids": [tid]})
            self.assertFalse(err, report)
            self.assertIn("status=cancelled", report)

            report, _ = client.call_tool("dsh_spawn", {"task": "SLOW:0.5"})
            tid = _parse_header(report)[0]["task_id"]
            req = dispatch("dsh_wait", task_ids=[tid])
            time.sleep(0.1)
            client.notify("notifications/cancelled", {"requestId": req})
            report, err = client.call_tool("dsh_wait", {"task_ids": [tid]})
            self.assertFalse(err, report)
            self.assertIn("status=completed", report)
            self.assertIn("ECHO(fresh):SLOW:0.5", report)
        finally:
            self.assertEqual(client.close(), 0)

    def test_periodic_cleanup_preserves_interactive_task(self) -> None:
        with patch.object(mcp_server, "CLEANUP_INTERVAL_SEC", 0.05):
            manager = mcp_server.DshSubagentManager(
                repo_root=REPO_ROOT, log_dir=self.log_dir, dsh_bin=str(self.mock_dsh), idle_ttl=0.1,
            )
            try:
                question = manager.start_task(task="TRIGGER_QUESTION")
                finished = manager.start_task(task="FAST", mode="read-only")
                self.assertEqual(manager.wait_tasks([finished], timeout_sec=3)[0].status, "completed")
                deadline = time.monotonic() + 3
                while any(item["task_id"] == finished for item in manager.list_tasks()):
                    self.assertLess(time.monotonic(), deadline)
                    time.sleep(0.05)
                self.assertEqual(manager.get_task(finished).status, "completed")
                self.assertEqual(manager.get_worker(question).status, "needs_input")
            finally:
                manager.shutdown_all()
            self.assertFalse(manager._cleaner.is_alive())

    def test_single_writer_mutex_allows_parallel_readonly_only(self) -> None:
        client = self._new_client()
        try:
            # 1) 启动一个写任务（默认 workspace-write）
            w1, err_w1 = client.call_tool("dsh_spawn", {"task": "SLOW:1.5", "label": "writer1"})
            self.assertFalse(err_w1, w1)
            m_w1, _ = _parse_header(w1)

            # 2) 写任务运行中，再派发写任务（dsh_spawn 与 dsh_run）必须被单写互斥锁拒绝
            w2, err_w2 = client.call_tool("dsh_spawn", {"task": "SECOND_WRITE", "mode": "workspace-write"})
            self.assertTrue(err_w2)
            self.assertIn("写锁", w2)

            w3, err_w3 = client.call_tool("dsh_run", {"task": "THIRD_WRITE", "mode": "danger-full-access"})
            self.assertTrue(err_w3)
            self.assertIn("写锁", w3)

            # 3) 同时派发多个 read-only 与 role=recon/verify（即使默认 danger-full-access）必须放行并发
            r1, err_r1 = client.call_tool("dsh_spawn", {"task": "RO_1", "mode": "read-only"})
            r2, err_r2 = client.call_tool("dsh_spawn", {"task": "RO_2", "role": "recon"})
            r3, err_r3 = client.call_tool("dsh_spawn", {"task": "RO_3", "role": "verify"})
            self.assertFalse(err_r1, r1)
            self.assertFalse(err_r2, r2)
            self.assertFalse(err_r3, r3)
            m_r1, _ = _parse_header(r1)
            m_r2, _ = _parse_header(r2)
            m_r3, _ = _parse_header(r3)
            self.assertEqual(m_r2["mode"], "danger-full-access")
            self.assertEqual(m_r3["mode"], "danger-full-access")

            # 4) 等待全部完成，写锁释放后新的写任务必须成功
            waited, err_wait = client.call_tool(
                "dsh_wait",
                {
                    "task_ids": [m_w1["task_id"], m_r1["task_id"], m_r2["task_id"], m_r3["task_id"]],
                    "wait_all": True,
                    "timeout_sec": 30,
                },
            )
            self.assertFalse(err_wait, waited)

            w4, err_w4 = client.call_tool("dsh_run", {"task": "AFTER_UNLOCK", "mode": "workspace-write"})
            self.assertFalse(err_w4, w4)
            self.assertIn("ECHO(fresh):AFTER_UNLOCK", w4)

            # 5) 写任务挂起在 needs_approval 时，写锁仍被占用；取消后释放
            apr, err_apr = client.call_tool("dsh_run", {"task": "TRIGGER_APPROVAL", "mode": "workspace-write"})
            self.assertFalse(err_apr, apr)
            m_apr, _ = _parse_header(apr)
            self.assertEqual(m_apr["status"], "needs_approval")

            blocked, err_blk = client.call_tool("dsh_spawn", {"task": "BLOCKED_BY_APPROVAL"})
            self.assertTrue(err_blk)
            self.assertIn("写锁", blocked)

            client.call_tool("dsh_manage", {"action": "cancel", "task_id": m_apr["task_id"]})
            w5, err_w5 = client.call_tool("dsh_run", {"task": "AFTER_CANCEL"})
            self.assertFalse(err_w5, w5)
            self.assertIn("ECHO(fresh):AFTER_CANCEL", w5)
        finally:
            self.assertEqual(client.close(), 0)

    def test_token_breakdown_telemetry_report_md_and_dsh_changes(self) -> None:
        client = self._new_client()
        try:
            report, err = client.call_tool("dsh_run", {"task": "RICH_TELEMETRY_AND_PATCH"})
            self.assertFalse(err, report)
            meta, body = _parse_header(report)
            self.assertEqual(meta["status"], "completed")
            self.assertEqual(meta["phase"], "completed")
            self.assertEqual(meta["steps"], "2")
            self.assertEqual(meta["tool_calls"], "6")
            self.assertEqual(meta["read"], "4")
            self.assertEqual(meta["write"], "2")
            self.assertEqual(meta["files_modified"], "2")
            self.assertEqual(meta["tokens"], "140800")
            self.assertEqual(meta["uncached_in"], "12000")
            self.assertEqual(meta["cache_read"], "128000")
            self.assertEqual(meta["out"], "800")
            self.assertEqual(meta["peak_ctx"], "90000")
            self.assertEqual(meta["compactions"], "1")
            self.assertIn("report", meta)
            self.assertIn("自然语言最终汇报", body)

            # 独立 .report.md 文件落盘且内容干净
            report_file = Path(meta["report"])
            self.assertTrue(report_file.exists())
            self.assertIn("自然语言最终汇报", report_file.read_text(encoding="utf-8"))

            # max_final_chars 截断应指向 .report.md
            short_status, err_s = client.call_tool(
                "dsh_wait", {"task_ids": [meta["task_id"]], "max_final_chars": 8}
            )
            self.assertFalse(err_s, short_status)
            self.assertIn(".report.md", short_status)

            # list 中应包含读写重复统计与 usage 细分
            listed, err_l = client.call_tool("dsh_manage", {"action": "list"})
            self.assertFalse(err_l, listed)
            items = json.loads(listed)
            self.assertEqual(len(items), 1)
            item = items[0]
            self.assertEqual(item["unique_files_read"], 2)
            self.assertEqual(item["duplicate_reads"], 2)
            self.assertEqual(item["files_modified"], 2)
            self.assertEqual(item["usage"]["cache_read_tokens"], 128000)
            self.assertEqual(item["usage"]["uncached_input_tokens"], 12000)
            self.assertEqual(item["usage"]["peak_context_tokens"], 90000)
            self.assertEqual(item["usage"]["compactions"], 1)
            self.assertEqual(item["usage"]["prunes"], 1)

            # dsh_changes summary：仅包含成功的 2 个文件，不含失败的 failed_file.gd
            summary_raw, err_c = client.call_tool(
                "dsh_changes", {"task_id": meta["task_id"], "detail": "summary"}
            )
            self.assertFalse(err_c, summary_raw)
            summary = json.loads(summary_raw)
            self.assertEqual(summary["file_count"], 2)
            self.assertTrue(summary["persistence_touched"])
            self.assertTrue(summary["public_api_touched"])
            by_path = {f["path"]: f for f in summary["files"]}
            self.assertIn("src/domain/state/potion_payload.gd", by_path)
            self.assertIn("src/domain/state/item_stack.gd", by_path)
            self.assertNotIn("src/domain/failed_file.gd", by_path)
            self.assertIn("PotionPayload", by_path["src/domain/state/potion_payload.gd"]["symbols_added"])
            self.assertIn("to_data", by_path["src/domain/state/potion_payload.gd"]["symbols_added"])
            self.assertIn("stack_key", by_path["src/domain/state/item_stack.gd"]["symbols_modified"])

            # dsh_changes diff 按符号精准过滤：只返回 stack_key，不含 _helper
            diff_raw, err_d = client.call_tool(
                "dsh_changes",
                {
                    "task_id": meta["task_id"],
                    "detail": "diff",
                    "path": "item_stack.gd",
                    "symbol": "stack_key",
                },
            )
            self.assertFalse(err_d, diff_raw)
            self.assertIn("potion_tag", diff_raw)
            self.assertNotIn("_helper", diff_raw)

            # 续跑同一会话归档旧任务后，旧 task_id 仍可查 dsh_changes
            next_rep, err_n = client.call_tool(
                "dsh_run", {"task": "FOLLOWUP", "session_id": meta["session_id"]}
            )
            self.assertFalse(err_n, next_rep)
            archived_summary_raw, err_as = client.call_tool(
                "dsh_changes", {"task_id": meta["task_id"], "detail": "summary"}
            )
            self.assertFalse(err_as, archived_summary_raw)
            self.assertEqual(json.loads(archived_summary_raw)["file_count"], 2)
        finally:
            self.assertEqual(client.close(), 0)

    def test_manage_poll_cooldown_blocks_high_frequency_polling(self) -> None:
        client = self._new_client(extra_args=["--poll-cooldown", "60"])
        try:
            r1, err1 = client.call_tool("dsh_spawn", {"task": "SLOW:2.0", "mode": "read-only"})
            self.assertFalse(err1, r1)
            tid = _parse_header(r1)[0]["task_id"]

            # 首次 list / status 放行
            first_list, err_l1 = client.call_tool("dsh_manage", {"action": "list"})
            self.assertFalse(err_l1, first_list)
            self.assertEqual(len(json.loads(first_list)), 1)

            # 冷却期内第二次 list 被拦截：stdio 模式引导宿主定时器与 status/trace，禁止推荐 timeout_sec=900 的 dsh_wait
            second_list, err_l2 = client.call_tool("dsh_manage", {"action": "list"})
            self.assertFalse(err_l2, second_list)
            self.assertIn("轮询冷却中", second_list)
            self.assertIn("[transport=stdio]", second_list)
            self.assertIn("宿主定时器", second_list)
            self.assertIn("dsh_manage(action='status')", second_list)
            self.assertIn("dsh_manage(action='trace')", second_list)
            self.assertNotIn("timeout_sec=900", second_list)
            self.assertNotIn("请直接调用阻塞式", second_list)

            # 首次 status 放行（running 文案同样为 stdio 指引），冷却期内第二次 status 被拦截
            first_st, _ = client.call_tool("dsh_manage", {"action": "status", "task_id": tid})
            self.assertIn(f"task_id={tid}", first_st)
            self.assertIn("[transport=stdio]", first_st)
            self.assertNotIn("请使用阻塞式 dsh_wait", first_st)
            second_st, _ = client.call_tool("dsh_manage", {"action": "status", "task_id": tid})
            self.assertIn("轮询冷却中", second_st)
            self.assertIn("[transport=stdio]", second_st)
            self.assertIn("宿主定时器", second_st)
            self.assertNotIn("timeout_sec=900", second_st)
            self.assertNotIn("请直接调用阻塞式", second_st)

            # metrics 与 cancel 永远不受冷却限制
            metrics_raw, err_m = client.call_tool("dsh_manage", {"action": "metrics"})
            self.assertFalse(err_m, metrics_raw)
            self.assertIn("write_lock", json.loads(metrics_raw))

            cancelled, err_c = client.call_tool("dsh_manage", {"action": "cancel", "task_id": tid})
            self.assertFalse(err_c, cancelled)
            self.assertIn("status=cancelled", cancelled)

            # 终态任务反复 status 永不触发冷却
            st_done_1, _ = client.call_tool("dsh_manage", {"action": "status", "task_id": tid})
            st_done_2, _ = client.call_tool("dsh_manage", {"action": "status", "task_id": tid})
            self.assertIn("status=cancelled", st_done_1)
            self.assertIn("status=cancelled", st_done_2)
        finally:
            self.assertEqual(client.close(), 0)

    def test_pool_separation_metrics_and_progress_notifications(self) -> None:
        client = self._new_client(extra_args=["--progress-interval", "0.1"])
        try:
            # 1) 测试 notifications/progress 心跳（带 progressToken 调用 dsh_run）
            client.notifications.clear()
            rep, err = client.call_tool(
                "dsh_run",
                {"task": "SLOW:0.45", "mode": "read-only"},
                meta={"progressToken": "prog-tok-1"},
            )
            self.assertFalse(err, rep)
            self.assertIn("status=completed", rep)
            prog_msgs = [
                n for n in client.notifications if n.get("method") == "notifications/progress"
            ]
            self.assertGreaterEqual(len(prog_msgs), 1)
            self.assertEqual(prog_msgs[0]["params"]["progressToken"], "prog-tok-1")
            self.assertIn("phase=", prog_msgs[0]["params"]["message"])

            # 2) 测试 wait 池阻塞期间，dispatch 池 (dsh_spawn) 与 control 池 (metrics) 仍能立刻响应
            slow_rep, _ = client.call_tool("dsh_spawn", {"task": "SLOW:1.5", "mode": "read-only"})
            slow_tid = _parse_header(slow_rep)[0]["task_id"]

            wait_req_id = client.send_request_async(
                "tools/call",
                {"name": "dsh_wait", "arguments": {"task_ids": [slow_tid], "wait_all": True, "timeout_sec": 180}},
            )
            time.sleep(0.05)

            # 并发发一个 dispatch (dsh_spawn) 和一个 control (dsh_manage metrics)
            spawn_req_id = client.send_request_async(
                "tools/call",
                {"name": "dsh_spawn", "arguments": {"task": "FAST_PARALLEL", "mode": "read-only"}},
            )
            metrics_req_id = client.send_request_async(
                "tools/call",
                {"name": "dsh_manage", "arguments": {"action": "metrics"}},
            )

            received_order: list[int] = []
            responses: dict[int, dict[str, Any]] = {}
            while len(responses) < 3:
                frame = client.read_frame()
                if "id" in frame:
                    rid = int(frame["id"])
                    received_order.append(rid)
                    responses[rid] = frame

            # metrics 和 spawn 应在长等待 wait_req_id 完成前先返回
            self.assertLess(received_order.index(metrics_req_id), received_order.index(wait_req_id))
            self.assertLess(received_order.index(spawn_req_id), received_order.index(wait_req_id))

            metrics = json.loads(responses[metrics_req_id]["result"]["content"][0]["text"])
            self.assertGreaterEqual(metrics["active_by_pool"]["wait"], 1)
            self.assertIn("max_queue_wait_ms", metrics)
            self.assertFalse(metrics["write_lock"]["locked"])
        finally:
            self.assertEqual(client.close(), 0)

    def test_role_presets_and_verbatim_default(self) -> None:
        client = self._new_client()
        try:
            # 不传 role 时任务原文一字不改
            raw_rep, err_raw = client.call_tool("dsh_run", {"task": "PLAIN_TASK", "mode": "read-only"})
            self.assertFalse(err_raw, raw_rep)
            _, raw_body = _parse_header(raw_rep)
            self.assertEqual(raw_body.strip(), "ECHO(fresh):PLAIN_TASK|HIST=PLAIN_TASK")

            # role=recon 默认 danger-full-access（免触发 Windows 沙箱 ACL）且附加英文思考与汇报要求
            rec_rep, err_rec = client.call_tool("dsh_run", {"task": "CHECK_API", "role": "recon"})
            self.assertFalse(err_rec, rec_rep)
            rec_meta, rec_body = _parse_header(rec_rep)
            self.assertEqual(rec_meta["mode"], "danger-full-access")
            self.assertIn("[Language & Reporting]", rec_body)
            self.assertIn("strictly in English", rec_body)
            self.assertIn("user-facing documentation", rec_body)
            self.assertIn("path:line", rec_body)

            # role=implement 与 role=verify 均默认 danger-full-access
            imp_rep, err_imp = client.call_tool("dsh_run", {"task": "IMPL_X", "role": "implement"})
            self.assertFalse(err_imp, imp_rep)
            imp_meta, imp_body = _parse_header(imp_rep)
            self.assertEqual(imp_meta["mode"], "danger-full-access")
            self.assertIn("strictly in English", imp_body)
            self.assertNotIn("tracked automatically", imp_body)
            self.assertNotIn("do not list raw file paths", imp_body)
            self.assertNotIn("restate implementation details", imp_body)
            self.assertIn(
                "Concisely summarize: (1) core changes and public API impact; "
                "(2) verification/test results; (3) remaining risks or blockers.",
                imp_body,
            )

            ver_rep, err_ver = client.call_tool("dsh_run", {"task": "RUN_TESTS", "role": "verify"})
            self.assertFalse(err_ver, ver_rep)
            ver_meta, ver_body = _parse_header(ver_rep)
            self.assertEqual(ver_meta["mode"], "danger-full-access")
            self.assertIn("strictly in English", ver_body)
            self.assertIn("pass/fail counts", ver_body)
        finally:
            self.assertEqual(client.close(), 0)

    def test_anti_recursion_guard(self) -> None:
        client = self._new_client(extra_env={"DSH_SUBAGENT_ACTIVE": "1"})
        try:
            text, is_err = client.call_tool("dsh_run", {"task": "anything"})
            self.assertTrue(is_err)
            self.assertIn("递归", text)
        finally:
            self.assertEqual(client.close(), 0)

    def test_idle_process_reuse_across_new_sessions(self) -> None:
        client = self._new_client()
        try:
            r1, err1 = client.call_tool("dsh_run", {"task": "INSPECT_INIT", "mode": "read-only"})
            self.assertFalse(err1, r1)
            m1, b1 = _parse_header(r1)
            pid1 = json.loads(b1)["pid"]

            # 全新 session_id + 相同配置应直接复用同一子进程 PID（零冷启动）
            r2, err2 = client.call_tool("dsh_run", {"task": "INSPECT_INIT", "mode": "read-only"})
            self.assertFalse(err2, r2)
            m2, b2 = _parse_header(r2)
            pid2 = json.loads(b2)["pid"]
            self.assertNotEqual(m1["session_id"], m2["session_id"])
            self.assertEqual(pid1, pid2)

            # 不同 reasoning_effort 不能复用该进程，必须启动新进程
            r3, err3 = client.call_tool(
                "dsh_run", {"task": "INSPECT_INIT", "mode": "read-only", "reasoning_effort": "max"}
            )
            self.assertFalse(err3, r3)
            _, b3 = _parse_header(r3)
            pid3 = json.loads(b3)["pid"]
            self.assertNotEqual(pid3, pid1)

            # 两个独立任务各自拥有独立且完整落盘的日志文件
            self.assertNotEqual(m1["log"], m2["log"])
            self.assertTrue(Path(m1["log"]).exists())
            self.assertTrue(Path(m2["log"]).exists())
            self.assertIn("INTERNAL_COT_", Path(m2["log"]).read_text(encoding="utf-8"))
        finally:
            self.assertEqual(client.close(), 0)

    def test_unwrap_dsh_cmd_wrapper(self) -> None:
        fake_root = self.tmp_path / "dsh_app"
        exe = fake_root / "DeepSeek Harness.exe"
        cli = fake_root / "resources" / "app.asar" / "dsh" / "node_modules" / "@deepseek-ai" / "dsh-desktop-host" / "lib" / "cli.js"
        cmd_file = fake_root / "resources" / "runtime" / "cli" / "bin" / "dsh.cmd"
        exe.parent.mkdir(parents=True, exist_ok=True)
        cli.parent.mkdir(parents=True, exist_ok=True)
        cmd_file.parent.mkdir(parents=True, exist_ok=True)
        exe.write_bytes(b"MZ")
        cli.write_text("// cli\n", encoding="utf-8")
        cmd_file.write_text(
            '@echo off\n'
            'set "ELECTRON_RUN_AS_NODE=1"\n'
            '"%~dp0..\\..\\..\\..\\DeepSeek Harness.exe" --expose-internals '
            '"%~dp0..\\..\\..\\app.asar\\dsh\\node_modules\\@deepseek-ai\\dsh-desktop-host\\lib\\cli.js" %*\n',
            encoding="utf-8",
        )
        unwrapped = mcp_server._unwrap_dsh_cmd(str(cmd_file))
        if os.name == "nt":
            self.assertIsNotNone(unwrapped)
            assert unwrapped is not None
            argv, extra_env = unwrapped
            self.assertEqual(Path(argv[0]), exe.resolve())
            self.assertEqual(argv[1], "--expose-internals")
            self.assertEqual(Path(argv[2]), cli.resolve())
            self.assertEqual(extra_env, {"ELECTRON_RUN_AS_NODE": "1"})

    def test_launch_from_subdir_with_relative_path(self) -> None:
        sub_dir = REPO_ROOT / "logs"
        sub_dir.mkdir(parents=True, exist_ok=True)
        rel_server = os.path.relpath(str(MCP_SERVER), str(sub_dir))
        env = os.environ.copy()
        env["MOCK_DSH_STATE_FILE"] = str(self.state_file)
        proc = subprocess.Popen(
            [
                sys.executable,
                rel_server,
                "--dsh-bin",
                str(self.mock_dsh),
                "--log-dir",
                str(self.log_dir),
            ],
            cwd=str(sub_dir),
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env=env,
        )
        try:
            assert proc.stdin is not None and proc.stdout is not None
            proc.stdin.write(
                (
                    json.dumps({
                        "jsonrpc": "2.0",
                        "id": 1,
                        "method": "initialize",
                        "params": {"protocolVersion": "2025-03-26", "capabilities": {}},
                    })
                    + "\n"
                ).encode("utf-8")
            )
            proc.stdin.flush()
            init_resp = json.loads(proc.stdout.readline().decode("utf-8"))
            self.assertEqual(init_resp["result"]["serverInfo"]["name"], "dsh-subagent")

            proc.stdin.write(
                (json.dumps({"jsonrpc": "2.0", "method": "notifications/initialized"}) + "\n").encode("utf-8")
            )
            proc.stdin.write(
                (
                    json.dumps({
                        "jsonrpc": "2.0",
                        "id": 2,
                        "method": "tools/call",
                        "params": {
                            "name": "dsh_run",
                            "arguments": {"task": "INSPECT_INIT", "mode": "read-only"},
                        },
                    })
                    + "\n"
                ).encode("utf-8")
            )
            proc.stdin.flush()
            call_resp = json.loads(proc.stdout.readline().decode("utf-8"))
            result = call_resp["result"]
            self.assertFalse(result.get("isError", False))
            meta, body = _parse_header(result["content"][0]["text"])
            self.assertEqual(meta["status"], "completed")
            self.assertEqual(json.loads(body)["DSH_PERMISSION_MODE"], "read-only")
            proc.stdin.close()
            self.assertEqual(proc.wait(timeout=10), 0)
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.wait(timeout=5)
            for pipe in (proc.stdin, proc.stdout, proc.stderr):
                if pipe:
                    try:
                        pipe.close()
                    except OSError:
                        pass

    def test_initialize_instructions_present(self) -> None:
        env = os.environ.copy()
        env["MOCK_DSH_STATE_FILE"] = str(self.state_file)
        client = _McpClient(
            dsh_bin=str(self.mock_dsh),
            log_dir=self.log_dir,
            extra_env=env,
        )
        try:
            init = client.request("initialize", {"protocolVersion": "2025-03-26", "capabilities": {}})
            instructions = init["result"].get("instructions", "")
            self.assertIsInstance(instructions, str)
            for term in (
                "minimal",
                "standard",
                "ptc",
                "reasoning_effort",
                "dsh_wait",
                "dsh_changes",
                "dsh_approve",
                "dsh_answer",
                "trace",
                "compact",
                "Current transport: `stdio`",
                "~3 min",
                "5-10 minutes",
                "15-20 minutes",
                "dsh_manage(action='status')",
            ):
                self.assertIn(term, instructions)
            self.assertNotIn("15-30 minutes", instructions)
            tools = {t["name"]: t for t in client.request("tools/list")["result"]["tools"]}
            self.assertIn("≤ 2 分钟", tools["dsh_wait"]["description"])
            self.assertIn("约 3 分钟", tools["dsh_wait"]["description"])
            self.assertIn("5–10 分钟", tools["dsh_spawn"]["description"])
            self.assertIn("15–20 分钟", tools["dsh_spawn"]["description"])
            self.assertIn("5–10 分钟", tools["dsh_run"]["description"])
            self.assertIn("≤ 2 分钟", tools["dsh_wait"]["inputSchema"]["properties"]["timeout_sec"]["description"])
            client.notify("notifications/initialized")
        finally:
            self.assertEqual(client.close(), 0)

    def test_transport_aware_guidance_stdio_vs_http(self) -> None:
        manager = mcp_server.DshSubagentManager(
            repo_root=REPO_ROOT, log_dir=self.log_dir, dsh_bin=str(self.mock_dsh), idle_ttl=5.0,
        )
        stdio_handler = mcp_server.McpProtocolHandler(manager, poll_cooldown_sec=60.0)
        http_handler = mcp_server.McpProtocolHandler(manager, poll_cooldown_sec=60.0)
        http_server = mcp_server.McpHttpServer(http_handler, host="127.0.0.1", port=0)
        try:
            # Invalid transport rejected
            with self.assertRaises(ValueError):
                mcp_server.McpProtocolHandler(manager, transport="sse")

            # Default handler stays stdio; McpHttpServer promotes handler to http
            self.assertEqual(stdio_handler.transport, "stdio")
            self.assertEqual(http_handler.transport, "http")

            # initialize.instructions diverge by transport
            stdio_instr = stdio_handler.handle_initialize({"protocolVersion": "2025-03-26"})["instructions"]
            http_instr = http_handler.handle_initialize({"protocolVersion": "2025-03-26"})["instructions"]
            self.assertIn("Current transport: `stdio`", stdio_instr)
            self.assertIn("5-10 minutes", stdio_instr)
            self.assertIn("15-20 minutes", stdio_instr)
            self.assertIn("STRICTLY FORBIDDEN", stdio_instr)
            self.assertIn("Current transport: `http`", http_instr)
            self.assertIn("SSE keep-alive", http_instr)
            self.assertNotIn("STRICTLY FORBIDDEN", http_instr)

            # Spawn a running task and inspect stdio vs http guidance across spawn, wait, and cooldown
            sp_stdio, err_s = stdio_handler.call_tool("dsh_spawn", {"task": "SLOW:2.0", "mode": "read-only"})
            self.assertFalse(err_s, sp_stdio)
            tid_stdio = _parse_header(sp_stdio)[0]["task_id"]
            self.assertIn("[transport=stdio]", sp_stdio)
            self.assertIn("schedule", sp_stdio)
            self.assertIn("dsh_manage(action='status')", sp_stdio)
            self.assertIn("dsh_manage(action='trace')", sp_stdio)
            self.assertNotIn("请使用阻塞式 dsh_wait", sp_stdio)

            # dsh_wait interrupted while task is still running uses stdio guidance
            ev_stdio = threading.Event()
            def _interrupt_stdio() -> None:
                ev_stdio.set()
                stdio_handler.manager.notify_waiters()
            timer_stdio = threading.Timer(0.05, _interrupt_stdio)
            timer_stdio.start()
            try:
                w_stdio, err_w = stdio_handler.call_tool(
                    "dsh_wait", {"task_ids": [tid_stdio], "timeout_sec": 180}, interrupt=ev_stdio,
                )
            finally:
                timer_stdio.cancel()
            self.assertFalse(err_w, w_stdio)
            self.assertIn("[transport=stdio]", w_stdio)
            self.assertNotIn("请使用阻塞式 dsh_wait", w_stdio)
            self.assertIn(f'pending_task_ids=["{tid_stdio}"]', w_stdio)

            # stdio list/status cooldown omits dsh_wait(timeout_sec=900) template
            stdio_handler.call_tool("dsh_manage", {"action": "list"})
            cd_list_stdio, _ = stdio_handler.call_tool("dsh_manage", {"action": "list"})
            self.assertIn("[transport=stdio]", cd_list_stdio)
            self.assertIn("schedule", cd_list_stdio)
            self.assertNotIn("timeout_sec=900", cd_list_stdio)
            self.assertNotIn("请直接调用阻塞式", cd_list_stdio)

            stdio_handler.call_tool("dsh_manage", {"action": "status", "task_id": tid_stdio})
            cd_st_stdio, _ = stdio_handler.call_tool("dsh_manage", {"action": "status", "task_id": tid_stdio})
            self.assertIn("[transport=stdio]", cd_st_stdio)
            self.assertIn("schedule", cd_st_stdio)
            self.assertNotIn("timeout_sec=900", cd_st_stdio)
            self.assertNotIn("请直接调用阻塞式", cd_st_stdio)

            # http mode retains blocking dsh_wait guidance on spawn, wait, and cooldown
            sp_http, err_h = http_handler.call_tool("dsh_spawn", {"task": "SLOW:2.0", "mode": "read-only"})
            self.assertFalse(err_h, sp_http)
            tid_http = _parse_header(sp_http)[0]["task_id"]
            self.assertIn("[transport=http]", sp_http)
            self.assertIn("请使用阻塞式 dsh_wait", sp_http)

            ev_http = threading.Event()
            def _interrupt_http() -> None:
                ev_http.set()
                http_handler.manager.notify_waiters()
            timer_http = threading.Timer(0.05, _interrupt_http)
            timer_http.start()
            try:
                w_http, err_wh = http_handler.call_tool(
                    "dsh_wait", {"task_ids": [tid_http], "timeout_sec": 180}, interrupt=ev_http,
                )
            finally:
                timer_http.cancel()
            self.assertFalse(err_wh, w_http)
            self.assertIn("[transport=http]", w_http)
            self.assertIn("请使用阻塞式 dsh_wait", w_http)

            http_handler.call_tool("dsh_manage", {"action": "list"})
            cd_list_http, _ = http_handler.call_tool("dsh_manage", {"action": "list"})
            self.assertIn("dsh_wait(task_ids=..., wait_all=true, timeout_sec=900)", cd_list_http)

            http_handler.call_tool("dsh_manage", {"action": "status", "task_id": tid_http})
            cd_st_http, _ = http_handler.call_tool("dsh_manage", {"action": "status", "task_id": tid_http})
            self.assertIn("dsh_wait(task_ids=[...], timeout_sec=900)", cd_st_http)

            stdio_handler.call_tool("dsh_manage", {"action": "cancel", "task_id": tid_stdio})
            http_handler.call_tool("dsh_manage", {"action": "cancel", "task_id": tid_http})
        finally:
            http_server.close()
            stdio_handler.shutdown()

    def test_trace_preserves_counts_order_and_whitespace(self) -> None:
        log = self.tmp_path / "trace.jsonl"
        with log.open("w", encoding="utf-8") as stream:
            for step in range(500):
                event = {"type": "step/start", "data": {"step": step}}
                stream.write(json.dumps({"method": "session.event", "params": {"event": event}}) + "\n")
            stream.write('{}\n[]\n\n{"incomplete":')
        for mode, expected in (("tail", [498, 499]), ("outline", [0, 1])):
            trace = mcp_server._read_task_trace("t", log, mode=mode, limit=2)
            self.assertEqual(trace["total_events"], 501)
            self.assertEqual(trace["matched_events"], 500)
            self.assertEqual(trace["remaining"], 498)
            self.assertEqual([ev["step"] for ev in trace["events"]], expected)

        for text in ("ab\tcd " * 1000, " " * 500 + "a  b", "12345678" + " " * 500 + "x"):
            blocks = [{"type": "text", "text": text[:3]}, {"type": "text", "text": text[3:]}]
            expected = mcp_server._clip_text(" ".join(text.split()), 8)
            self.assertEqual(mcp_server._extract_text_preview(blocks, 8), expected)
            self.assertEqual(mcp_server._extract_text_preview(text, 8), expected)

    def test_manage_trace_tail_outline_budget_and_bypasses_cooldown(self) -> None:
        client = self._new_client(extra_args=["--poll-cooldown", "60"])
        try:
            # 1) Active running task: trace bypasses poll cooldown while status is throttled
            spawn_rep, err = client.call_tool("dsh_spawn", {"task": "SLOW:0.8", "mode": "read-only"})
            self.assertFalse(err, spawn_rep)
            slow_tid = _parse_header(spawn_rep)[0]["task_id"]

            st1, _ = client.call_tool("dsh_manage", {"action": "status", "task_id": slow_tid})
            self.assertIn(f"task_id={slow_tid}", st1)
            st2, _ = client.call_tool("dsh_manage", {"action": "status", "task_id": slow_tid})
            self.assertIn("轮询冷却中", st2)

            tr_run1, err_tr1 = client.call_tool("dsh_manage", {"action": "trace", "task_id": slow_tid})
            tr_run2, err_tr2 = client.call_tool("dsh_manage", {"action": "trace", "task_id": slow_tid})
            self.assertFalse(err_tr1, tr_run1)
            self.assertFalse(err_tr2, tr_run2)
            self.assertEqual(json.loads(tr_run1)["task_id"], slow_tid)
            self.assertNotIn("轮询冷却中", tr_run2)

            client.call_tool("dsh_wait", {"task_ids": [slow_tid], "timeout_sec": 30})

            # 2) Completed rich task: tail, limit, max_chars budget, outline, no raw blobs
            rep, err = client.call_tool("dsh_run", {"task": "RICH_TELEMETRY_AND_PATCH"})
            self.assertFalse(err, rep)
            meta, _ = _parse_header(rep)
            rich_tid = meta["task_id"]

            tail_raw, err_t = client.call_tool(
                "dsh_manage",
                {"action": "trace", "task_id": rich_tid, "trace_mode": "tail", "limit": 4},
            )
            self.assertFalse(err_t, tail_raw)
            tail = json.loads(tail_raw)
            self.assertEqual(tail["task_id"], rich_tid)
            self.assertEqual(tail["mode"], "tail")
            self.assertGreater(tail["total_events"], 0)
            self.assertGreater(tail["matched_events"], 4)
            self.assertEqual(tail["returned"], 4)
            self.assertEqual(tail["remaining"], tail["matched_events"] - 4)
            self.assertTrue(tail["truncated"])
            self.assertEqual(len(tail["events"]), 4)
            self.assertEqual(tail["events"][-1]["type"], "assistant/message")

            # Small max_chars strictly bounds output
            budget_raw, err_b = client.call_tool(
                "dsh_manage",
                {"action": "trace", "task_id": rich_tid, "trace_mode": "tail", "limit": 50, "max_chars": 250},
            )
            self.assertFalse(err_b, budget_raw)
            budget = json.loads(budget_raw)
            self.assertTrue(budget["truncated"])
            self.assertLess(budget["returned"], budget["matched_events"])
            self.assertGreaterEqual(budget["returned"], 1)

            # Outline skips non-error tool/result but keeps error tool/result and step/tool_call
            outline_raw, err_o = client.call_tool(
                "dsh_manage",
                {"action": "trace", "task_id": rich_tid, "trace_mode": "outline", "limit": 50},
            )
            self.assertFalse(err_o, outline_raw)
            outline = json.loads(outline_raw)
            self.assertEqual(outline["mode"], "outline")
            tool_results = [e for e in outline["events"] if e["type"] == "tool/result"]
            self.assertTrue(tool_results)
            self.assertTrue(all(e["is_error"] for e in tool_results))
            self.assertTrue(any(e["type"] == "step/start" for e in outline["events"]))
            self.assertTrue(any(e["type"] == "tool/call" for e in outline["events"]))

            # Also verify reasoning is stripped and large tool outputs are strictly truncated
            insp_rep, err_i = client.call_tool("dsh_run", {"task": "INSPECT_INIT", "mode": "read-only"})
            self.assertFalse(err_i, insp_rep)
            insp_tid = _parse_header(insp_rep)[0]["task_id"]
            insp_trace, err_it = client.call_tool("dsh_manage", {"action": "trace", "task_id": insp_tid})
            self.assertFalse(err_it, insp_trace)
            self.assertNotIn("INTERNAL_COT_", insp_trace)
            self.assertLess(len(insp_trace), 2000)
            insp_data = json.loads(insp_trace)
            insp_res = [e for e in insp_data["events"] if e["type"] == "tool/result"]
            self.assertEqual(len(insp_res), 1)
            self.assertLessEqual(len(insp_res[0]["summary"]), 240)
            self.assertTrue(insp_res[0]["summary"].endswith("..."))

            # Archived task trace remains readable after session resume rotates task_id
            follow_rep, err_f = client.call_tool(
                "dsh_run", {"task": "AFTER_RICH", "session_id": meta["session_id"]}
            )
            self.assertFalse(err_f, follow_rep)
            arch_raw, err_a = client.call_tool(
                "dsh_manage", {"action": "trace", "task_id": rich_tid, "limit": 5}
            )
            self.assertFalse(err_a, arch_raw)
            self.assertEqual(json.loads(arch_raw)["task_id"], rich_tid)
        finally:
            self.assertEqual(client.close(), 0)

    def test_manage_compact_via_session_query(self) -> None:
        client = self._new_client()
        try:
            rep, err = client.call_tool("dsh_run", {"task": "INITIAL_TURN", "mode": "read-only"})
            self.assertFalse(err, rep)
            meta, _ = _parse_header(rep)
            tid1 = meta["task_id"]

            # Idle/completed worker supports /compact via session/query
            cmp_raw, err_c = client.call_tool("dsh_manage", {"action": "compact", "task_id": tid1})
            self.assertFalse(err_c, cmp_raw)
            cmp_data = json.loads(cmp_raw)
            self.assertEqual(cmp_data["command"], "/compact")
            self.assertEqual(cmp_data["status"], "ok")
            self.assertTrue(cmp_data["result"]["compacted"])

            # Archived task after resuming same session fails with actionable guidance
            rep2, err2 = client.call_tool("dsh_run", {"task": "SECOND_TURN", "session_id": meta["session_id"]})
            self.assertFalse(err2, rep2)
            arch_msg, arch_err = client.call_tool("dsh_manage", {"action": "compact", "task_id": tid1})
            self.assertTrue(arch_err)
            self.assertIn("session_id=", arch_msg)

            # Running task fails with actionable guidance
            sp, err_sp = client.call_tool("dsh_spawn", {"task": "SLOW:0.8", "mode": "read-only"})
            self.assertFalse(err_sp, sp)
            run_tid = _parse_header(sp)[0]["task_id"]
            run_msg, run_err = client.call_tool("dsh_manage", {"action": "compact", "task_id": run_tid})
            self.assertTrue(run_err)
            self.assertIn("dsh_wait", run_msg)
            client.call_tool("dsh_manage", {"action": "cancel", "task_id": run_tid})

            # Needs-approval task fails with actionable guidance
            apr, err_apr = client.call_tool("dsh_run", {"task": "TRIGGER_APPROVAL"})
            self.assertFalse(err_apr, apr)
            apr_tid = _parse_header(apr)[0]["task_id"]
            apr_msg, apr_err = client.call_tool("dsh_manage", {"action": "compact", "task_id": apr_tid})
            self.assertTrue(apr_err)
            self.assertIn("dsh_approve", apr_msg)
            client.call_tool("dsh_manage", {"action": "cancel", "task_id": apr_tid})
        finally:
            self.assertEqual(client.close(), 0)

        # Runtime rejecting session/query gives clear actionable error
        client2 = self._new_client(extra_env={"MOCK_DSH_REJECT_COMPACT": "1"})
        try:
            rep, err = client2.call_tool("dsh_run", {"task": "HELLO", "mode": "read-only"})
            self.assertFalse(err, rep)
            tid = _parse_header(rep)[0]["task_id"]
            msg, is_err = client2.call_tool("dsh_manage", {"action": "compact", "task_id": tid})
            self.assertTrue(is_err)
            self.assertIn("session/query", msg)
        finally:
            self.assertEqual(client2.close(), 0)

    def test_typed_param_validation_and_actionable_errors(self) -> None:
        client = self._new_client()
        try:
            # Protocol-level -32602 validation errors
            bad_calls = [
                {"name": "dsh_run", "arguments": {}},
                {"name": "dsh_run", "arguments": {"task": "ok", "agent_mode": "turbo"}},
                {"name": "dsh_run", "arguments": {"task": "ok", "timeout_sec": "60"}},
                {"name": "dsh_run", "arguments": {"task": "ok", "max_final_chars": True}},
                {"name": "dsh_run", "arguments": "not-an-object"},
                {"name": "dsh_wait", "arguments": {"task_ids": []}},
                {"name": "dsh_wait", "arguments": {"task_ids": ["t1"], "wait_all": "yes"}},
                {"name": "dsh_manage", "arguments": {"action": "status"}},
                {"name": "dsh_manage", "arguments": {"action": "trace"}},
                {"name": "dsh_manage", "arguments": {"action": "compact"}},
                {"name": "dsh_manage", "arguments": {"action": "trace", "task_id": "t1", "trace_mode": "bogus"}},
                {"name": "dsh_manage", "arguments": {"action": "unknown_action"}},
                {"name": "no_such_tool", "arguments": {}},
            ]
            for params in bad_calls:
                resp = client.request("tools/call", params)
                self.assertIn("error", resp, f"Expected -32602 error for {params}, got {resp}")
                self.assertEqual(resp["error"]["code"], -32602, f"Wrong error code for {params}: {resp}")

            # Business errors remain isError=True with concrete next steps
            msg, is_err = client.call_tool("dsh_manage", {"action": "status", "task_id": "tsk-missing"})
            self.assertTrue(is_err)
            self.assertIn("dsh_manage(action='list')", msg)

            msg, is_err = client.call_tool("dsh_run", {"task": "X", "session_id": "bad-session-id"})
            self.assertTrue(is_err)
            self.assertIn("省略 session_id", msg)

            # PTC mid-session mode switch gives actionable error
            ptc_rep, ptc_err = client.call_tool(
                "dsh_run", {"task": "PTC_1", "agent_mode": "ptc", "mode": "read-only"}
            )
            self.assertFalse(ptc_err, ptc_rep)
            ptc_sid = _parse_header(ptc_rep)[0]["session_id"]
            sw_msg, sw_err = client.call_tool(
                "dsh_run", {"task": "PTC_2", "session_id": ptc_sid, "mode": "workspace-write"}
            )
            self.assertTrue(sw_err)
            self.assertIn("read-only", sw_msg)
            self.assertIn("session_id", sw_msg)
        finally:
            self.assertEqual(client.close(), 0)

    def test_http_transport_auth_endpoint_file_and_sse_streaming(self) -> None:
        endpoint_file = self.tmp_path / "dsh_endpoint.json"
        env = os.environ.copy()
        env["MOCK_DSH_STATE_FILE"] = str(self.state_file)
        proc = subprocess.Popen(
            [
                sys.executable,
                "-u",
                str(MCP_SERVER),
                "--transport",
                "http",
                "--host",
                "127.0.0.1",
                "--port",
                "0",
                "--endpoint-file",
                str(endpoint_file),
                "--sse-keepalive-sec",
                "0.12",
                "--sse-delay-sec",
                "0.5",
                "--progress-interval",
                "0.1",
                "--dsh-bin",
                str(self.mock_dsh),
                "--log-dir",
                str(self.log_dir),
                "--repo-root",
                str(REPO_ROOT),
            ],
            cwd=str(REPO_ROOT),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env=env,
        )
        try:
            deadline = time.monotonic() + 10.0
            while not endpoint_file.exists():
                if proc.poll() is not None:
                    stderr = proc.stderr.read().decode("utf-8", errors="replace") if proc.stderr else ""
                    raise AssertionError(f"HTTP server exited early rc={proc.returncode}; stderr={stderr}")
                self.assertLess(time.monotonic(), deadline, "Timed out waiting for endpoint file")
                time.sleep(0.05)

            ep = json.loads(endpoint_file.read_text(encoding="utf-8"))
            self.assertEqual(ep["transport"], "http")
            self.assertEqual(ep["pid"], proc.pid)
            self.assertTrue(ep["token"])
            parsed = urlparse(ep["url"])
            host = parsed.hostname or "127.0.0.1"
            port = parsed.port
            assert port is not None
            token = ep["token"]

            def _http_req(
                method: str,
                path: str,
                body: bytes | None = None,
                headers: dict[str, str] | None = None,
                timeout: float = 10.0,
            ) -> tuple[int, dict[str, str], bytes]:
                conn = http.client.HTTPConnection(host, port, timeout=timeout)
                try:
                    conn.request(method, path, body=body, headers=headers or {})
                    resp = conn.getresponse()
                    data = resp.read()
                    hdrs = {k.lower(): v for k, v in resp.getheaders()}
                    return resp.status, hdrs, data
                finally:
                    conn.close()

            # 1) /health loopback check
            st, _, data = _http_req("GET", "/health")
            self.assertEqual(st, 200)
            health = json.loads(data.decode("utf-8"))
            self.assertEqual(health["status"], "ok")
            self.assertEqual(health["transport"], "http")

            # 2) Bearer auth enforcement on /mcp
            init_body = json.dumps({
                "jsonrpc": "2.0",
                "id": 1,
                "method": "initialize",
                "params": {"protocolVersion": "2025-03-26", "capabilities": {}},
            }).encode("utf-8")
            st, _, _ = _http_req("POST", "/mcp", init_body, {"Content-Type": "application/json"})
            self.assertEqual(st, 401)
            st, _, _ = _http_req(
                "POST", "/mcp", init_body,
                {"Content-Type": "application/json", "Authorization": "Bearer wrong-token"},
            )
            self.assertEqual(st, 401)

            auth_headers = {
                "Content-Type": "application/json",
                "Authorization": f"Bearer {token}",
            }

            # 3) Malformed JSON -> 400 -32700
            st, _, data = _http_req("POST", "/mcp", b"{bad json", auth_headers)
            self.assertEqual(st, 400)
            self.assertEqual(json.loads(data.decode("utf-8"))["error"]["code"], -32700)

            # 4) Initialize returns instructions
            st, hdrs, data = _http_req("POST", "/mcp", init_body, auth_headers)
            self.assertEqual(st, 200)
            self.assertIn("application/json", hdrs.get("content-type", ""))
            init_resp = json.loads(data.decode("utf-8"))
            self.assertIn("instructions", init_resp["result"])
            self.assertIn("compact", init_resp["result"]["instructions"])
            self.assertIn("Current transport: `http`", init_resp["result"]["instructions"])
            self.assertIn("SSE keep-alive", init_resp["result"]["instructions"])

            # 5) Notification returns 202 Accepted
            notif = json.dumps({"jsonrpc": "2.0", "method": "notifications/initialized"}).encode("utf-8")
            st, _, _ = _http_req("POST", "/mcp", notif, auth_headers)
            self.assertEqual(st, 202)

            # 6) tools/call invalid params -> -32602
            bad_call = json.dumps({
                "jsonrpc": "2.0",
                "id": 2,
                "method": "tools/call",
                "params": {"name": "dsh_manage", "arguments": {"action": "trace"}},
            }).encode("utf-8")
            st, _, data = _http_req("POST", "/mcp", bad_call, auth_headers)
            self.assertEqual(st, 200)
            self.assertEqual(json.loads(data.decode("utf-8"))["error"]["code"], -32602)

            # 7) Fast tool with Accept: text/event-stream stays JSON when below sse-delay-sec
            fast_call = json.dumps({
                "jsonrpc": "2.0",
                "id": 3,
                "method": "tools/call",
                "params": {"name": "dsh_manage", "arguments": {"action": "metrics"}},
            }).encode("utf-8")
            st, hdrs, data = _http_req(
                "POST", "/mcp", fast_call,
                {**auth_headers, "Accept": "application/json, text/event-stream"},
            )
            self.assertEqual(st, 200)
            self.assertIn("application/json", hdrs.get("content-type", ""))
            self.assertIn("write_lock", json.loads(data.decode("utf-8"))["result"]["content"][0]["text"])

            # 8) Long-running tool with Accept: text/event-stream streams SSE keep-alive + progress + final response
            run_call = json.dumps({
                "jsonrpc": "2.0",
                "id": 4,
                "method": "tools/call",
                "params": {
                    "name": "dsh_run",
                    "arguments": {"task": "SLOW:0.5", "mode": "read-only"},
                    "_meta": {"progressToken": "http-prog-1"},
                },
            }).encode("utf-8")
            st, hdrs, data = _http_req(
                "POST", "/mcp", run_call,
                {**auth_headers, "Accept": "text/event-stream"},
                timeout=15.0,
            )
            self.assertEqual(st, 200)
            self.assertIn("text/event-stream", hdrs.get("content-type", ""))
            text = data.decode("utf-8")
            self.assertIn(": keep-alive", text)
            sse_messages = [
                json.loads(line[len("data: "):])
                for line in text.splitlines()
                if line.startswith("data: ")
            ]
            prog_msgs = [m for m in sse_messages if m.get("method") == "notifications/progress"]
            self.assertGreaterEqual(len(prog_msgs), 1)
            self.assertEqual(prog_msgs[0]["params"]["progressToken"], "http-prog-1")
            final_msgs = [m for m in sse_messages if m.get("id") == 4]
            self.assertEqual(len(final_msgs), 1)
            self.assertFalse(final_msgs[0]["result"]["isError"])
            self.assertIn("ECHO(fresh):SLOW:0.5", final_msgs[0]["result"]["content"][0]["text"])
        finally:
            proc.terminate()
            try:
                proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait(timeout=5)
            for pipe in (proc.stdout, proc.stderr):
                if pipe:
                    try:
                        pipe.close()
                    except OSError:
                        pass

    def test_companion_multiplexes_concurrent_sessions_and_isolates_cancel(self) -> None:
        client = self._new_client(extra_env={"MOCK_DSH_COMPANION": "1"})
        try:
            # Spawn 3 concurrent sessions with different agent_mode, reasoning_effort, and cwd
            cwd_alt = self.tmp_path / "alt_cwd"
            cwd_alt.mkdir(parents=True, exist_ok=True)
            s1, err1 = client.call_tool("dsh_spawn", {
                "task": "SLOW:0.4",
                "agent_mode": "minimal",
                "reasoning_effort": "low",
                "mode": "read-only",
            })
            s2, err2 = client.call_tool("dsh_spawn", {
                "task": "SLOW:0.4",
                "agent_mode": "standard",
                "provider": "open-design",
                "model": "deepseek-v4.1-flash-1214",
                "reasoning_effort": "max",
                "mode": "read-only",
                "cwd": str(cwd_alt),
            })
            s3, err3 = client.call_tool("dsh_spawn", {
                "task": "SLOW:0.4",
                "agent_mode": "ptc",
                "reasoning_effort": "low",
                "mode": "read-only",
            })
            self.assertFalse(err1, s1)
            self.assertFalse(err2, s2)
            self.assertFalse(err3, s3)
            m1, m2, m3 = _parse_header(s1)[0], _parse_header(s2)[0], _parse_header(s3)[0]

            # Check metrics reports active companion host with 3 sessions
            metrics_raw, err_m = client.call_tool("dsh_manage", {"action": "metrics"})
            self.assertFalse(err_m, metrics_raw)
            metrics = json.loads(metrics_raw)
            self.assertTrue(metrics["companion"]["active"])
            self.assertEqual(metrics["companion"]["active_sessions"], 3)
            host_pid = metrics["companion"]["pid"]
            self.assertIsInstance(host_pid, int)

            waited, err_w = client.call_tool(
                "dsh_wait",
                {"task_ids": [m1["task_id"], m2["task_id"], m3["task_id"]], "wait_all": True, "timeout_sec": 30},
            )
            self.assertFalse(err_w, waited)
            blocks, pending = _parse_wait_blocks(waited)
            self.assertEqual(pending, [])
            self.assertEqual(len(blocks), 3)

            payloads = [json.loads(_parse_header(b)[1]) for b in blocks]
            # All 3 concurrent sessions ran in the exact SAME single dsh process PID!
            self.assertEqual(len({p["pid"] for p in payloads}), 1)
            self.assertEqual(payloads[0]["agentPreset"], "minimal")
            self.assertEqual(payloads[0]["reasoningEffort"], "low")
            self.assertEqual(payloads[1]["agentPreset"], "standard")
            self.assertEqual(payloads[1]["reasoningEffort"], "max")
            self.assertEqual(payloads[0]["provider"], "opencode-go")
            self.assertEqual(payloads[1]["provider"], "open-design")
            self.assertEqual(payloads[1]["model"], "deepseek-v4.1-flash-1214")
            self.assertEqual(Path(payloads[1]["cwd"]).resolve(), cwd_alt.resolve())
            self.assertEqual(payloads[2]["agentPreset"], "ptc")
            self.assertEqual(payloads[2]["reasoningEffort"], "low")

            # Each session wrote its own isolated .jsonl and .report.md
            logs = [_parse_header(b)[0]["log"] for b in blocks]
            reports = [_parse_header(b)[0]["report"] for b in blocks]
            self.assertEqual(len(set(logs)), 3)
            self.assertEqual(len(set(reports)), 3)
            for lp, rp in zip(logs, reports):
                self.assertTrue(Path(lp).exists())
                self.assertTrue(Path(rp).exists())

            # Cancel one running task while a sibling concurrent task keeps running & completes!
            c_kill, err_k = client.call_tool("dsh_spawn", {"task": "SLOW:10.0", "mode": "read-only"})
            c_keep, err_kp = client.call_tool("dsh_spawn", {"task": "SLOW:0.35", "mode": "read-only"})
            self.assertFalse(err_k, c_kill)
            self.assertFalse(err_kp, c_keep)
            mk, mkp = _parse_header(c_kill)[0], _parse_header(c_keep)[0]

            cancelled_rep, err_cn = client.call_tool("dsh_manage", {"action": "cancel", "task_id": mk["task_id"]})
            self.assertFalse(err_cn, cancelled_rep)
            self.assertEqual(_parse_header(cancelled_rep)[0]["status"], "cancelled")

            keep_waited, err_kw = client.call_tool("dsh_wait", {"task_ids": [mkp["task_id"]], "timeout_sec": 30})
            self.assertFalse(err_kw, keep_waited)
            keep_blocks, keep_pending = _parse_wait_blocks(keep_waited)
            self.assertEqual(keep_pending, [])
            self.assertEqual(len(keep_blocks), 1)
            km, kb = _parse_header(keep_blocks[0])
            self.assertEqual(km["status"], "completed")
            self.assertEqual(json.loads(kb)["pid"], payloads[0]["pid"])

            # Verify session/cancel and session/close were actually sent for the cancelled session
            persisted = json.loads(self.state_file.read_text(encoding="utf-8"))
            self.assertIn(mk["session_id"], persisted.get("__cancelled_sessions__", []))
            self.assertIn(mk["session_id"], persisted.get("__closed_sessions__", []))
        finally:
            self.assertEqual(client.close(), 0)

    def test_companion_automatic_fallback_and_no_companion_flag(self) -> None:
        # 1) Automatic fallback when companion init fails
        client_fail = self._new_client(extra_env={"MOCK_DSH_COMPANION_FAIL": "1"})
        try:
            rep, err = client_fail.call_tool("dsh_run", {"task": "AFTER_FALLBACK", "mode": "read-only"})
            self.assertFalse(err, rep)
            self.assertIn("ECHO(fresh):AFTER_FALLBACK", rep)
            metrics = json.loads(client_fail.call_tool("dsh_manage", {"action": "metrics"})[0])
            self.assertFalse(metrics["companion"]["active"])
            self.assertIsNotNone(metrics["companion"]["fallback_reason"])
        finally:
            self.assertEqual(client_fail.close(), 0)

        # 2) Explicit --no-companion disables companion even when backend supports it
        client_off = self._new_client(
            extra_env={"MOCK_DSH_COMPANION": "1"},
            extra_args=["--no-companion"],
        )
        try:
            rep, err = client_off.call_tool("dsh_run", {"task": "INSPECT_INIT", "mode": "read-only"})
            self.assertFalse(err, rep)
            metrics = json.loads(client_off.call_tool("dsh_manage", {"action": "metrics"})[0])
            self.assertFalse(metrics["companion"]["enabled"])
            self.assertFalse(metrics["companion"]["active"])
            payload = json.loads(_parse_header(rep)[1])
            self.assertFalse(any(a.endswith("all_presets.yml") for a in payload["argv"]))
        finally:
            self.assertEqual(client_off.close(), 0)

    def test_archive_changes_is_lazy_and_cached(self) -> None:
        manager = mcp_server.DshSubagentManager(
            repo_root=REPO_ROOT,
            log_dir=self.log_dir,
            dsh_bin=str(self.mock_dsh),
            use_companion=False,
        )
        try:
            with patch.object(
                mcp_server,
                "_extract_symbols_from_diff",
                wraps=mcp_server._extract_symbols_from_diff,
            ) as extract:
                tid = manager.start_task(task="RICH_TELEMETRY_AND_PATCH")
                rep = manager.wait_tasks([tid], timeout_sec=10)[0]
                self.assertEqual(rep.status, "completed")
                self.assertEqual(extract.call_count, 0)

                # Archiving must capture only lightweight snapshot references without regex work.
                with manager._lock:
                    worker = manager._workers[tid]
                    manager._archive_locked(worker)
                worker.close(graceful=True)
                self.assertEqual(extract.call_count, 0)

                # First dsh_changes(summary) lazily extracts symbols once per file (2 files).
                summary1_raw = manager.get_changes(tid, detail="summary")
                summary1 = json.loads(summary1_raw)
                self.assertEqual(summary1["file_count"], 2)
                first_calls = extract.call_count
                self.assertEqual(first_calls, 2)

                # Second dsh_changes(summary) hits cache without re-running regex extraction.
                summary2_raw = manager.get_changes(tid, detail="summary")
                self.assertEqual(summary2_raw, summary1_raw)
                self.assertEqual(extract.call_count, first_calls)
        finally:
            manager.shutdown_all()

    def test_get_changes_does_not_hold_manager_lock_or_worker_cond(self) -> None:
        manager = mcp_server.DshSubagentManager(
            repo_root=REPO_ROOT,
            log_dir=self.log_dir,
            dsh_bin=str(self.mock_dsh),
            use_companion=False,
        )
        orig_extract = mcp_server._extract_symbols_from_diff
        try:
            # Live and archived views share a cache, so exercise each cold path on a fresh turn.
            for label in ("live", "archived"):
                tid = manager.start_task(task="RICH_TELEMETRY_AND_PATCH")
                rep = manager.wait_tasks([tid], timeout_sec=10)[0]
                self.assertEqual(rep.status, "completed")
                worker = manager.get_worker(tid)
                if label == "archived":
                    with manager._lock:
                        manager._archive_locked(worker)
                    self.addCleanup(worker.close)

                entered = threading.Event()
                release = threading.Event()
                errors: list[BaseException] = []
                result_box: list[str] = []

                def _blocking_extract(path: str, diff_text: str) -> tuple[list[str], list[str], list[str], bool]:
                    entered.set()
                    release.wait(timeout=5.0)
                    return orig_extract(path, diff_text)

                def _run_get_changes() -> None:
                    try:
                        result_box.append(manager.get_changes(tid, detail="summary"))
                    except BaseException as exc:  # pragma: no cover - surfaced by assertion
                        errors.append(exc)

                with patch.object(mcp_server, "_extract_symbols_from_diff", side_effect=_blocking_extract):
                    t = threading.Thread(target=_run_get_changes, daemon=True)
                    t.start()
                    try:
                        self.assertTrue(entered.wait(timeout=5.0), f"{label}: extract was not called")
                        # Manager._lock and worker.cond must both be immediately acquirable.
                        self.assertTrue(manager._lock.acquire(blocking=False), f"{label}: Manager._lock was held")
                        manager._lock.release()
                        self.assertTrue(worker.cond.acquire(blocking=False), f"{label}: worker.cond was held")
                        worker.cond.release()
                        self.assertFalse(manager.write_lock_status()["locked"])
                        _ = manager.list_tasks()
                    finally:
                        release.set()
                        t.join(timeout=5.0)

                self.assertFalse(t.is_alive(), f"{label}: get_changes thread hung")
                self.assertEqual(errors, [])
                self.assertEqual(json.loads(result_box[0])["file_count"], 2)
        finally:
            manager.shutdown_all()

    def test_live_changes_share_cache_until_mutation_and_across_reuse(self) -> None:
        manager = mcp_server.DshSubagentManager(
            repo_root=REPO_ROOT, log_dir=self.log_dir, dsh_bin=str(self.mock_dsh), use_companion=False,
        )
        self.addCleanup(manager.shutdown_all)
        with patch.object(mcp_server, "_extract_symbols_from_diff", wraps=mcp_server._extract_symbols_from_diff) as extract:
            tid = manager.start_task(task="RICH_TELEMETRY_AND_PATCH")
            self.assertEqual(manager.wait_tasks([tid], timeout_sec=10)[0].status, "completed")
            worker = manager.get_worker(tid)
            with ThreadPoolExecutor(max_workers=4) as pool:
                results = list(pool.map(manager.get_changes, [tid] * 10))
            self.assertEqual(len(set(results)), 1)
            self.assertEqual(extract.call_count, 2)
            self.assertEqual(worker.changes_snapshot().task_id, tid)
            self.assertEqual(extract.call_count, 2)
            with worker.cond:
                worker._commit_write_records_locked([{
                    "path": "later.py", "added": 1, "diff": "+def later(): pass\n",
                }])
            updated = manager.get_changes(tid)
            self.assertEqual(json.loads(updated)["file_count"], 3)
            self.assertIn("later.py", manager.get_changes(tid, detail="diff"))
            self.assertEqual(extract.call_count, 5)

            follow = manager.start_task(task="NEXT", session_id=worker.session_id)
            self.assertIs(manager.get_worker(follow), worker)
            self.assertEqual(manager.wait_tasks([follow], timeout_sec=10)[0].status, "completed")
            self.assertEqual(json.loads(manager.get_changes(follow))["file_count"], 0)
            self.assertEqual(manager.get_changes(tid), updated)
            self.assertEqual(extract.call_count, 5)

    def test_live_changes_refresh_after_workspace_scan(self) -> None:
        manager = mcp_server.DshSubagentManager(
            repo_root=REPO_ROOT, log_dir=self.log_dir, dsh_bin=str(self.mock_dsh), use_companion=False,
        )
        self.addCleanup(manager.shutdown_all)
        baseline = mcp_server.WorkspaceState(REPO_ROOT, None, {})
        for after in (None, baseline):
            entered = threading.Event()
            release = threading.Event()

            def scan(root: Path) -> mcp_server.WorkspaceState | None:
                if scan_state.call_count == 1:
                    return baseline
                entered.set()
                release.wait(timeout=5)
                return after

            with (
                patch.object(mcp_server, "_workspace_state", side_effect=scan) as scan_state,
                patch.object(mcp_server, "_workspace_delta", return_value=[
                    {"path": "from_disk.py", "added": 1, "diff": "+def changed(): pass\n"},
                ]),
            ):
                tid = manager.start_task(task="SCAN")
                try:
                    self.assertTrue(entered.wait(timeout=5))
                    early = json.loads(manager.get_changes(tid))
                    self.assertFalse(early["diff_truncated"])
                    self.assertEqual(early["files"], [])
                finally:
                    release.set()
                self.assertEqual(manager.wait_tasks([tid], timeout_sec=10)[0].status, "completed")
                late = json.loads(manager.get_changes(tid))
                self.assertEqual(late["diff_truncated"], after is None)
                if after is not None:
                    self.assertEqual(late["files"][0]["source"], "workspace")

    def _start_companion_writer(self) -> tuple[mcp_server.DshSubagentManager, str]:
        manager = mcp_server.DshSubagentManager(
            repo_root=self.tmp_path, log_dir=self.log_dir, dsh_bin=str(self.mock_dsh),
        )
        self.addCleanup(manager.shutdown_all)
        command = ([sys.executable, "-u", str(self.mock_dsh)], {"MOCK_DSH_COMPANION": "1"})
        with patch.object(mcp_server, "_prepare_dsh_command", return_value=command):
            tid = manager.start_task(task="SLOW:10", mode="workspace-write")
        self.assertTrue(manager.get_worker(tid).is_companion)
        return manager, tid

    def test_cancel_reserves_writer_and_session_until_backend_stops(self) -> None:
        manager, tid = self._start_companion_writer()
        worker = manager.get_worker(tid)
        host = worker._host
        self.assertIsNotNone(host)
        close_session = host.close_session
        entered = threading.Event()
        release = threading.Event()

        def blocked_close(sid: str) -> dict[str, Any]:
            entered.set()
            release.wait(timeout=5)
            return close_session(sid)

        with patch.object(host, "close_session", side_effect=blocked_close), ThreadPoolExecutor(1) as pool:
            cancel = pool.submit(manager.cancel_task, tid)
            try:
                self.assertTrue(entered.wait(timeout=5))
                self.assertTrue(manager.write_lock_status()["locked"])
                self.assertEqual(manager.get_task(tid).status, "cancelled")
                with self.assertRaisesRegex(RuntimeError, "写锁"):
                    manager.start_task(task="OTHER WRITER", mode="workspace-write")
                with self.assertRaisesRegex(RuntimeError, "正在取消"):
                    manager.start_task(task="SAME SESSION", session_id=worker.session_id, mode="read-only")
                other = manager.start_task(task="READER", mode="read-only")
                self.assertEqual(manager.wait_tasks([other], timeout_sec=2)[0].status, "completed")
            finally:
                release.set()
            self.assertEqual(cancel.result(timeout=5).status, "cancelled")
        self.assertFalse(manager.write_lock_status()["locked"])
        next_tid = manager.start_task(task="NEXT", session_id=worker.session_id, mode="workspace-write")
        self.assertEqual(manager.wait_tasks([next_tid], timeout_sec=5)[0].status, "completed")

    def test_failed_cancel_keeps_reservation_until_retry(self) -> None:
        manager, tid = self._start_companion_writer()
        worker = manager.get_worker(tid)
        with patch.object(worker._host, "close_session", side_effect=TimeoutError):
            with self.assertRaisesRegex(RuntimeError, "未确认"):
                manager.cancel_task(tid)
        self.assertTrue(manager.write_lock_status()["locked"])
        with self.assertRaisesRegex(RuntimeError, "写锁"):
            manager.start_task(task="OTHER WRITER")
        self.assertEqual(manager.cancel_task(tid).status, "cancelled")
        self.assertFalse(manager.write_lock_status()["locked"])

    def test_cancel_retry_accepts_late_close_response(self) -> None:
        manager, tid = self._start_companion_writer()
        worker = manager.get_worker(tid)
        host = worker._host
        close_session = host.close_session
        handle_frame = host._handle_incoming_frame
        release = threading.Event()
        received = threading.Event()

        def delay_close_response(line: str, frame: dict[str, Any]) -> None:
            if frame.get("result") == {"closed": True}:
                release.wait(timeout=5)
                handle_frame(line, frame)
                received.set()
            else:
                handle_frame(line, frame)

        with (
            patch.object(host, "_handle_incoming_frame", side_effect=delay_close_response),
            patch.object(host, "close_session", side_effect=lambda sid: close_session(sid, timeout=0.05)) as close,
        ):
            try:
                with self.assertRaisesRegex(RuntimeError, "未确认"):
                    manager.cancel_task(tid)
                self.assertTrue(manager.write_lock_status()["locked"])
            finally:
                release.set()
            self.assertTrue(received.wait(timeout=5))
            self.assertEqual(manager.cancel_task(tid).status, "cancelled")
            close.assert_called_once_with(worker.session_id)
        self.assertFalse(manager.write_lock_status()["locked"])

    def test_cancel_all_continues_after_failed_close_and_retries_only_pending(self) -> None:
        manager, tid = self._start_companion_writer()
        reader = manager.start_task(task="SLOW:10", mode="read-only")
        worker = manager.get_worker(tid)
        host = worker._host
        close_session = host.close_session

        def fail_writer(sid: str) -> dict[str, Any]:
            if sid == worker.session_id:
                return {"closed": False}
            return close_session(sid)

        with patch.object(host, "close_session", side_effect=fail_writer):
            with self.assertRaisesRegex(RuntimeError, tid):
                manager.cancel_all()
        self.assertEqual(manager.get_task(reader).status, "cancelled")
        self.assertTrue(manager.write_lock_status()["locked"])
        self.assertEqual(manager.cancel_all(), 1)
        self.assertFalse(manager.write_lock_status()["locked"])
        self.assertEqual(manager.cancel_all(), 0)

    def test_cancel_task_writes_report_outside_manager_lock(self) -> None:
        manager = mcp_server.DshSubagentManager(
            repo_root=REPO_ROOT,
            log_dir=self.log_dir,
            dsh_bin=str(self.mock_dsh),
            use_companion=False,
        )
        orig_write_content = mcp_server.DshSdkWorker._write_report_content
        entered = threading.Event()
        release = threading.Event()
        errors: list[BaseException] = []
        result_box: list[mcp_server.TaskReport] = []

        def _blocking_write(path: Path, payload: str) -> None:
            entered.set()
            release.wait(timeout=5.0)
            orig_write_content(path, payload)

        try:
            tid = manager.start_task(task="SLOW:5.0", mode="workspace-write")
            worker = manager.get_worker(tid)
            expected_report_path = worker.report_path

            def _run_cancel() -> None:
                try:
                    result_box.append(manager.cancel_task(tid))
                except BaseException as exc:  # pragma: no cover - surfaced by assertion
                    errors.append(exc)

            with patch.object(
                mcp_server.DshSdkWorker,
                "_write_report_content",
                staticmethod(_blocking_write),
            ):
                t = threading.Thread(target=_run_cancel, daemon=True)
                t.start()
                try:
                    self.assertTrue(entered.wait(timeout=5.0), "report disk write was not reached")
                    self.assertIsNotNone(worker._proc.poll(), "writer is still running during report I/O")
                    # Manager._lock must be free while disk I/O is blocked.
                    self.assertTrue(manager._lock.acquire(blocking=False), "Manager._lock was held during report write")
                    manager._lock.release()
                    self.assertFalse(manager.write_lock_status()["locked"])
                    self.assertEqual(manager.list_tasks(), [])
                    archived = manager.get_task(tid)
                    self.assertEqual(archived.status, "cancelled")
                    self.assertTrue(archived.report_path)
                finally:
                    release.set()
                    t.join(timeout=10.0)

            self.assertFalse(t.is_alive(), "cancel_task thread hung")
            self.assertEqual(errors, [])
            self.assertEqual(len(result_box), 1)
            self.assertEqual(result_box[0].status, "cancelled")
            self.assertTrue(expected_report_path.is_file())
            self.assertIn("已取消执行", expected_report_path.read_text(encoding="utf-8"))
        finally:
            manager.shutdown_all()



class SymbolExtractionTests(unittest.TestCase):
    # (path, enclosing_line, enclosing_name, public_enclosing_line, public_enclosing_name,
    #  public_line, public_name, private_line, private_name, removed_line, removed_name)
    LANGUAGE_CASES = (
        (
            "src/player.gd",
            "class _Enclosing:",
            "_Enclosing",
            "class PublicEnclosing:",
            "PublicEnclosing",
            "func public_fn() -> void:",
            "public_fn",
            "func _private_fn() -> void:",
            "_private_fn",
            "func gone_fn() -> void:",
            "gone_fn",
        ),
        (
            "src/player.py",
            "class _Enclosing:",
            "_Enclosing",
            "class PublicEnclosing:",
            "PublicEnclosing",
            "def public_fn(self) -> None:",
            "public_fn",
            "def _private_fn(self) -> None:",
            "_private_fn",
            "class Removed:",
            "Removed",
        ),
        (
            "src/player.pyi",
            "class _Enclosing:",
            "_Enclosing",
            "class PublicEnclosing:",
            "PublicEnclosing",
            "def public_stub(self) -> None: ...",
            "public_stub",
            "def _private_stub(self) -> None: ...",
            "_private_stub",
            "def _removed_stub(self) -> None: ...",
            "_removed_stub",
        ),
        (
            "src/client.rs",
            "impl Enclosing {",
            "Enclosing",
            "pub struct PublicEnclosing {",
            "PublicEnclosing",
            "pub async fn public_fn() {}",
            "public_fn",
            "pub(crate) fn private_fn() {}",
            "private_fn",
            "pub struct Removed;",
            "Removed",
        ),
        (
            "web/app.ts",
            "class Enclosing {",
            "Enclosing",
            "export class PublicEnclosing {",
            "PublicEnclosing",
            "export async function publicFn() {",
            "publicFn",
            "function privateFn() {",
            "privateFn",
            "export class Removed {}",
            "Removed",
        ),
        (
            "src/repo.go",
            "func (r *T) enclosing() {}",
            "enclosing",
            "func (r *T) PublicEnclosing() {}",
            "PublicEnclosing",
            "func PublicFunc() {}",
            "PublicFunc",
            "func privateFunc() {}",
            "privateFunc",
            "type Removed struct{}",
            "Removed",
        ),
        (
            "src/Service.java",
            "class Enclosing {",
            "Enclosing",
            "public class PublicEnclosing {",
            "PublicEnclosing",
            "public static List<String> loadNames() {",
            "loadNames",
            "private void helper() {",
            "helper",
            "public class Removed {}",
            "Removed",
        ),
        (
            "src/Service.kt",
            "private class Enclosing {",
            "Enclosing",
            "class PublicEnclosing {",
            "PublicEnclosing",
            "suspend fun loadNames(): List<String> = emptyList()",
            "loadNames",
            "private fun helper() {}",
            "helper",
            "class Removed",
            "Removed",
        ),
        (
            "src/Service.cs",
            "internal class Enclosing {",
            "Enclosing",
            "public class PublicEnclosing {",
            "PublicEnclosing",
            "public async Task<int> Serve() {",
            "Serve",
            "private void Helper() {",
            "Helper",
            "public class Removed {}",
            "Removed",
        ),
        (
            "src/Service.swift",
            "class Enclosing {",
            "Enclosing",
            "public class PublicEnclosing {",
            "PublicEnclosing",
            "public func serve() {",
            "serve",
            "func helper() {",
            "helper",
            "public struct Removed {}",
            "Removed",
        ),
        (
            "src/Service.scala",
            "private class Enclosing {",
            "Enclosing",
            "class PublicEnclosing {",
            "PublicEnclosing",
            "def serve(): Unit = ()",
            "serve",
            "private def helper(): Unit = ()",
            "helper",
            "class Removed",
            "Removed",
        ),
        (
            "include/widget.h",
            "static int enclosing(void) {",
            "enclosing",
            "int public_enclosing(void) {",
            "public_enclosing",
            "int compute_total(int x) {",
            "compute_total",
            "static int helper_fn(int x) {",
            "helper_fn",
            "struct Removed {",
            "Removed",
        ),
        (
            "src/widget.c",
            "struct Enclosing {",
            "Enclosing",
            "int public_enclosing(void) {",
            "public_enclosing",
            "int compute_total(int x) {",
            "compute_total",
            "static int helper_fn(int x) {",
            "helper_fn",
            "struct Removed {",
            "Removed",
        ),
        (
            "lib/widget.rb",
            "class _Enclosing",
            "_Enclosing",
            "class PublicEnclosing",
            "PublicEnclosing",
            "def public_fn",
            "public_fn",
            "def _private_fn",
            "_private_fn",
            "class Removed",
            "Removed",
        ),
        (
            "src/Controller.php",
            "class Enclosing {",
            "Enclosing",
            "public function public_enclosing() {",
            "public_enclosing",
            "public function serve() {",
            "serve",
            "private function helper() {",
            "helper",
            "public function gone() {}",
            "gone",
        ),
        (
            "scripts/init.lua",
            "local function _enclosing()",
            "_enclosing",
            "function public_enclosing()",
            "public_enclosing",
            "function serve()",
            "serve",
            "local function _helper()",
            "_helper",
            "function gone()",
            "gone",
        ),
        (
            "scripts/deploy.sh",
            "_enclosing() {",
            "_enclosing",
            "public_enclosing() {",
            "public_enclosing",
            "serve() {",
            "serve",
            "_helper() {",
            "_helper",
            "gone() {",
            "gone",
        ),
    )

    def test_supported_suffixes_dispatch(self) -> None:
        groups = (
            ((".py", ".pyi"), "def foo():", "foo", True),
            ((".gd",), "func foo():", "foo", True),
            ((".rs",), "pub fn foo() {}", "foo", True),
            (
                (".js", ".mjs", ".cjs", ".jsx", ".ts", ".tsx", ".mts", ".cts"),
                "export function foo() {}",
                "foo",
                True,
            ),
            ((".go",), "func Foo() {}", "Foo", True),
            ((".java",), "public class Foo {}", "Foo", True),
            ((".kt", ".kts"), "fun foo() {}", "foo", True),
            ((".cs",), "public class Foo {}", "Foo", True),
            ((".swift",), "public class Foo {}", "Foo", True),
            ((".scala",), "class Foo", "Foo", True),
            (
                (".c", ".h", ".cc", ".cpp", ".cxx", ".hpp", ".hh", ".hxx"),
                "int foo(void) {",
                "foo",
                True,
            ),
            ((".rb",), "def foo", "foo", True),
            ((".php",), "public function foo() {}", "foo", True),
            ((".lua",), "function foo()", "foo", True),
            ((".sh", ".bash", ".zsh"), "foo() {", "foo", True),
        )
        for suffixes, line, name, is_public in groups:
            for suffix in suffixes:
                with self.subTest(suffix=suffix, line=line):
                    hit = mcp_server._match_symbol(f"src/file{suffix}", line)
                    self.assertIsNotNone(hit)
                    self.assertEqual((hit[0], hit[2]), (name, is_public))
                    self.assertEqual(mcp_server._match_symbol_name(f"src/file{suffix}", line), name)
        self.assertIsNone(mcp_server._match_symbol("notes.txt", "def foo():"))
        self.assertEqual(
            mcp_server._extract_symbols_from_diff("notes.txt", "+def foo():\n"),
            ([], [], [], False),
        )

    def test_each_language_added_removed_modified_and_public(self) -> None:
        for case in self.LANGUAGE_CASES:
            (
                path,
                enclosing_line,
                enclosing_name,
                public_enclosing_line,
                public_enclosing_name,
                public_line,
                public_name,
                private_line,
                private_name,
                removed_line,
                removed_name,
            ) = case
            with self.subTest(path=path):
                hit_public = mcp_server._match_symbol(path, public_line)
                self.assertIsNotNone(hit_public, public_line)
                self.assertEqual((hit_public[0], hit_public[2]), (public_name, True))
                hit_private = mcp_server._match_symbol(path, private_line)
                self.assertIsNotNone(hit_private, private_line)
                self.assertEqual((hit_private[0], hit_private[2]), (private_name, False))

                # Added (public + private), removed, and modified via hunk-header context.
                diff = "\n".join(
                    (
                        f"@@ -10,3 +10,4 @@ {enclosing_line}",
                        f"-{removed_line}",
                        f"+{public_line}",
                        f"+{private_line}",
                    )
                ) + "\n"
                added, modified, removed, public = mcp_server._extract_symbols_from_diff(path, diff)
                self.assertEqual(added, sorted((public_name, private_name)))
                self.assertEqual(modified, [enclosing_name])
                self.assertEqual(removed, [removed_name])
                self.assertTrue(public)

                # Private-only addition must not flag public API.
                added, modified, removed, public = mcp_server._extract_symbols_from_diff(
                    path, f"+{private_line}\n"
                )
                self.assertEqual((added, modified, removed, public), ([private_name], [], [], False))

                # Removed declaration carries its own public flag.
                added, modified, removed, public = mcp_server._extract_symbols_from_diff(
                    path, f"-{public_line}\n"
                )
                self.assertEqual((added, modified, removed, public), ([], [], [public_name], True))
                added, modified, removed, public = mcp_server._extract_symbols_from_diff(
                    path, f"-{private_line}\n"
                )
                self.assertEqual((added, modified, removed, public), ([], [], [private_name], False))

                # Hunk-header context: the enclosing declaration counts as modified.
                body_diff = (
                    f"@@ -10,2 +10,2 @@ {enclosing_line}\n"
                    "-    old_body\n"
                    "+    new_body\n"
                )
                added, modified, removed, public = mcp_server._extract_symbols_from_diff(
                    path, body_diff
                )
                self.assertEqual((added, modified, removed), ([], [enclosing_name], []))
                self.assertFalse(public)
                public_body_diff = (
                    f"@@ -10,2 +10,2 @@ {public_enclosing_line}\n"
                    "-    old_body\n"
                    "+    new_body\n"
                )
                added, modified, removed, public = mcp_server._extract_symbols_from_diff(
                    path, public_body_diff
                )
                self.assertEqual((added, modified, removed), ([], [public_enclosing_name], []))
                self.assertTrue(public)

    def test_rust_realistic_hunk(self) -> None:
        diff = "\n".join(
            (
                "@@ -10,6 +10,9 @@ impl DshClient {",
                "+    pub async fn spawn_session(&self) -> Result<()> {",
                "+    fn helper() {}",
            )
        ) + "\n"
        added, modified, removed, public = mcp_server._extract_symbols_from_diff(
            "src/client.rs", diff
        )
        self.assertEqual(added, ["helper", "spawn_session"])
        self.assertEqual(modified, ["DshClient"])
        self.assertEqual(removed, [])
        self.assertTrue(public)

    def test_rust_declaration_forms(self) -> None:
        cases = (
            ("impl<T> Foo<T> {", "Foo", "impl"),
            ("impl Display for Foo {", "Foo", "impl"),
            ("impl<T: Clone> crate::Trait<T> for Foo<T> where T: Send {", "Foo", "impl"),
            ('pub(crate) async unsafe extern "C" fn spawn() {}', "spawn", "func"),
            ("pub const fn limit() -> usize {", "limit", "func"),
            ("pub unsafe trait Marker {", "Marker", "trait"),
            ("pub type Alias = u32;", "Alias", "type"),
            ("pub mod auth;", "auth", "mod"),
            ("pub union Raw {", "Raw", "union"),
            ("pub const MAX: usize = 1;", "MAX", "const"),
            ("pub static mut GLOBAL: u32 = 0;", "GLOBAL", "static"),
            ("macro_rules! my_macro {", "my_macro", "macro"),
        )
        for line, name, kind in cases:
            with self.subTest(line=line):
                hit = mcp_server._match_symbol("src/lib.rs", line)
                self.assertIsNotNone(hit)
                self.assertEqual((hit[0], hit[1]), (name, kind))

    def test_js_ts_declaration_forms(self) -> None:
        cases = (
            ("export async function fetchData(url) {", "fetchData", "func", True),
            ("export default async function main() {", "main", "func", True),
            ("function* generate() {", "generate", "func", False),
            ("declare function ambient(): void;", "ambient", "func", False),
            ("const handler = async (req) => req;", "handler", "var", False),
            ("export const handler = (req) => req;", "handler", "var", True),
            ("let mapper = x => x;", "mapper", "var", False),
            ("var worker = function () {};", "worker", "var", False),
            ("export const typed: (x: number) => void = (x) => {};", "typed", "var", True),
            ("export abstract class Base {", "Base", "class", True),
            ("export interface Props {", "Props", "interface", True),
            ("type Id = string;", "Id", "type", False),
            ("export type Maybe<T> = T | null;", "Maybe", "type", True),
            ("export const enum Mode {", "Mode", "enum", True),
            ("enum Color {", "Color", "enum", False),
            ("export namespace Api {", "Api", "namespace", True),
            ("export class Widget {", "Widget", "class", True),
        )
        for line, name, kind, is_public in cases:
            with self.subTest(line=line):
                hit = mcp_server._match_symbol("web/app.tsx", line)
                self.assertIsNotNone(hit)
                self.assertEqual(hit, (name, kind, is_public))

    def test_public_rules_details(self) -> None:
        cases = (
            ("src/a.rs", "pub fn visible() {}", True),
            ("src/a.rs", "pub(crate) fn crate_only() {}", False),
            ("src/a.rs", "pub(super) fn super_only() {}", False),
            ("src/a.rs", "pub(in crate::api) fn scoped() {}", False),
            ("src/a.rs", "fn hidden() {}", False),
            ("src/a.java", "protected void onEvent() {", True),
            ("src/a.cs", "protected void OnEvent() {", True),
            ("src/a.php", "protected function helper() {", False),
            ("src/a.swift", "open func run() {", True),
            ("src/a.kt", "internal fun helper() {}", False),
            ("src/a.kt", "protected fun helper() {}", False),
            ("src/a.scala", "private def helper(): Unit = ()", False),
            ("include/a.hpp", "struct PublicApi {", True),
            ("include/a.hpp", "static int helper(void) {", False),
            ("include/a.hh", "int compute(void) {", True),
            ("include/a.hxx", "struct Api {", True),
            ("src/a.cc", "int compute(void) {", True),
            ("src/a.cc", "static int helper(void) {", False),
            ("src/a.cc", "struct Internal {", False),
            ("src/a.cpp", "int Foo::bar() {", True),
            ("src/a.cxx", "struct Internal {", False),
        )
        for path, line, expected in cases:
            with self.subTest(path=path, line=line):
                hit = mcp_server._match_symbol(path, line)
                self.assertIsNotNone(hit)
                self.assertEqual(hit[2], expected)

    def test_go_and_c_family_dispatch_details(self) -> None:
        cases = (
            ("src/repo.go", "func (s *Service) Save() error {", "Save", True),
            ("src/repo.go", "func (s *Service) load() error {", "load", False),
            ("src/repo.go", "type Config struct {", "Config", True),
            ("src/repo.go", "const MaxRetries = 3", "MaxRetries", True),
            ("src/repo.go", "var defaultName = \"x\"", "defaultName", False),
            ("src/widget.c", "int compute(int x) {", "compute", True),
            ("src/widget.c", "struct Widget make_widget(void) {", "make_widget", True),
            ("src/widget.c", "static int helper(void) {", "helper", False),
            ("src/widget.c", "#define MAX_LEN 16", "MAX_LEN", False),
            ("include/widget.h", "#define MAX_LEN 16", "MAX_LEN", True),
            ("include/widget.h", "typedef unsigned long size_t;", "size_t", True),
            ("src/widget.c", "typedef unsigned long size_t;", "size_t", False),
        )
        for path, line, name, expected_public in cases:
            with self.subTest(path=path, line=line):
                hit = mcp_server._match_symbol(path, line)
                self.assertIsNotNone(hit)
                self.assertEqual((hit[0], hit[2]), (name, expected_public))
        self.assertIsNone(mcp_server._match_symbol("src/repo.go", "\tvar local = 1"))
        self.assertIsNone(mcp_server._match_symbol("src/repo.go", "\tconst local = 1"))

    def test_clike_control_flow_and_calls_produce_no_symbols(self) -> None:
        negatives = (
            "if (x) {",
            "for (int i = 0; i < n; i++) {",
            "while (ok) {",
            "switch (k) {",
            "catch (e) {",
            "return foo(bar);",
            "return foo(bar)",
            "} else if (y) {",
            "else if (y) {",
            "foo(bar);",
            "new Foo(1);",
            "sizeof (int);",
            "int x = foo(bar);",
            "await foo(bar);",
        )
        for suffix in (".c", ".h", ".cpp", ".hpp", ".java", ".cs", ".js", ".ts"):
            diff = "\n".join(f"+{line}" for line in negatives) + "\n"
            for line in negatives:
                with self.subTest(suffix=suffix, line=line):
                    self.assertIsNone(mcp_server._match_symbol(f"src/file{suffix}", line))
            added, modified, removed, public = mcp_server._extract_symbols_from_diff(
                f"src/file{suffix}", diff
            )
            self.assertEqual((added, modified, removed, public), ([], [], [], False), suffix)

    def test_summary_uses_per_file_public_flag_and_persistence_hints(self) -> None:
        for hint in ("to_data", "from_data", "game_state", "save", "schema", "migration", "serializ", "deserializ", "persist", "serde"):
            self.assertIn(hint, mcp_server._PERSISTENCE_HINTS)

        private_diff = "@@ -1,2 +1,2 @@ fn helper() {\n-    old_body\n+    new_body\n"
        private_snapshot = mcp_server.ChangesSnapshot(
            task_id="t-private",
            records=(
                mcp_server.FileChangeSnapshot(
                    path="src/worker.rs",
                    action="modified",
                    added=1,
                    removed=1,
                    diffs=(private_diff,),
                    from_workspace=False,
                ),
            ),
        )
        private_summary = json.loads(
            mcp_server.TaskChanges.from_snapshot(private_snapshot).format_changes(detail="summary")
        )
        self.assertFalse(private_summary["public_api_touched"])
        self.assertFalse(private_summary["files"][0]["public_api_touched"])
        self.assertFalse(private_summary["persistence_touched"])

        public_diff = (
            "@@ -1,2 +1,2 @@ impl Worker {\n"
            "-    old_body\n"
            "+    pub fn deserialize_state() {}\n"
        )
        public_snapshot = mcp_server.ChangesSnapshot(
            task_id="t-public",
            records=(
                mcp_server.FileChangeSnapshot(
                    path="src/worker.rs",
                    action="modified",
                    added=1,
                    removed=1,
                    diffs=(public_diff,),
                    from_workspace=False,
                ),
            ),
        )
        public_summary = json.loads(
            mcp_server.TaskChanges.from_snapshot(public_snapshot).format_changes(detail="summary")
        )
        self.assertTrue(public_summary["public_api_touched"])
        self.assertTrue(public_summary["files"][0]["public_api_touched"])
        self.assertTrue(public_summary["persistence_touched"])

        migration_snapshot = mcp_server.ChangesSnapshot(
            task_id="t-migration",
            records=(
                mcp_server.FileChangeSnapshot(
                    path="db/migrations/001_init.sql",
                    action="added",
                    added=1,
                    removed=0,
                    diffs=("+++ db/migrations/001_init.sql\n+CREATE TABLE t (id int);\n",),
                    from_workspace=False,
                ),
            ),
        )
        migration_summary = json.loads(
            mcp_server.TaskChanges.from_snapshot(migration_snapshot).format_changes(detail="summary")
        )
        self.assertTrue(migration_summary["persistence_touched"])
        self.assertFalse(migration_summary["public_api_touched"])
        self.assertFalse(migration_summary["files"][0]["public_api_touched"])

    def test_p1_eol_normalization_and_no_trailing_newline(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td) / "eol_repo"
            root.mkdir()
            subprocess.run(["git", "init", "-q"], cwd=root, check=True)
            eol_only = root / "eol_only.py"
            modified = root / "mod.py"
            eol_only.write_bytes(b"def keep():\n    return 1\n")
            modified.write_bytes(
                b"def unchanged():\n    return 0\n\n"
                b"def target():\n    a = 1\n    b = 2\n    c = 3\n    d = 4\n    return a + b + c + d\n"
            )
            no_nl = root / "no_nl.txt"
            no_nl.write_bytes(b"alpha")
            subprocess.run(["git", "-c", "core.autocrlf=false", "add", "."], cwd=root, check=True)
            subprocess.run(
                ["git", "-c", "user.name=Test", "-c", "user.email=test@example.invalid",
                 "-c", "commit.gpgsign=false", "commit", "-qm", "base"],
                cwd=root, check=True,
            )
            before = mcp_server._workspace_state(root)
            # EOL-only CRLF change must be ignored completely
            eol_only.write_bytes(b"def keep():\r\n    return 1\r\n")
            # 1-line edit written with CRLF against LF git blob
            modified.write_bytes(
                b"def unchanged():\r\n    return 0\r\n\r\n"
                b"def target():\r\n    a = 1\r\n    b = 2\r\n    c = 3\r\n    d = 99\r\n    return a + b + c + d\r\n"
            )
            no_nl.write_bytes(b"beta\n")
            after = mcp_server._workspace_state(root)
            changes = mcp_server._workspace_delta(before, after)
            by_path = {c["path"]: c for c in changes}
            self.assertNotIn("eol_only.py", by_path)
            mod = by_path["mod.py"]
            self.assertEqual(mod["added"], 1)
            self.assertEqual(mod["removed"], 1)
            self.assertEqual(mod["old_lines"], 9)
            added_syms, modified_syms, removed_syms, _ = mcp_server._extract_symbols_from_diff(
                "mod.py", mod["diff"]
            )
            self.assertEqual(added_syms, [])
            self.assertEqual(removed_syms, [])
            self.assertEqual(modified_syms, ["target"])
            # No-trailing-newline line must not concatenate onto the next diff line
            self.assertIn("-alpha\n+beta\n", by_path["no_nl.txt"]["diff"])

    def test_p2_hunk_header_annotation_rust_and_python(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td) / "hunk_repo"
            root.mkdir()
            subprocess.run(["git", "init", "-q"], cwd=root, check=True)
            rs_orig = (
                "pub struct Store {\n"
                "    value: i32,\n"
                "}\n\n"
                "impl Store {\n"
                "    fn read(&self) -> i32 {\n"
                "        let a = 1;\n"
                "        let b = 2;\n"
                "        let c = 3;\n"
                "        let d = 4;\n"
                "        self.value + a + b + c + d\n"
                "    }\n"
                "    fn write(&mut self, v: i32) {\n"
                "        self.value = v;\n"
                "    }\n\n"
                "    pub fn settings(&self) -> i32 {\n"
                "        let x = 1;\n"
                "        let y = 2;\n"
                "        let z = 3;\n"
                "        let w = 4;\n"
                "        let q = self.value + x;\n"
                "        q + y + z + w\n"
                "    }\n"
                "}\n\n"
                "#[cfg(test)]\n"
                "mod tests {\n"
                "    #[test]\n"
                "    fn settings_and_journal_roundtrip() {\n"
                "        let a = 1;\n"
                "        let b = 2;\n"
                "        let c = 3;\n"
                "        let d = 4;\n"
                "        assert_eq!(a + b + c + d, 10);\n"
                "    }\n"
                "}\n"
            )
            py_orig = (
                "class Service:\n"
                "    def first(self):\n"
                "        a = 1\n"
                "        b = 2\n"
                "        c = 3\n"
                "        d = 4\n"
                "        e = 5\n"
                "        return a + b + c + d + e\n"
                "\n"
                "    def second(self):\n"
                "        p = 1\n"
                "        q = 2\n"
                "        r = 3\n"
                "        s = 4\n"
                "        t = 5\n"
                "        return p + q + r + s + t\n"
            )
            rs_path = root / "storage.rs"
            py_path = root / "service.py"
            rs_path.write_text(rs_orig, encoding="utf-8", newline="\n")
            py_path.write_text(py_orig, encoding="utf-8", newline="\n")
            subprocess.run(["git", "-c", "core.autocrlf=false", "add", "."], cwd=root, check=True)
            subprocess.run(
                ["git", "-c", "user.name=Test", "-c", "user.email=test@example.invalid",
                 "-c", "commit.gpgsign=false", "commit", "-qm", "base"],
                cwd=root, check=True,
            )
            before = mcp_server._workspace_state(root)
            rs_new = (
                rs_orig
                .replace("        self.value = v;\n", "        self.value = v + 1;\n")
                .replace("        q + y + z + w\n", "        q + y + z + w + 1\n")
                .replace(
                    "        assert_eq!(a + b + c + d, 10);\n    }\n}\n",
                    "        assert_eq!(a + b + c + d, 10);\n    }\n\n"
                    "    #[test]\n"
                    "    fn added_case() {\n"
                    "        assert_eq!(2 + 2, 4);\n"
                    "    }\n}\n",
                )
            )
            py_new = py_orig.replace("return p + q + r + s + t", "return p + q + r + s + t + 1")
            rs_path.write_text(rs_new, encoding="utf-8", newline="\n")
            py_path.write_text(py_new, encoding="utf-8", newline="\n")
            after = mcp_server._workspace_state(root)
            by_path = {c["path"]: c for c in mcp_server._workspace_delta(before, after)}

            rs_diff = by_path["storage.rs"]["diff"]
            rs_headers = [ln for ln in rs_diff.splitlines() if ln.startswith("@@")]
            self.assertEqual(len(rs_headers), 3, rs_diff)
            self.assertIn("impl Store {", rs_headers[0])
            self.assertNotIn("fn read", rs_headers[0])
            self.assertIn("pub fn settings(&self) -> i32 {", rs_headers[1])
            self.assertIn("mod tests {", rs_headers[2])
            self.assertNotIn("settings_and_journal_roundtrip", rs_headers[2])
            rs_added, rs_mod, rs_rem, rs_pub = mcp_server._extract_symbols_from_diff(
                "storage.rs", rs_diff
            )
            self.assertEqual(rs_added, ["added_case"])
            self.assertEqual(rs_rem, [])
            self.assertIn("settings", rs_mod)
            self.assertIn("Store", rs_mod)
            self.assertNotIn("read", rs_mod)
            self.assertNotIn("settings_and_journal_roundtrip", rs_mod)
            self.assertTrue(rs_pub)

            py_diff = by_path["service.py"]["diff"]
            py_headers = [ln for ln in py_diff.splitlines() if ln.startswith("@@")]
            self.assertEqual(len(py_headers), 1, py_diff)
            self.assertIn("def second(self):", py_headers[0])
            _, py_mod, _, _ = mcp_server._extract_symbols_from_diff("service.py", py_diff)
            self.assertEqual(py_mod, ["second"])

    def test_p3_intra_hunk_symbol_slicing_and_call_sites(self) -> None:
        # 1) 300+ line newly added Rust file with @@ -0,0 +1,N @@
        body: list[str] = ["pub struct Manager;", "", "impl Manager {"]
        for idx in range(25):
            name = "spawn_session" if idx == 12 else f"helper_{idx}"
            body.extend([
                f"    pub fn {name}(&self) -> usize {{",
                f"        let a = {idx};",
                "        let b = a + 1;",
                "        let c = b + 2;",
                "        let d = c + 3;",
                "        let e = d + 4;",
                "        let f = e + 5;",
                "        let g = f + 6;",
                "        let h = g + 7;",
                "        let i = h + 8;",
                "        let j = i + 9;",
                "        j",
                "    }",
                "",
            ])
        body.append("}")
        self.assertGreater(len(body), 300)
        full_diff = (
            "--- /dev/null\n"
            "+++ b/src/manager.rs\n"
            f"@@ -0,0 +1,{len(body)} @@\n"
            + "\n".join("+" + ln for ln in body)
            + "\n"
        )
        sliced_explicit = mcp_server._extract_symbol_diff(
            full_diff, "spawn_session", path="src/manager.rs"
        )
        sliced_inferred = mcp_server._extract_symbol_diff(full_diff, "spawn_session")
        self.assertEqual(sliced_explicit, sliced_inferred)
        self.assertIn("pub fn spawn_session(&self) -> usize {", sliced_explicit)
        self.assertIn("@@ -0,0 +", sliced_explicit)
        self.assertNotIn("helper_0", sliced_explicit)
        self.assertNotIn("helper_24", sliced_explicit)
        self.assertLess(len(sliced_explicit), len(full_diff) // 5)

        # 2) Write-file style diff without @@ headers
        no_hunk_diff = "+++ src/manager.rs\n" + "\n".join("+" + ln for ln in body) + "\n"
        sliced_no_hunk = mcp_server._extract_symbol_diff(no_hunk_diff, "spawn_session")
        self.assertIn("@@ pub fn spawn_session(&self) -> usize { @@", sliced_no_hunk)
        self.assertNotIn("helper_0", sliced_no_hunk)
        self.assertLess(len(sliced_no_hunk), len(no_hunk_diff) // 5)

        # 3) Signature change with consecutive -/+ declarations of the same symbol
        sig_diff = (
            "--- a/src/lib.rs\n"
            "+++ b/src/lib.rs\n"
            "@@ -1,10 +1,10 @@\n"
            " pub fn before() {\n"
            "     one();\n"
            " }\n"
            "-pub fn target(a: i32) {\n"
            "+pub fn target(a: i32, b: i32) {\n"
            "     use_val(a);\n"
            " }\n"
            " pub fn after() {\n"
            "     two();\n"
            " }\n"
        )
        sig_slice = mcp_server._extract_symbol_diff(sig_diff, "target")
        self.assertIn("-pub fn target(a: i32) {", sig_slice)
        self.assertIn("+pub fn target(a: i32, b: i32) {", sig_slice)
        self.assertIn("use_val(a);", sig_slice)
        self.assertNotIn("two();", sig_slice)

        # 4) Call-site-only references: small hunk kept whole, huge hunk windowed
        small_call_lines = [" line " + str(i) for i in range(10)]
        small_call_lines[5] = "+    do_magic();"
        small_call_diff = (
            "--- a/src/app.py\n+++ b/src/app.py\n@@ -1,10 +1,10 @@\n"
            + "\n".join(small_call_lines)
        )
        self.assertEqual(
            mcp_server._extract_symbol_diff(small_call_diff, "do_magic"),
            small_call_diff,
        )

        big_call_lines = [" line " + str(i) for i in range(120)]
        big_call_lines[60] = "+    do_magic();"
        big_call_diff = (
            "--- a/src/app.py\n+++ b/src/app.py\n@@ -1,120 +1,120 @@\n"
            + "\n".join(big_call_lines)
        )
        big_slice = mcp_server._extract_symbol_diff(big_call_diff, "do_magic")
        self.assertIn("+    do_magic();", big_slice)
        self.assertIn("@@ -56,10 +56,11 @@", big_slice)
        self.assertNotIn("line 0\n", big_slice)
        self.assertNotIn("line 119", big_slice)
        self.assertLess(len(big_slice), len(big_call_diff) // 3)

    def test_p4_trace_description_summary_and_ok_pairing(self) -> None:
        # _summarize_tool_args description priority & max_len clipping
        both = mcp_server._summarize_tool_args(
            "bash",
            {"description": "Run   unit\ntests", "command": "python -m unittest"},
        )
        self.assertEqual(both, "desc=Run unit tests | command=python -m unittest")
        clipped = mcp_server._summarize_tool_args(
            "bash",
            {"description": "A" * 100, "command": "echo hi"},
            max_len=40,
        )
        self.assertEqual(len(clipped), 40)
        self.assertTrue(clipped.endswith("..."))
        desc_only = mcp_server._summarize_tool_args("custom", {"description": "Check state"})
        self.assertEqual(desc_only, "desc=Check state")
        no_desc = mcp_server._summarize_tool_args("bash", {"command": "git status"})
        self.assertEqual(no_desc, "command=git status")

        # _read_task_trace ok pairing in outline and tail modes
        with tempfile.TemporaryDirectory() as td:
            log = Path(td) / "p4_trace.jsonl"
            frames = [
                {
                    "method": "session.event",
                    "params": {
                        "event": {
                            "type": "tool/call",
                            "data": {"callId": "c1", "name": "bash", "arguments": {"description": "ok step", "command": "echo 1"}},
                        }
                    },
                },
                {
                    "method": "session.event",
                    "params": {
                        "event": {
                            "type": "tool/result",
                            "data": {"isError": False, "message": {"toolCallId": "c1", "content": "SECRET_BODY_OK"}},
                        }
                    },
                },
                {
                    "method": "session.event",
                    "params": {
                        "event": {
                            "type": "tool/call",
                            "data": {"callId": "c2", "name": "bash", "arguments": {"command": "false"}},
                        }
                    },
                },
                {
                    "method": "session.event",
                    "params": {
                        "event": {
                            "type": "tool/result",
                            "data": {"callId": "c2", "isError": True, "content": "boom"},
                        }
                    },
                },
                {
                    "method": "session.event",
                    "params": {
                        "event": {
                            "type": "tool/call",
                            "data": {"callId": "c3", "name": "read", "arguments": {"path": "a.py"}},
                        }
                    },
                },
            ]
            log.write_text("\n".join(json.dumps(f) for f in frames) + "\n", encoding="utf-8")

            for mode in ("outline", "tail"):
                trace = mcp_server._read_task_trace("t-p4", log, mode=mode, limit=50, max_chars=8000)
                calls = {ev["call_id"]: ev for ev in trace["events"] if ev["type"] == "tool/call"}
                self.assertIs(calls["c1"]["ok"], True)
                self.assertEqual(calls["c1"]["args_preview"], "desc=ok step | command=echo 1")
                self.assertNotIn("SECRET_BODY_OK", json.dumps(calls["c1"]))
                self.assertIs(calls["c2"]["ok"], False)
                self.assertNotIn("ok", calls["c3"])
                if mode == "outline":
                    results = [ev for ev in trace["events"] if ev["type"] == "tool/result"]
                    self.assertEqual([r["call_id"] for r in results], ["c2"])

            # Char budget still respected after adding ok fields
            tiny = mcp_server._read_task_trace("t-p4", log, mode="tail", limit=50, max_chars=180)
            self.assertTrue(tiny["truncated"])
            self.assertLess(tiny["returned"], tiny["matched_events"])

    def test_p5_rewritten_flag_thresholds(self) -> None:
        cases = [
            ("rewritten_exact.py", "modified", 30, 24, True),
            ("rewritten_full.py", "modified", 100, 95, True),
            ("small_file.py", "modified", 29, 29, False),
            ("partial_edit.py", "modified", 100, 79, False),
            ("added_file.py", "added", 100, 100, False),
            ("unknown_old.py", "modified", None, 90, False),
        ]
        records = tuple(
            mcp_server.FileChangeSnapshot(
                path=path,
                action=action,
                added=10,
                removed=removed,
                diffs=("",),
                from_workspace=True,
                old_lines=old_lines,
            )
            for path, action, old_lines, removed, _ in cases
        )
        summary = json.loads(
            mcp_server.TaskChanges.from_snapshot(
                mcp_server.ChangesSnapshot(task_id="t-p5", records=records)
            ).format_changes(detail="summary")
        )
        by_path = {f["path"]: f for f in summary["files"]}
        for path, _, _, _, expected in cases:
            if expected:
                self.assertIs(by_path[path].get("rewritten"), True, path)
            else:
                self.assertNotIn("rewritten", by_path[path], path)

        # Verify FileChangeRecord -> _commit_write_records_locked -> _changes_view_locked propagation
        with tempfile.TemporaryDirectory() as td:
            root = Path(td) / "p5_worker"
            root.mkdir()
            worker = mcp_server.DshSdkWorker(
                task_id="t-p5w",
                session_id="s-p5w",
                resumed_from_disk=False,
                agent_mode="minimal",
                reasoning_effort="low",
                provider="p",
                model="m",
                mode="workspace-write",
                cwd=root,
                add_dirs=[],
                label=None,
                repo_root=root,
                log_dir=Path(td) / "logs",
                dsh_argv=["dsh"],
            )
            try:
                with worker.cond:
                    worker._commit_write_records_locked(
                        [{"path": "big.py", "action": "modified", "added": 5, "removed": 35, "old_lines": 40, "diff": ""}]
                    )
                    worker._commit_write_records_locked(
                        [{"path": "big.py", "action": "modified", "added": 1, "removed": 1, "old_lines": 999, "diff": ""}]
                    )
                    view = worker._changes_view_locked()
                data = json.loads(view.format_changes(detail="summary"))
                self.assertEqual(view.snapshot.records[0].old_lines, 40)
                self.assertIs(data["files"][0].get("rewritten"), True)
            finally:
                worker.close(graceful=False)

    def test_general_multilang_syntax_and_allman_hunks(self) -> None:
        # 1) Allman-style standalone `{` in _annotate_unified_diff_hunks (opening `{` ignored, closing `}` kept)
        php_old = [
            "<?php\n",
            "class Service\n",
            "{\n",
            "    public function handle()\n",
            "    {\n",
            "        $a = 1;\n",
            "        $b = 2;\n",
            "        return $a + $b;\n",
            "    }\n",
            "    public function other()\n",
            "    {\n",
            "        $x = 1;\n",
            "    }\n",
            "}\n",
        ]
        php_hunk = [
            "@@ -5,3 +5,4 @@\n",
            "     {\n",
            "         $a = 1;\n",
            "+        $extra = 9;\n",
            "         $b = 2;\n",
        ]
        ann_php = mcp_server._annotate_unified_diff_hunks(
            "src/Service.php", php_hunk, php_old, php_old, is_deleted=False
        )
        self.assertIn("public function handle()", ann_php[0])

        # Closing `}` in context must still prevent blaming a closed sibling method.
        rs_old = [
            "impl Store {\n",
            "    fn read(&self) -> i32 {\n",
            "        1\n",
            "    }\n",
            "    fn write(&mut self) {\n",
            "        let a = 1;\n",
            "    }\n",
            "}\n",
        ]
        rs_hunk = [
            "@@ -4,3 +4,4 @@\n",
            "     }\n",
            "     fn write(&mut self) {\n",
            "+        let b = 2;\n",
            "         let a = 1;\n",
        ]
        ann_rs = mcp_server._annotate_unified_diff_hunks(
            "src/store.rs", rs_hunk, rs_old, rs_old, is_deleted=False
        )
        self.assertIn("impl Store {", ann_rs[0])
        self.assertNotIn("fn read", ann_rs[0])

        # 2) Rust impl with nested generics
        rs_impl = "impl<'a, T: AsRef<[u8]>> std::fmt::Display for Wrapper<'a> {"
        self.assertEqual(
            mcp_server._match_symbol("src/lib.rs", rs_impl),
            ("Wrapper", "impl", False),
        )

        # 3) JS/TS class methods (and strict non-matches on calls/control flow/fields)
        js_cases = (
            ("src/app.js", "  async fetchUser(id) {", "fetchUser", "func"),
            ("src/app.js", "  static *items() {", "items", "func"),
            ("src/app.js", "  get count() {", "count", "func"),
            ("src/app.js", "  set count(v) {", "count", "func"),
            ("src/app.js", "  constructor(opts = makeDefaults()) {", "constructor", "func"),
            ("src/app.ts", "  public override async save<T>(cb: () => void): Promise<T> {", "save", "func"),
            ("src/app.ts", "  protected abstract validate(x: number): boolean;", "validate", "func"),
            ("src/app.ts", "  private reset(force: boolean): void;", "reset", "func"),
        )
        for path, line, name, kind in js_cases:
            with self.subTest(path=path, line=line):
                hit = mcp_server._match_symbol(path, line)
                self.assertIsNotNone(hit, line)
                self.assertEqual((hit[0], hit[1]), (name, kind))
        for bad in (
            "if (x) {",
            "with (obj) {",
            "function (x) {",
            "foo(bar);",
            "obj.method(x);",
            "public name: string;",
            "private count = 0;",
        ):
            with self.subTest(js_bad=bad):
                self.assertIsNone(mcp_server._match_symbol("src/app.ts", bad))

        # 4) C++ global return type and out-of-line ctors/dtors
        cpp_cases = (
            ("::Item ns::get::fetch()", "fetch", "func"),
            ("Item::Item(int x)", "Item", "func"),
            ("Item::Item(int x) :", "Item", "func"),
            ("Item::~Item()", "Item", "func"),
            ("ns::Item::Item(int x)", "Item", "func"),
            ("ns::Item::~Item()", "Item", "func"),
            ("inline Item::Item(int x)", "Item", "func"),
        )
        for line, name, kind in cpp_cases:
            with self.subTest(cpp_line=line):
                hit = mcp_server._match_symbol("src/item.cpp", line)
                self.assertIsNotNone(hit, line)
                self.assertEqual((hit[0], hit[1]), (name, kind))
        for bad in ("foo::bar(x)", "std::move(x)", "Item::Item(int x);", "return Item::Item(x);"):
            with self.subTest(cpp_bad=bad):
                self.assertIsNone(mcp_server._match_symbol("src/item.cpp", bad))

        # 5) C# explicit interface impl, @-escaped identifiers, and properties
        cs_cases = (
            ("void IDisposable.Dispose()", "Dispose", "func", False),
            ("@SomeType @My_Method(int x)", "My_Method", "func", False),
            ("public bool Name {", "Name", "var", True),
            ("public bool Name", "Name", "var", True),
            ("private static string? Title { get; set; }", "Title", "var", False),
        )
        for line, name, kind, is_public in cs_cases:
            with self.subTest(cs_line=line):
                hit = mcp_server._match_symbol("src/Example.cs", line)
                self.assertEqual(hit, (name, kind, is_public))
        for bad in ("bool localVar {", "public int field;", "public static readonly"):
            with self.subTest(cs_bad=bad):
                self.assertIsNone(mcp_server._match_symbol("src/Example.cs", bad))

        # 6) Swift actor, init/init?/init!, subscript, inline attributes, and class regression
        swift_cases = (
            ("actor Cache {", "Cache", "actor", False),
            ("class Service {", "Service", "class", False),
            ("init(value: Int) {", "init", "func", False),
            ("init?(value: Int) {", "init", "func", False),
            ("init!(value: Int) {", "init", "func", False),
            ("subscript<T>(index: Int) -> T {", "subscript", "func", False),
            ("@objc func handle() {", "handle", "func", False),
            ("@available(iOS 13, *) public func render() {", "render", "func", True),
        )
        for line, name, kind, is_public in swift_cases:
            with self.subTest(swift_line=line):
                hit = mcp_server._match_symbol("src/View.swift", line)
                self.assertEqual(hit, (name, kind, is_public))

        # 7) Bash function keyword requires delimiter after name
        self.assertEqual(
            mcp_server._match_symbol("scripts/run.sh", "function valid_fn {"),
            ("valid_fn", "func", True),
        )
        self.assertIsNone(mcp_server._match_symbol("scripts/run.sh", "function InvalidSyntax{"))

        # 8) SQL DDL extraction (schema-qualified, quoted, case-insensitive; never flags public API)
        sql_cases = (
            ("CREATE TABLE users (", "users"),
            ("CREATE TABLE IF NOT EXISTS public.orders (", "orders"),
            ("create or replace function calc_total(x int)", "calc_total"),
            ("CREATE MATERIALIZED VIEW mv_daily AS", "mv_daily"),
            ("CREATE UNIQUE INDEX idx_email ON users (email);", "idx_email"),
            ("CREATE TABLE `accounts` (", "accounts"),
            ('CREATE PROCEDURE "dbo"."sync_ledger" AS', "sync_ledger"),
        )
        for line, name in sql_cases:
            with self.subTest(sql_line=line):
                self.assertEqual(mcp_server._match_symbol("db/001.sql", line), (name, "ddl", False))
        for bad in ("SELECT * FROM users;", "INSERT INTO users VALUES (1);", "ALTER TABLE users ADD COLUMN x INT;"):
            with self.subTest(sql_bad=bad):
                self.assertIsNone(mcp_server._match_symbol("db/001.sql", bad))

        # 9) Vue / Svelte SFC script declarations (template/style lines ignored)
        for path in ("web/App.vue", "web/Counter.svelte"):
            with self.subTest(sfc=path):
                self.assertEqual(
                    mcp_server._match_symbol(path, "export function useCounter() {"),
                    ("useCounter", "func", True),
                )
                self.assertEqual(
                    mcp_server._match_symbol(path, "const increment = () => {"),
                    ("increment", "var", False),
                )
                self.assertIsNone(mcp_server._match_symbol(path, '<button @click="increment(1)">'))
                self.assertIsNone(mcp_server._match_symbol(path, ".btn-primary {"))

        # 10) Lua local functions are private, global functions are public
        self.assertEqual(
            mcp_server._match_symbol("scripts/util.lua", "function M.export_fn()"),
            ("M.export_fn", "func", True),
        )
        self.assertEqual(
            mcp_server._match_symbol("scripts/util.lua", "local function helper()"),
            ("helper", "func", False),
        )

        # 11) C++ operator overloads (and non-match on calls/declarations ending in `;`)
        cpp_op_cases = (
            ("Value operator+(Value a, Value b)", "operator+", True),
            ("bool Foo::operator==(const Foo& rhs) const {", "operator==", True),
            ("static int& operator[](size_t idx) {", "operator[]", False),
            ("void* operator new(size_t n) {", "operator new", True),
            ("void operator()() {", "operator()", True),
        )
        for line, name, is_public in cpp_op_cases:
            with self.subTest(cpp_op=line):
                self.assertEqual(
                    mcp_server._match_symbol("src/val.cpp", line),
                    (name, "func", is_public),
                )
        for bad in ("return operator+(a, b);", "Value operator+(Value a, Value b);"):
            with self.subTest(cpp_op_bad=bad):
                self.assertIsNone(mcp_server._match_symbol("src/val.cpp", bad))

class ResourceHygieneAndIoTests(unittest.TestCase):
    def setUp(self) -> None:
        self._td = tempfile.TemporaryDirectory()
        self.tmp_path = Path(self._td.name)

    def tearDown(self) -> None:
        self._td.cleanup()

    def test_runtime_temp_is_lazy_centralized_and_cleans_up(self) -> None:
        base = self.tmp_path / "temp_base"
        base.mkdir()
        rt = mcp_server._RuntimeTempRoot(base_dir=base)
        self.assertEqual(list(base.iterdir()), [])

        models_patch = rt.ensure_models_patch()
        child_tmp = rt.ensure_child_tmp()
        extra = rt.make_temp_file(prefix="dsh_companion_", suffix=".yml")
        self.assertTrue(models_patch.is_file())
        self.assertTrue(child_tmp.is_dir())
        self.assertTrue(extra.is_file())
        root_dirs = [p for p in base.iterdir() if p.name.startswith("dsh_sub_")]
        self.assertEqual(len(root_dirs), 1)
        self.assertEqual(models_patch.parent, root_dirs[0])
        self.assertEqual(child_tmp.parent, root_dirs[0])
        self.assertEqual(extra.parent, root_dirs[0])

        env: dict[str, str] = {}
        mcp_server._apply_child_temp_env(env, rt)
        self.assertEqual(env["TEMP"], str(child_tmp))
        self.assertEqual(env["TMP"], str(child_tmp))

        rt.cleanup()
        self.assertEqual(list(base.iterdir()), [])
        # Idempotent cleanup
        rt.cleanup()

    def test_cleanup_orphan_temp_dirs_respects_live_pid_and_legacy_age(self) -> None:
        base = self.tmp_path / "orphans"
        base.mkdir()
        now = 1_700_000_000.0

        dead_dir = base / "dsh_sub_999991_abcd"
        dead_dir.mkdir()
        (dead_dir / "models.yml").write_text("x", encoding="utf-8")

        live_dir = base / f"dsh_sub_{os.getpid()}_1234"
        live_dir.mkdir()

        mocked_live_dir = base / "dsh_sub_888882_beef"
        mocked_live_dir.mkdir()

        old_models = base / "dsh_models_old123"
        old_models.mkdir()
        (old_models / "models.yml").write_text("old", encoding="utf-8")
        os.utime(old_models, (now - 90000, now - 90000))

        fresh_models = base / "dsh_models_fresh"
        fresh_models.mkdir()
        os.utime(fresh_models, (now - 3600, now - 3600))

        old_companion = base / "dsh_companion_old.yml"
        old_companion.write_text("old", encoding="utf-8")
        os.utime(old_companion, (now - 90000, now - 90000))

        fresh_add = base / "dsh_add_dirs_fresh.yml"
        fresh_add.write_text("fresh", encoding="utf-8")
        os.utime(fresh_add, (now - 100, now - 100))

        unrelated = base / "keep_me.txt"
        unrelated.write_text("keep", encoding="utf-8")
        os.utime(unrelated, (now - 200000, now - 200000))

        def fake_alive(pid: int) -> bool:
            return pid in {os.getpid(), 888882}

        with patch.object(mcp_server, "_is_pid_alive", side_effect=fake_alive):
            stats = mcp_server._cleanup_orphan_temp_dirs(base, now=now)

        self.assertEqual(stats["runtime_dirs"], 1)
        self.assertEqual(stats["legacy_items"], 2)
        self.assertFalse(dead_dir.exists())
        self.assertTrue(live_dir.exists())
        self.assertTrue(mocked_live_dir.exists())
        self.assertFalse(old_models.exists())
        self.assertTrue(fresh_models.exists())
        self.assertFalse(old_companion.exists())
        self.assertTrue(fresh_add.exists())
        self.assertTrue(unrelated.exists())

    def test_exception_paths_clean_up_temp_patches_and_binding_tmp(self) -> None:
        base = self.tmp_path / "exc_temp"
        base.mkdir()
        rt = mcp_server._RuntimeTempRoot(base_dir=base)
        try:
            host = mcp_server.DshCompanionHost(
                cwd=self.tmp_path,
                dsh_argv=["nonexistent_dsh_bin"],
                runtime_temp=rt,
            )
            with patch.object(mcp_server.subprocess, "Popen", side_effect=OSError("spawn failed")):
                with self.assertRaises(OSError):
                    host.start()
            root = rt.ensure_dir()
            self.assertEqual(list(root.glob("dsh_companion_*.yml")), [])

            worker = mcp_server.DshSdkWorker(
                task_id="tsk-exc",
                session_id="session-minimal-00000000-0000-0000-0000-000000000001",
                resumed_from_disk=False,
                agent_mode="minimal",
                reasoning_effort="low",
                provider=mcp_server.DEFAULT_PROVIDER,
                model=mcp_server.DEFAULT_MODEL,
                mode="workspace-write",
                is_write_task=True,
                cwd=self.tmp_path,
                add_dirs=[str(self.tmp_path)],
                label=None,
                repo_root=self.tmp_path,
                log_dir=self.tmp_path / "logs",
                dsh_argv=["nonexistent_dsh_bin"],
                runtime_temp=rt,
            )
            try:
                with patch.object(mcp_server.subprocess, "Popen", side_effect=OSError("spawn failed")):
                    with self.assertRaises(OSError):
                        worker.start()
                self.assertEqual(list(root.glob("dsh_add_dirs_*.yml")), [])

                # Binding .tmp cleanup when replace fails
                with patch.object(Path, "replace", side_effect=OSError("locked")):
                    worker.start_turn("hello")
                sessions_dir = self.tmp_path / "logs" / "sessions"
                self.assertEqual(list(sessions_dir.glob("*.tmp")), [])
            finally:
                worker.close(graceful=False)
        finally:
            rt.cleanup()

    def test_readonly_roles_skip_workspace_snapshot_and_binding_dedup(self) -> None:
        log_dir = self.tmp_path / "logs"
        rt = mcp_server._RuntimeTempRoot(base_dir=self.tmp_path / "rt")
        try:
            ro_worker = mcp_server.DshSdkWorker(
                task_id="tsk-ro",
                session_id="session-minimal-00000000-0000-0000-0000-000000000002",
                resumed_from_disk=False,
                agent_mode="minimal",
                reasoning_effort="low",
                provider=mcp_server.DEFAULT_PROVIDER,
                model=mcp_server.DEFAULT_MODEL,
                mode="danger-full-access",
                is_write_task=False,  # recon / verify
                cwd=self.tmp_path,
                add_dirs=[],
                label=None,
                repo_root=self.tmp_path,
                log_dir=log_dir,
                dsh_argv=["fake"],
                runtime_temp=rt,
            )
            with (
                patch.object(mcp_server, "_workspace_state", return_value=None) as ws_mock,
                patch.object(ro_worker, "_rpc_call", return_value={}),
                patch.object(threading.Thread, "start"),
            ):
                ro_worker.start_turn("first")
                self.assertEqual(ws_mock.call_count, 0)
                binding = log_dir / "sessions" / f"{ro_worker.session_id}.json"
                self.assertTrue(binding.is_file())
                with patch.object(Path, "replace") as replace_mock:
                    ro_worker.start_turn("second")
                    self.assertEqual(replace_mock.call_count, 0)
            ro_worker.close(graceful=False)

            rw_worker = mcp_server.DshSdkWorker(
                task_id="tsk-rw",
                session_id="session-minimal-00000000-0000-0000-0000-000000000003",
                resumed_from_disk=False,
                agent_mode="minimal",
                reasoning_effort="low",
                provider=mcp_server.DEFAULT_PROVIDER,
                model=mcp_server.DEFAULT_MODEL,
                mode="danger-full-access",
                is_write_task=True,
                cwd=self.tmp_path,
                add_dirs=[],
                label=None,
                repo_root=self.tmp_path,
                log_dir=log_dir,
                dsh_argv=["fake"],
                runtime_temp=rt,
            )
            with (
                patch.object(mcp_server, "_workspace_state", return_value=None) as ws_mock,
                patch.object(rw_worker, "_rpc_call", return_value={}),
                patch.object(threading.Thread, "start"),
            ):
                rw_worker.start_turn("write")
                self.assertEqual(ws_mock.call_count, 1)
            rw_worker.close(graceful=False)
        finally:
            rt.cleanup()

    def test_gc_log_dir_enforces_age_count_size_and_protects_active(self) -> None:
        log_dir = self.tmp_path / "logs"
        sessions_dir = log_dir / "sessions"
        sessions_dir.mkdir(parents=True)
        (log_dir / ".gdignore").write_text("", encoding="utf-8")
        now = time.time()

        def make_file(p: Path, size: int, age_sec: float) -> Path:
            p.write_bytes(b"a" * size)
            os.utime(p, (now - age_sec, now - age_sec))
            return p

        rt = mcp_server._RuntimeTempRoot(base_dir=self.tmp_path / "rt")
        manager = mcp_server.DshSubagentManager(
            repo_root=self.tmp_path,
            log_dir=log_dir,
            log_max_age_days=7.0,
            log_max_mb=0.0,
            log_max_files=0,
            cleanup_orphans=False,
            runtime_temp=rt,
        )
        old_log = make_file(log_dir / "20260101_000000_old.jsonl", 100, 10 * 86400)
        mid_log = make_file(log_dir / "20260102_000000_mid.jsonl", 1024, 3600)
        new_log = make_file(log_dir / "20260103_000000_new.jsonl", 512, 1500)
        fresh_other_log = make_file(log_dir / "20260105_000000_other.jsonl", 256, 60)
        active_log = make_file(log_dir / "20260104_000000_active.jsonl", 2048, 20 * 86400)
        active_rep = make_file(log_dir / "20260104_000000_active.report.md", 128, 20 * 86400)
        cached_log = make_file(log_dir / "20260104_000000_cached.jsonl", 512, 20 * 86400)
        cached_rep = make_file(log_dir / "20260104_000000_cached.report.md", 64, 20 * 86400)

        old_sess = make_file(sessions_dir / "session-old.json", 64, 10 * 86400)
        fresh_other_sess = make_file(sessions_dir / "session-other.json", 64, 60)
        active_sess = make_file(sessions_dir / "session-active.json", 64, 20 * 86400)
        orphan_tmp = make_file(sessions_dir / "session-x.abcd.tmp", 64, 120)
        fresh_tmp = make_file(sessions_dir / "session-y.efgh.tmp", 64, 10)
        try:
            active_worker = SimpleNamespace(
                session_id="session-active",
                log_path=active_log,
                report_path=active_rep,
                stderr_log_path=log_dir / "20260104_000000_active.stderr.log",
            )
            cached_report = SimpleNamespace(
                session_id="session-cached",
                log_path=str(cached_log),
            )
            with manager._lock:
                manager._workers["tsk-act"] = active_worker  # type: ignore[assignment]
                manager._results["tsk-cac"] = (time.monotonic() + 3600.0, cached_report)  # type: ignore[assignment]

            # 1) Age limit + orphan .tmp; protects active, _results cached files, and recent cross-process files
            stats = manager._gc_log_dir(now=now)
            self.assertFalse(old_log.exists())
            self.assertFalse(old_sess.exists())
            self.assertFalse(orphan_tmp.exists())
            self.assertTrue(fresh_tmp.exists())
            self.assertTrue(fresh_other_log.exists())
            self.assertTrue(fresh_other_sess.exists())
            self.assertTrue(cached_log.exists())
            self.assertTrue(cached_rep.exists())
            self.assertTrue(active_log.exists())
            self.assertTrue(active_rep.exists())
            self.assertTrue(active_sess.exists())
            self.assertTrue((log_dir / ".gdignore").exists())
            self.assertEqual(stats["removed_logs"], 1)
            self.assertEqual(stats["removed_sessions"], 1)
            self.assertEqual(stats["removed_tmp"], 1)

            # 2) File count limit (keep protected active/cached/fresh + newest = 6 files)
            manager.log_max_files = 6
            stats2 = manager._gc_log_dir(now=now)
            self.assertFalse(mid_log.exists())
            self.assertTrue(new_log.exists())
            self.assertTrue(fresh_other_log.exists())
            self.assertTrue(cached_log.exists())
            self.assertTrue(active_log.exists())
            self.assertEqual(stats2["removed_logs"], 1)

            # 3) Size limit (protected files alone > 0.0005 MB, so eligible new_log gets removed)
            manager.log_max_files = 0
            manager.log_max_mb = 2200 / (1024 * 1024)
            stats3 = manager._gc_log_dir(now=now)
            self.assertFalse(new_log.exists())
            self.assertTrue(fresh_other_log.exists())
            self.assertTrue(cached_log.exists())
            self.assertTrue(active_log.exists())
            self.assertEqual(stats3["removed_logs"], 1)
        finally:
            with manager._lock:
                manager._workers.clear()
                manager._results.clear()
            manager.shutdown_all()
            rt.cleanup()

    def test_trace_tail_reverse_large_file_utf8_and_ok_pairing(self) -> None:
        log = self.tmp_path / "large_trace.jsonl"
        with log.open("w", encoding="utf-8") as fp:
            # Write > 300 KB of events with multi-byte UTF-8 text to cross 64 KB chunk boundaries.
            pad = "中文测试内容_" * 40
            for i in range(900):
                ev = {
                    "method": "session.event",
                    "params": {
                        "event": {
                            "type": "tool/call",
                            "data": {"callId": f"c{i}", "name": "bash", "arguments": {"description": f"step-{i}-{pad[:30]}", "command": f"echo {i}"}},
                        }
                    },
                }
                fp.write(json.dumps(ev, ensure_ascii=False) + "\n")
                res = {
                    "method": "session.event",
                    "params": {
                        "event": {
                            "type": "tool/result",
                            "data": {"callId": f"c{i}", "isError": (i % 7 == 0), "content": pad},
                        }
                    },
                }
                fp.write(json.dumps(res, ensure_ascii=False) + "\n")
        self.assertGreater(log.stat().st_size, mcp_server.TRACE_TAIL_REVERSE_THRESHOLD_BYTES)

        trace = mcp_server._read_task_trace("t-big", log, mode="tail", limit=6, max_chars=8000)
        self.assertTrue(trace["scan_partial"])
        self.assertTrue(trace["truncated"])
        self.assertEqual(trace["returned"], 6)
        self.assertLess(trace["total_events"], 1800)
        calls = [ev for ev in trace["events"] if ev["type"] == "tool/call"]
        self.assertEqual([c["call_id"] for c in calls], ["c897", "c898", "c899"])
        for c in calls:
            idx = int(c["call_id"][1:])
            self.assertIs(c["ok"], idx % 7 != 0)
            self.assertIn(f"step-{idx}-中文", c["args_preview"])

    def test_same_session_reuse_rotates_jsonl_and_matches_report_basename(self) -> None:
        log_dir = self.tmp_path / "reuse_logs"
        rt = mcp_server._RuntimeTempRoot(base_dir=self.tmp_path / "rt")
        manager = mcp_server.DshSubagentManager(
            repo_root=self.tmp_path,
            log_dir=log_dir,
            use_companion=False,
            dsh_bin=str(Path(__file__).resolve()),
            cleanup_orphans=False,
            runtime_temp=rt,
        )
        try:
            # Verify via a real fake worker using start_task reuse path
            sid = "session-minimal-00000000-0000-0000-0000-000000000009"
            worker = mcp_server.DshSdkWorker(
                task_id="tsk-first",
                session_id=sid,
                resumed_from_disk=False,
                agent_mode="minimal",
                reasoning_effort=mcp_server.DEFAULT_EFFORT,
                provider=mcp_server.DEFAULT_PROVIDER,
                model=mcp_server.DEFAULT_MODEL,
                mode="read-only",
                is_write_task=False,
                cwd=self.tmp_path,
                add_dirs=[],
                label=None,
                repo_root=self.tmp_path,
                log_dir=log_dir,
                dsh_argv=["fake"],
                runtime_temp=rt,
            )
            old_log_path = worker.log_path
            worker.status = "completed"
            worker.finished_at = time.monotonic()
            with manager._lock:
                manager._workers["tsk-first"] = worker
                manager._session_index[sid] = "tsk-first"

            with (
                patch.object(worker, "is_alive", return_value=True),
                patch.object(worker, "start_turn"),
            ):
                new_tid = manager.start_task(task="round 2", session_id=sid, mode="read-only")

            self.assertNotEqual(new_tid, "tsk-first")
            old_report = manager.get_task("tsk-first")
            self.assertEqual(Path(old_report.log_path), old_log_path)
            self.assertNotEqual(worker.log_path, old_log_path)
            self.assertTrue(worker.log_path.is_file())
            self.assertEqual(worker.log_path.stem, worker.report_path.name.removesuffix(".report.md"))
        finally:
            worker.close(graceful=False)
            with manager._lock:
                manager._workers.clear()
            manager.shutdown_all()
            rt.cleanup()

    def test_parse_args_log_retention_defaults_and_env(self) -> None:
        env = {
            "DSH_LOG_MAX_AGE_DAYS": "3.5",
            "DSH_LOG_MAX_MB": "50",
            "DSH_LOG_MAX_FILES": "42",
        }
        with patch.dict(os.environ, env, clear=False):
            ns = mcp_server.parse_args([])
        self.assertEqual(ns.log_max_age_days, 3.5)
        self.assertEqual(ns.log_max_mb, 50.0)
        self.assertEqual(ns.log_max_files, 42)


class McpSchemaAndValidationTests(unittest.TestCase):
    def _make_handler(self) -> tuple[mcp_server.DshSubagentManager, mcp_server.McpProtocolHandler, Path]:
        tmp = tempfile.TemporaryDirectory(prefix="dsh_schema_test_")
        self.addCleanup(tmp.cleanup)
        td = Path(tmp.name)
        manager = mcp_server.DshSubagentManager(
            repo_root=td,
            log_dir=td / "logs",
            use_companion=False,
            cleanup_orphans=False,
        )
        self.addCleanup(manager.shutdown_all)
        handler = mcp_server.McpProtocolHandler(manager)
        self.addCleanup(handler.shutdown)
        return manager, handler, td

    def test_all_tool_schemas_are_flat_strict_and_documented(self) -> None:
        forbidden_keywords = {"anyOf", "oneOf", "allOf", "not", "const", "if", "then", "else"}

        def walk_no_forbidden(node: object, path: str) -> None:
            if isinstance(node, dict):
                bad = forbidden_keywords.intersection(node.keys())
                self.assertFalse(bad, f"{path} contains non-flat schema keywords: {sorted(bad)}")
                for k, v in node.items():
                    walk_no_forbidden(v, f"{path}.{k}")
            elif isinstance(node, list):
                for idx, item in enumerate(node):
                    walk_no_forbidden(item, f"{path}[{idx}]")

        for tool in mcp_server.TOOL_DEFINITIONS:
            name = tool["name"]
            schema = tool["inputSchema"]
            walk_no_forbidden(schema, name)
            self.assertEqual(schema.get("type"), "object", name)
            self.assertIs(schema.get("additionalProperties"), False, f"{name} missing additionalProperties=False")
            for prop_name, prop_schema in schema.get("properties", {}).items():
                self.assertTrue(
                    isinstance(prop_schema.get("description"), str) and prop_schema["description"].strip(),
                    f"{name}.properties.{prop_name} missing description",
                )
                if prop_schema.get("type") == "array" and isinstance(prop_schema.get("items"), dict):
                    items = prop_schema["items"]
                    if items.get("type") == "object":
                        self.assertIs(
                            items.get("additionalProperties"),
                            False,
                            f"{name}.properties.{prop_name}.items missing additionalProperties=False",
                        )
                        for sub_name, sub_schema in items.get("properties", {}).items():
                            self.assertTrue(
                                isinstance(sub_schema.get("description"), str) and sub_schema["description"].strip(),
                                f"{name}.properties.{prop_name}.items.properties.{sub_name} missing description",
                            )

    def test_unknown_arguments_rejected_before_required_checks_across_tools(self) -> None:
        _, handler, _ = self._make_handler()
        cases = (
            ("dsh_spawn", {"prompt": "do work", "role": "implement"}, "prompt", "task"),
            ("dsh_run", {"instruction": "do work"}, "instruction", "task"),
            ("dsh_wait", {"task_ids": ["tsk-1"], "all": True}, "all", "wait_all"),
            ("dsh_approve", {"task_id": "tsk-1", "request_id": "req-1", "decision": "allow", "extra": 1}, "extra", "wait"),
            ("dsh_answer", {"task_id": "tsk-1", "request_id": "req-1", "answer": "yes"}, "answer", "answers"),
            ("dsh_manage", {"action": "list", "mode": "tail"}, "mode", "trace_mode"),
            ("dsh_changes", {"task_id": "tsk-1", "file": "a.py"}, "file", "path"),
        )
        for tool_name, args, bad_key, expected_allowed in cases:
            with self.subTest(tool=tool_name, bad_key=bad_key):
                with self.assertRaises(mcp_server.McpParamError) as ctx:
                    handler.validate_tool_call(tool_name, args)
                msg = str(ctx.exception)
                self.assertIn(bad_key, msg)
                self.assertIn(expected_allowed, msg)

    def test_answer_items_and_blank_session_id_validation(self) -> None:
        _, handler, _ = self._make_handler()
        with self.assertRaises(mcp_server.McpParamError) as ctx:
            handler.validate_tool_call(
                "dsh_answer",
                {"task_id": "tsk-1", "request_id": "req-1", "answers": [{"question_id": "q1", "selected": ["A"]}]},
            )
        self.assertIn("question_id", str(ctx.exception))

        with self.assertRaises(mcp_server.McpParamError):
            handler.validate_tool_call(
                "dsh_answer",
                {"task_id": "tsk-1", "request_id": "req-1", "answers": [{"id": "q1", "selected": "A"}]},
            )

        with self.assertRaises(mcp_server.McpParamError):
            handler.validate_tool_call("dsh_spawn", {"task": "hello", "session_id": "   "})

    def test_optional_null_int_and_bool_fall_back_to_defaults_in_call_tool(self) -> None:
        manager, handler, _ = self._make_handler()
        fake_worker = unittest.mock.MagicMock()
        fake_report = unittest.mock.MagicMock()
        fake_report.status = "completed"
        fake_report.task_id = "tsk-null"
        fake_report.session_id = "sess-null"
        fake_report.format_report.return_value = "ok"

        with patch.object(manager, "get_worker", return_value=fake_worker), \
             patch.object(manager, "wait_tasks", return_value=[fake_report]) as mock_wait, \
             patch.object(manager, "get_task", return_value=fake_report), \
             patch.object(manager, "get_trace", return_value="{}") as mock_trace, \
             patch.object(manager, "get_changes", return_value="summary") as mock_changes:
            _, is_err = handler.call_tool(
                "dsh_approve",
                {"task_id": "tsk-null", "request_id": "req-1", "decision": "allow", "wait": None, "timeout_sec": None},
            )
            self.assertFalse(is_err)
            mock_wait.assert_called_once()
            self.assertEqual(mock_wait.call_args.kwargs["timeout_sec"], 900)

            mock_wait.reset_mock()
            _, is_err = handler.call_tool(
                "dsh_answer",
                {
                    "task_id": "tsk-null",
                    "request_id": "req-2",
                    "cancelled": None,
                    "wait": None,
                    "timeout_sec": None,
                    "answers": [{"id": "q1", "selected": ["A"]}],
                },
            )
            self.assertFalse(is_err)
            mock_wait.assert_called_once()
            self.assertEqual(mock_wait.call_args.kwargs["timeout_sec"], 900)

            _, is_err = handler.call_tool(
                "dsh_manage",
                {"action": "trace", "task_id": "tsk-null", "limit": None, "max_chars": None},
            )
            self.assertFalse(is_err)
            self.assertEqual(mock_trace.call_args.kwargs["limit"], mcp_server.DEFAULT_TRACE_LIMIT)
            self.assertEqual(mock_trace.call_args.kwargs["max_chars"], mcp_server.DEFAULT_TRACE_MAX_CHARS)

            _, is_err = handler.call_tool(
                "dsh_changes",
                {"task_id": "tsk-null", "max_chars": None},
            )
            self.assertFalse(is_err)
            self.assertEqual(mock_changes.call_args.kwargs["max_chars"], 12000)

    def test_p0_p1_compatibility_fixes(self) -> None:
        manager, handler, _ = self._make_handler()

        # M1: Protocol version negotiation includes 2025-11-25 and falls back to latest supported
        self.assertEqual(
            handler.handle_initialize({"protocolVersion": "2025-11-25"})["protocolVersion"],
            "2025-11-25",
        )
        self.assertEqual(
            handler.handle_initialize({"protocolVersion": "2099-01-01"})["protocolVersion"],
            mcp_server.DEFAULT_PROTOCOL_VERSION,
        )
        self.assertEqual(mcp_server.DEFAULT_PROTOCOL_VERSION, "2025-11-25")

        # H1: explicit null for provider/model/reasoning_effort allowed (both fresh and resume)
        _, clean = handler.validate_tool_call(
            "dsh_spawn",
            {"task": "hi", "provider": None, "model": None, "reasoning_effort": None},
        )
        self.assertIsNone(clean["provider"])
        with self.assertRaises(mcp_server.McpParamError):
            handler.validate_tool_call("dsh_spawn", {"task": "hi", "provider": ""})
        with self.assertRaises(mcp_server.McpParamError):
            handler.validate_tool_call("dsh_spawn", {"task": "hi", "model": "   "})

        # H2: dsh_answer requires non-empty answers when cancelled!=true and strips custom: null
        for bad in (
            {"task_id": "tsk-1", "request_id": "req-1"},
            {"task_id": "tsk-1", "request_id": "req-1", "answers": None},
            {"task_id": "tsk-1", "request_id": "req-1", "answers": []},
            {"task_id": "tsk-1", "request_id": "req-1", "cancelled": False, "answers": []},
        ):
            with self.assertRaises(mcp_server.McpParamError):
                handler.validate_tool_call("dsh_answer", bad)
        # cancelled=True allows omitted answers
        handler.validate_tool_call("dsh_answer", {"task_id": "tsk-1", "request_id": "req-1", "cancelled": True})
        _, cleaned_ans = handler.validate_tool_call(
            "dsh_answer",
            {
                "task_id": "tsk-1",
                "request_id": "req-1",
                "answers": [{"id": "q1", "selected": ["A"], "custom": None}],
            },
        )
        self.assertNotIn("custom", cleaned_ans["answers"][0])

        # H2: call_tool defensively strips custom: null even if called directly
        fake_worker = unittest.mock.MagicMock()
        fake_report = unittest.mock.MagicMock()
        fake_report.status = "completed"
        fake_report.format_report.return_value = "ok"
        with patch.object(manager, "get_worker", return_value=fake_worker), \
             patch.object(manager, "get_task", return_value=fake_report):
            _, is_err = handler.call_tool(
                "dsh_answer",
                {
                    "task_id": "tsk-1",
                    "request_id": "req-1",
                    "wait": False,
                    "answers": [{"id": "q1", "selected": ["A"], "custom": None}],
                },
            )
            self.assertFalse(is_err)
            sent_answers = fake_worker.respond_question.call_args.args[1]
            self.assertNotIn("custom", sent_answers[0])

        # M4: notifications/progress emits strictly increasing sequence even when steps do not change
        emitted: list[tuple[str | int, int, str]] = []
        with patch.object(manager, "start_task", return_value="tsk-p"), \
             patch.object(manager, "wait_tasks") as mock_wait:
            def _fake_wait(*_a: Any, on_progress: Any = None, **_kw: Any) -> list[Any]:
                on_progress(1, "tick1")
                on_progress(1, "tick2")
                on_progress(0, "tick3")
                return [fake_report]
            mock_wait.side_effect = _fake_wait
            handler.call_tool(
                "dsh_run",
                {"task": "x"},
                progress_token="tok-seq",
                emit_progress=lambda t, p, m: emitted.append((t, p, m)),
            )
        self.assertEqual([p for _, p, _ in emitted], [1, 2, 3])

        # M6: read-only git env sets GIT_OPTIONAL_LOCKS=0
        self.assertEqual(mcp_server._git_readonly_env().get("GIT_OPTIONAL_LOCKS"), "0")

        # H5: Windows ctypes signatures configured when running on nt
        if os.name == "nt":
            k32 = mcp_server._get_win_kernel32()
            self.assertIsNotNone(k32.OpenProcess.restype)
            self.assertEqual(len(k32.OpenProcess.argtypes), 3)
            self.assertTrue(mcp_server._is_pid_alive(os.getpid()))
            self.assertFalse(mcp_server._is_pid_alive(0))

        # H4: POSIX _kill_process_tree invokes os.killpg
        fake_proc = unittest.mock.MagicMock()
        fake_proc.poll.side_effect = [None, 0]
        fake_proc.pid = 4242
        with patch.object(mcp_server.os, "name", "posix"), \
             patch.object(mcp_server.os, "getpgid", return_value=4242, create=True) as mock_getpgid, \
             patch.object(mcp_server.os, "killpg", create=True) as mock_killpg, \
             patch.object(mcp_server.signal, "SIGKILL", 9, create=True):
            mcp_server._kill_process_tree(fake_proc)
            mock_getpgid.assert_called_once_with(4242)
            mock_killpg.assert_called_once_with(4242, 9)

        # M7: child_tmp uses short "t" subdir; darwin >64 chars skips overriding TMPDIR
        with tempfile.TemporaryDirectory() as td:
            rt = mcp_server._RuntimeTempRoot(
                base_dir=Path(td) / "very_long_base_dir_for_darwin_socket_limit_check_123456"
            )
            try:
                self.assertEqual(rt.ensure_child_tmp().name, "t")
                env_posix: dict[str, str] = {}
                with patch.object(mcp_server.os, "name", "posix"), \
                     patch.object(mcp_server.sys, "platform", "darwin"):
                    mcp_server._apply_child_temp_env(env_posix, rt)
                self.assertNotIn("TMPDIR", env_posix)
            finally:
                rt.cleanup()

    def test_workspace_delta_empty_repo_initial_commit_and_utf8(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            repo = Path(td) / "empty_init_repo"
            repo.mkdir()
            subprocess.check_call(["git", "init"], cwd=repo, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            subprocess.check_call(["git", "config", "user.email", "test@example.com"], cwd=repo)
            subprocess.check_call(["git", "config", "user.name", "Test"], cwd=repo)
            before = mcp_server._workspace_state(repo)
            self.assertIsNotNone(before)
            assert before is not None
            self.assertIsNone(before.head)

            f = repo / "中文文件.txt"
            f.write_text("hello world\n", encoding="utf-8")
            subprocess.check_call(["git", "add", "."], cwd=repo)
            subprocess.check_call(["git", "commit", "-m", "initial"], cwd=repo, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            after = mcp_server._workspace_state(repo)
            self.assertIsNotNone(after)
            assert after is not None
            self.assertIsNotNone(after.head)

            delta = mcp_server._workspace_delta(before, after)
            self.assertEqual(len(delta), 1)
            self.assertEqual(delta[0]["path"], "中文文件.txt")
            self.assertEqual(delta[0]["action"], "added")
            # Ensure UTF-8 JSON encoding never hits surrogate issues
            json.dumps(delta, ensure_ascii=False).encode("utf-8")

    def test_http_origin_chunked_delete_and_cancel_notification(self) -> None:
        manager, handler, _ = self._make_handler()
        server = mcp_server.McpHttpServer(
            handler,
            host="127.0.0.1",
            port=0,
            token="secret-tok",
            sse_keepalive_sec=0.2,
            sse_delay_sec=0.5,
        )
        t = threading.Thread(target=server._httpd.serve_forever, daemon=True)
        t.start()
        try:
            def _req(
                method: str,
                path: str,
                body: bytes | None = None,
                headers: dict[str, str] | None = None,
                timeout: float = 5.0,
            ) -> tuple[int, dict[str, str], bytes]:
                conn = http.client.HTTPConnection("127.0.0.1", server.port, timeout=timeout)
                try:
                    conn.request(method, path, body=body, headers=headers or {})
                    resp = conn.getresponse()
                    return resp.status, {k.lower(): v for k, v in resp.getheaders()}, resp.read()
                finally:
                    conn.close()

            auth = {"Authorization": "Bearer secret-tok"}
            # Origin validation (DNS rebinding guard)
            st, _, _ = _req("POST", "/mcp", b"{}", {**auth, "Origin": "https://evil.example"})
            self.assertEqual(st, 403)
            st, _, _ = _req("GET", "/mcp", headers={**auth, "Origin": "https://evil.example"})
            self.assertEqual(st, 403)
            st, hdrs, _ = _req("GET", "/mcp", headers={**auth, "Origin": "http://127.0.0.1:3000"})
            self.assertEqual(st, 405)
            self.assertIn("DELETE", hdrs.get("allow", ""))

            # DELETE /mcp
            st, _, _ = _req("DELETE", "/mcp")
            self.assertEqual(st, 401)
            st, _, _ = _req("DELETE", "/mcp", headers={**auth, "Origin": "https://evil.example"})
            self.assertEqual(st, 403)
            st, _, _ = _req("DELETE", "/mcp", headers=auth)
            self.assertEqual(st, 204)

            # Chunked Transfer-Encoding POST /mcp
            payload = json.dumps({"jsonrpc": "2.0", "id": 10, "method": "ping"}).encode("utf-8")
            part1, part2 = payload[:12], payload[12:]
            chunked_body = (
                f"{len(part1):x}\r\n".encode("ascii") + part1 + b"\r\n"
                + f"{len(part2):x}\r\n".encode("ascii") + part2 + b"\r\n"
                + b"0\r\n\r\n"
            )
            st, _, data = _req(
                "POST",
                "/mcp",
                chunked_body,
                {**auth, "Content-Type": "application/json", "Transfer-Encoding": "chunked"},
            )
            self.assertEqual(st, 200)
            self.assertEqual(json.loads(data.decode("utf-8"))["id"], 10)

            # In-flight request registration & notifications/cancelled in HTTP mode
            started = threading.Event()
            cancelled_seen = threading.Event()

            def _slow_wait(*_a: Any, interrupt: threading.Event | None = None, **_kw: Any) -> list[Any]:
                started.set()
                assert interrupt is not None
                if interrupt.wait(timeout=5.0):
                    cancelled_seen.set()
                rep = unittest.mock.MagicMock()
                rep.status = "cancelled"
                rep.format_report.return_value = "cancelled"
                return [rep]

            with patch.object(manager, "start_task", return_value="tsk-http-c"), \
                 patch.object(manager, "wait_tasks", side_effect=_slow_wait), \
                 patch.object(manager, "cancel_task"):
                holder: dict[str, Any] = {}

                def _call_long() -> None:
                    req = json.dumps({
                        "jsonrpc": "2.0",
                        "id": "req-http-cancel",
                        "method": "tools/call",
                        "params": {"name": "dsh_run", "arguments": {"task": "slow"}},
                    }).encode("utf-8")
                    holder["resp"] = _req("POST", "/mcp", req, {**auth, "Content-Type": "application/json"})

                wt = threading.Thread(target=_call_long)
                wt.start()
                self.assertTrue(started.wait(timeout=3.0))

                # Duplicate in-flight id returns -32600
                dup = json.dumps({
                    "jsonrpc": "2.0",
                    "id": "req-http-cancel",
                    "method": "tools/call",
                    "params": {"name": "dsh_models", "arguments": {}},
                }).encode("utf-8")
                st, _, data = _req("POST", "/mcp", dup, {**auth, "Content-Type": "application/json"})
                self.assertEqual(st, 200)
                self.assertEqual(json.loads(data.decode("utf-8"))["error"]["code"], -32600)

                # Cancel notification triggers interrupt
                cancel_notif = json.dumps({
                    "jsonrpc": "2.0",
                    "method": "notifications/cancelled",
                    "params": {"requestId": "req-http-cancel"},
                }).encode("utf-8")
                st, _, _ = _req("POST", "/mcp", cancel_notif, {**auth, "Content-Type": "application/json"})
                self.assertEqual(st, 202)
                self.assertTrue(cancelled_seen.wait(timeout=3.0))
                wt.join(timeout=3.0)
                self.assertFalse(wt.is_alive())
        finally:
            server.shutdown()
            t.join(timeout=3.0)
            server.close()


if __name__ == "__main__":
    unittest.main()
