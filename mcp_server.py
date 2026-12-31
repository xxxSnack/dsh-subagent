#!/usr/bin/env python3
"""《魔法人生》DeepSeek Harness (`dsh`) 原生 MCP 子代理服务端（仅依赖 Python 标准库）。

通过常驻或按需托管 `dsh --profile sdk-preset`（JSON-RPC stdio）子进程，为 Antigravity 与 Codex
提供接近原生子代理的 MCP 工具：
- `dsh_run`：同步派发（或复用会话）并阻塞至完成或触发交互中断；
- `dsh_spawn` / `dsh_wait`：异步并发扇出多个只读 worker（或 1 写 + N 只读）并阻塞等待结果；
- `dsh_approve` / `dsh_answer`：原地放行权限审批（`approval/request`）或回答提问（`user-question/ask`）并继续运行；
- `dsh_manage`：查询、取消运行中的 worker 或查看队列与写锁指标（运行期查询启用冷却防轮询）；
- `dsh_changes`：旁路提取单个任务改动的文件、多语言符号摘要（Python/GDScript/Rust/JS/TS/Go/Java/Kotlin/C#/Swift/Scala/C/C++/Ruby/PHP/Lua/Shell）与按符号过滤的局部 diff。

核心保障：
- 严格单写互斥锁：同一时刻仅允许 1 个修改任务运行，期间仅允许并发派发 `read-only` 任务；
- 上下文隔离与零干涉：不干涉 `dsh` 原生执行流程；完整事件流落盘 `.jsonl`、最终正文另存 `.report.md`，
  MCP 返回体仅含紧凑元数据（含 Token 细分与读写进度）和自然语言最终汇报。
"""

from __future__ import annotations

import argparse
import atexit
import ctypes
import ctypes.wintypes
import difflib
from collections import deque
from collections.abc import Callable, Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import hmac
import io
import json
import os
import queue
import re
import secrets
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import threading
import time
import uuid
from concurrent.futures import Future, ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, NamedTuple
from urllib.parse import urlparse

if __package__:
    from .model_config import ModelCatalog
elif sys.flags.safe_path:
    # Codex launches this script with -I, which omits its own directory.
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    try:
        from model_config import ModelCatalog
    finally:
        sys.path.pop(0)
else:
    from model_config import ModelCatalog

_THIS_DIR = Path(__file__).resolve().parent
REPO_ROOT = Path.cwd().resolve()
TASKS_ROOT_DIR = _THIS_DIR / "logs"
DEFAULT_LOG_DIR = _THIS_DIR / "logs"


def _git_readonly_env() -> dict[str, str]:
    # why: 禁用只读 Git 查询的可选 index 刷新锁，避免与 IDE 或并发任务抢占 .git/index.lock。
    env = os.environ.copy()
    env["GIT_OPTIONAL_LOCKS"] = "0"
    return env


def _detect_git_root(path: Path) -> Path | None:
    """Detect the Git repository top-level for a given working directory."""
    try:
        out = subprocess.check_output(
            ["git", "rev-parse", "--show-toplevel"],
            cwd=path,
            env=_git_readonly_env(),
            stdin=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=5,
        )
        text = out.decode("utf-8", errors="replace").strip()
        if text:
            p = Path(text).resolve()
            if p.is_dir():
                return p
    except Exception:
        pass
    return None


def resolve_dsh_argv(explicit: str | None = None) -> list[str]:
    """解析 `dsh` 可执行命令；Windows 下优先选择 `.cmd/.exe/.bat` 而非无后缀 POSIX 脚本。"""
    if explicit:
        lower = explicit.lower()
        if lower.endswith(".ps1"):
            return [
                "powershell",
                "-NoProfile",
                "-ExecutionPolicy",
                "Bypass",
                "-File",
                explicit,
            ]
        if lower.endswith(".py"):
            return [sys.executable, explicit]
        return [explicit]

    candidates = ("dsh.cmd", "dsh.exe", "dsh.bat", "dsh") if os.name == "nt" else ("dsh",)
    for name in candidates:
        found = shutil.which(name)
        if found:
            if found.lower().endswith(".ps1"):
                return [
                    "powershell",
                    "-NoProfile",
                    "-ExecutionPolicy",
                    "Bypass",
                    "-File",
                    found,
                ]
            return [found]

    raise FileNotFoundError(
        "未找到 dsh 可执行文件。请先确认 PATH 中已安装 DeepSeek Harness (`dsh`)，"
        "或通过 --dsh-bin 指定路径。"
    )


_DSH_LAUNCH_CACHE_LOCK = threading.Lock()
_DSH_LAUNCH_CACHE: tuple[str, list[str], dict[str, str]] | None = None


def _unwrap_dsh_cmd(cmd_path: str) -> tuple[list[str], dict[str, str]] | None:
    """在 Windows 下识别标准 Electron dsh.cmd 包装脚本，直接启动目标可执行文件以省去 cmd.exe 层。"""
    if os.name != "nt" or not cmd_path.lower().endswith(".cmd"):
        return None
    p = Path(cmd_path)
    if not p.is_file():
        return None
    try:
        text = p.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None
    if "ELECTRON_RUN_AS_NODE=1" not in text:
        return None
    match = re.search(
        r'"%~dp0([^"]+DeepSeek Harness\.exe)"\s+(--expose-internals)\s+"%~dp0([^"]+cli\.js)"',
        text,
        flags=re.IGNORECASE,
    )
    if not match:
        return None
    base_dir = p.resolve().parent
    exe_path = (base_dir / match.group(1)).resolve()
    cli_path = (base_dir / match.group(3)).resolve()
    if not exe_path.is_file() or not cli_path.exists():
        return None
    return [str(exe_path), match.group(2), str(cli_path)], {"ELECTRON_RUN_AS_NODE": "1"}


def _prepare_dsh_command(explicit: str | None = None) -> tuple[list[str], dict[str, str]]:
    """解析并缓存 dsh 启动命令与附加环境变量，自动对标准 dsh.cmd 去壳。"""
    global _DSH_LAUNCH_CACHE
    if explicit:
        argv = resolve_dsh_argv(explicit)
        if len(argv) == 1:
            unwrapped = _unwrap_dsh_cmd(argv[0])
            if unwrapped is not None:
                return unwrapped
        return argv, {}

    path_env = os.environ.get("PATH", "")
    with _DSH_LAUNCH_CACHE_LOCK:
        if _DSH_LAUNCH_CACHE is not None and _DSH_LAUNCH_CACHE[0] == path_env:
            return list(_DSH_LAUNCH_CACHE[1]), dict(_DSH_LAUNCH_CACHE[2])

    argv = resolve_dsh_argv(None)
    extra_env: dict[str, str] = {}
    if len(argv) == 1:
        unwrapped = _unwrap_dsh_cmd(argv[0])
        if unwrapped is not None:
            argv, extra_env = unwrapped

    with _DSH_LAUNCH_CACHE_LOCK:
        _DSH_LAUNCH_CACHE = (path_env, list(argv), dict(extra_env))
    return argv, extra_env


def _ensure_log_dir(log_dir: Path) -> None:
    log_dir.mkdir(parents=True, exist_ok=True)
    # 若日志目录位于 TASKS_ROOT_DIR（默认 ./logs）下，确保 .gdignore 存在，避免 Godot 扫描。
    try:
        log_dir.resolve().relative_to(TASKS_ROOT_DIR.resolve())
    except ValueError:
        return
    gdignore = TASKS_ROOT_DIR / ".gdignore"
    if not gdignore.exists():
        gdignore.write_text("", encoding="utf-8")


def _kill_process_tree(proc: subprocess.Popen[bytes]) -> None:
    if proc.poll() is not None:
        return
    if os.name == "nt":
        try:
            subprocess.run(
                ["taskkill", "/F", "/T", "/PID", str(proc.pid)],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                check=False,
                timeout=10,
            )
        except Exception:
            pass
    else:
        # why: POSIX 下子进程已启用 start_new_session=True，用 killpg 清理整棵进程树避免孤儿进程占锁/拖住管道。
        try:
            os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
        except (ProcessLookupError, PermissionError, OSError):
            pass
    if proc.poll() is None:
        try:
            proc.kill()
        except OSError:
            pass

CATALOG = ModelCatalog(Path(os.environ.get("DSH_MODELS_CONFIG", _THIS_DIR / "models.json")))
DEFAULT_PROVIDER, DEFAULT_MODEL, DEFAULT_EFFORT = CATALOG.resolve()

_RUNTIME_TEMP_PREFIX = "dsh_sub_"
_RUNTIME_TEMP_RE = re.compile(r"^dsh_sub_(\d+)_[0-9a-f]+$")
_DARWIN_SHORT_TEMP_PREFIX = "ds_"
_DARWIN_SHORT_TEMP_RE = re.compile(r"^ds_(\d+)_[0-9a-f]+$")
_DARWIN_TMPDIR_MAX_LEN = 64
_LEGACY_TEMP_MAX_AGE_SEC = 86400.0
_WIN_KERNEL32: Any = None
_WIN_KERNEL32_LOCK = threading.Lock()


def _get_win_kernel32() -> Any:
    """缓存已显式声明 ctypes.wintypes 签名的 kernel32 实例。"""
    global _WIN_KERNEL32
    if _WIN_KERNEL32 is not None:
        return _WIN_KERNEL32
    with _WIN_KERNEL32_LOCK:
        if _WIN_KERNEL32 is None:
            k32 = ctypes.WinDLL("kernel32", use_last_error=True)
            # why: 64 位 Windows 上 ctypes 默认返回 32 位 c_int，显式声明 HANDLE/DWORD 签名防止句柄截断与泄漏。
            k32.OpenProcess.argtypes = [ctypes.wintypes.DWORD, ctypes.wintypes.BOOL, ctypes.wintypes.DWORD]
            k32.OpenProcess.restype = ctypes.wintypes.HANDLE
            k32.GetExitCodeProcess.argtypes = [ctypes.wintypes.HANDLE, ctypes.POINTER(ctypes.wintypes.DWORD)]
            k32.GetExitCodeProcess.restype = ctypes.wintypes.BOOL
            k32.CloseHandle.argtypes = [ctypes.wintypes.HANDLE]
            k32.CloseHandle.restype = ctypes.wintypes.BOOL
            _WIN_KERNEL32 = k32
    return _WIN_KERNEL32


def _is_pid_alive(pid: int) -> bool:
    """判断给定 PID 是否仍在运行（无法确认权限时保守返回 True）。"""
    if pid <= 0:
        return False
    if os.name == "nt":
        PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
        STILL_ACTIVE = 259
        ERROR_ACCESS_DENIED = 5
        kernel32 = _get_win_kernel32()
        handle = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, int(pid))
        if not handle:
            return ctypes.get_last_error() == ERROR_ACCESS_DENIED
        try:
            exit_code = ctypes.wintypes.DWORD(0)
            if not kernel32.GetExitCodeProcess(handle, ctypes.byref(exit_code)):
                return True
            return exit_code.value == STILL_ACTIVE
        finally:
            kernel32.CloseHandle(handle)
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False


def _cleanup_orphan_temp_dirs(
    base_dir: Path | None = None,
    *,
    now: float | None = None,
    legacy_max_age_sec: float = _LEGACY_TEMP_MAX_AGE_SEC,
) -> dict[str, int]:
    """安全回收死 PID 留下的 dsh_sub_<pid>_* 目录与超 24h 的旧版补丁临时项。"""
    root = base_dir if base_dir is not None else Path(tempfile.gettempdir())
    cur_now = time.time() if now is None else now
    self_pid = os.getpid()
    removed = {"runtime_dirs": 0, "legacy_items": 0}
    roots = [root]
    if base_dir is None and sys.platform == "darwin":
        tmp_dir = Path("/tmp")
        if tmp_dir.resolve() != root.resolve():
            # why: macOS 下为规避 sun_path 104 字节上限建在 /tmp/ds_<pid>_* 的短目录，启动时需一并清扫。
            roots.append(tmp_dir)

    for scan_root in roots:
        try:
            entries = list(scan_root.iterdir())
        except OSError:
            continue

        for entry in entries:
            name = entry.name
            m = _RUNTIME_TEMP_RE.fullmatch(name)
            if m is None and sys.platform == "darwin":
                # why: 回收 macOS 下为规避 sun_path 104 字节上限创建的 /tmp/ds_<pid>_* 孤立短目录。
                m = _DARWIN_SHORT_TEMP_RE.fullmatch(name)
            if m is not None and entry.is_dir():
                pid = int(m.group(1))
                if pid == self_pid or _is_pid_alive(pid):
                    continue
                try:
                    shutil.rmtree(entry, ignore_errors=False)
                    removed["runtime_dirs"] += 1
                except OSError:
                    shutil.rmtree(entry, ignore_errors=True)
                continue

            if scan_root != root:
                continue
            is_legacy = (
                (name.startswith("dsh_models_") and entry.is_dir())
                or (name.startswith("dsh_companion_") and name.endswith(".yml") and entry.is_file())
                or (name.startswith("dsh_add_dirs_") and name.endswith(".yml") and entry.is_file())
            )
            if not is_legacy:
                continue
            try:
                age = cur_now - entry.stat().st_mtime
            except OSError:
                continue
            if age <= legacy_max_age_sec:
                continue
            try:
                if entry.is_dir():
                    shutil.rmtree(entry, ignore_errors=True)
                else:
                    entry.unlink(missing_ok=True)
                removed["legacy_items"] += 1
            except OSError:
                pass
    return removed


class _RuntimeTempRoot:
    """进程级惰性临时目录：绝不在 import 时落盘，集中收口补丁与子进程临时目录。"""

    def __init__(self, base_dir: Path | None = None) -> None:
        self._base_dir = base_dir
        self._lock = threading.Lock()
        self._root: Path | None = None
        self._models_patch: Path | None = None
        self._child_tmp: Path | None = None
        self._darwin_short_root: Path | None = None
        self._atexit_registered = False

    def _ensure_dir_locked(self) -> Path:
        if self._root is None or not self._root.is_dir():
            base = self._base_dir if self._base_dir is not None else Path(tempfile.gettempdir())
            base.mkdir(parents=True, exist_ok=True)
            root = base / f"{_RUNTIME_TEMP_PREFIX}{os.getpid()}_{secrets.token_hex(2)}"
            root.mkdir(parents=True, exist_ok=True)
            self._root = root
            self._models_patch = None
            self._child_tmp = None
            if not self._atexit_registered:
                atexit.register(self.cleanup)
                self._atexit_registered = True
        return self._root

    def ensure_dir(self) -> Path:
        with self._lock:
            return self._ensure_dir_locked()

    def ensure_child_tmp(self) -> Path:
        with self._lock:
            root = self._ensure_dir_locked()
            child = self._child_tmp
            if child is None or not child.is_dir():
                # why: 使用单字符子目录名 "t" 缩短子进程 TEMP/TMP/TMPDIR 路径，降低 Windows MAX_PATH 与 POSIX socket 路径压力。
                child = root / "t"
                if (
                    sys.platform == "darwin"
                    and self._base_dir is None
                    and len(str(child)) > _DARWIN_TMPDIR_MAX_LEN
                ):
                    # why: macOS 默认 /var/folders/.../T 已占 ~50 字节，叠加子目录易超 sun_path 104 字节上限报 ENAMETOOLONG。
                    short_root = Path("/tmp") / f"{_DARWIN_SHORT_TEMP_PREFIX}{os.getpid()}_{secrets.token_hex(2)}"
                    short_child = short_root / "t"
                    try:
                        short_root.mkdir(mode=0o700, parents=True, exist_ok=True)
                        try:
                            os.chmod(short_root, 0o700)
                        except OSError:
                            pass
                        short_child.mkdir(mode=0o700, parents=True, exist_ok=True)
                        self._darwin_short_root = short_root
                        child = short_child
                    except OSError:
                        child.mkdir(parents=True, exist_ok=True)
                else:
                    child.mkdir(parents=True, exist_ok=True)
                self._child_tmp = child
            return child

    def ensure_models_patch(self) -> Path:
        with self._lock:
            root = self._ensure_dir_locked()
            patch_path = self._models_patch
            if patch_path is None or not patch_path.is_file():
                patch_path = root / "models.yml"
                # JSON is a YAML subset. Keep this immutable snapshot alive for child processes.
                patch_path.write_text(json.dumps(CATALOG.patch(), ensure_ascii=False), encoding="utf-8")
                self._models_patch = patch_path
            return patch_path

    def make_temp_file(self, *, prefix: str, suffix: str) -> Path:
        root = self.ensure_dir()
        fd, tmp_name = tempfile.mkstemp(prefix=prefix, suffix=suffix, dir=str(root))
        os.close(fd)
        return Path(tmp_name)

    def cleanup(self) -> None:
        with self._lock:
            root = self._root
            darwin_short_root = self._darwin_short_root
            self._root = None
            self._darwin_short_root = None
            self._models_patch = None
            self._child_tmp = None
        if root is not None:
            shutil.rmtree(root, ignore_errors=True)
        if darwin_short_root is not None:
            shutil.rmtree(darwin_short_root, ignore_errors=True)


_RUNTIME_TEMP = _RuntimeTempRoot()


def _apply_child_temp_env(env: dict[str, str], runtime_temp: _RuntimeTempRoot) -> None:
    child_tmp = str(runtime_temp.ensure_child_tmp())
    env["TEMP"] = child_tmp
    env["TMP"] = child_tmp
    if os.name != "nt":
        # why: 若 macOS 上最终 TMPDIR 仍超过 64 字节，跳过覆盖以免子进程 Unix Domain Socket 超出 104 字节上限。
        if sys.platform == "darwin" and len(child_tmp) > _DARWIN_TMPDIR_MAX_LEN:
            return
        env["TMPDIR"] = child_tmp


class SessionModel(NamedTuple):
    provider: str
    model: str
    reasoning_effort: str



PATCH_SDK = _THIS_DIR / "sdk_subagent.yml"
PATCH_ALL_PRESETS = _THIS_DIR / "all_presets.yml"
COMPANION_PLUGIN = _THIS_DIR / "dsh_companion.mjs"


class CompanionUnsupportedError(RuntimeError):
    """Raised when the dsh backend does not advertise capabilities.multiSession=true."""

# why: 遵循 MCP 版本协商规范：加入 2025-11-25 并将不匹配时的回退版本设为最新支持版本。
SUPPORTED_PROTOCOL_VERSIONS = {"2025-11-25", "2025-06-18", "2025-03-26", "2024-11-05"}
DEFAULT_PROTOCOL_VERSION = "2025-11-25"
VALID_TRANSPORTS = ("stdio", "http")


def _build_server_instructions(transport: str = "stdio") -> str:
    if transport == "http":
        waiting_section = (
            "- Current transport: `http` (Streamable HTTP + SSE keep-alive). "
            "Blocking `dsh_run` and `dsh_wait` can be used directly without stdio ~3 min hard timeouts.\n"
            "- Waiting & approvals: use `dsh_run` for single tasks or `dsh_spawn` + blocking `dsh_wait` for parallel tasks "
            "(stop when `pending_task_ids` is empty; `dsh_manage(action='list'|'status')` is poll-cooldown throttled while running). "
            "On `needs_approval`, review the command first: auto-approve safe in-scope workspace commands via `dsh_approve(decision='allow')`; "
            "reject or ask the user for destructive/out-of-scope actions. Handle `needs_input` pauses via `dsh_answer`.\n"
        )
    else:
        waiting_section = (
            "- Current transport: `stdio` (no SSE keep-alive; client single-tool calls typically hard-timeout after ~3 min).\n"
            "- Waiting & approvals (strict task-type routing in `stdio` mode): "
            "any task involving `role='implement'`, `reasoning_effort='max'`, multi-file code changes, "
            "cross-file/full-repo investigation, or build/test suite runs MUST be treated as a >3 min long task. "
            "You MUST use `dsh_spawn`, then IMMEDIATELY set a host timer (e.g. `schedule`) and end the current turn to wait for wakeup; "
            "after wakeup, call `dsh_manage(action='status')` to collect results. "
            "STRICTLY FORBIDDEN: calling or retrying `dsh_wait` after `dsh_spawn` on these tasks. "
            "Timer tiers: set 5-10 minutes for regular coding/research tasks; set 15-20 minutes for large refactors, "
            "multi-module implementations, or full test suites (if still running on wakeup, extend based on progress; "
            "do NOT set short 1-3 min timers or poll frequently; `dsh_manage(action='list'|'status')` is poll-cooldown throttled while running). "
            "Short-task exception: only trivial single tasks expected <=2 min (e.g. single-file read-only check or tiny Q&A) "
            "may directly use `dsh_run` or `dsh_wait` (stop when `pending_task_ids` is empty). "
            "On `needs_approval`, review the command first: auto-approve safe in-scope workspace commands via `dsh_approve(decision='allow')`; "
            "reject or ask the user for destructive/out-of-scope actions. Handle `needs_input` pauses via `dsh_answer`.\n"
        )
    return (
        "dsh-subagent delegates focused tasks to local DeepSeek Harness (`dsh --profile sdk-preset`) workers.\n"
        "- When to delegate: keep planning, architecture decisions, routine edits, and final verification in the main model; "
        "delegate only when explicitly requested or for large, independently verifiable batches that save context. "
        "Never pass secrets/private data or invoke `dsh` via terminal. If an issue remains unresolved after 2 rounds, take over.\n"
        "- agent_mode: default `minimal` (local coding/bugfixes); use `standard` only for external docs/skills/web; "
        "use `ptc` only for 50+ file batch ops or large log aggregation (do not switch `mode` mid-session on `ptc`). "
        "Never change `agent_mode` when resuming a `session_id`.\n"
        "- Honor explicit user requests for provider, model and reasoning_effort exactly. Pass them as tool arguments, "
        "never silently substitute. Check dsh_models for allowed combinations and ask if ambiguous. "
        "Omit selection for defaults. Resume with the same provider/model or start a new session to switch. "
        f"Default: {DEFAULT_PROVIDER}/{DEFAULT_MODEL}. Allowed reasoning_effort by model: {CATALOG.guide}.\n"
        "- Concurrency & permissions: default `mode='danger-full-access'` (scoped via prompt + verified via `dsh_changes`/git); "
        "strict single-writer mutex allows at most 1 active write task, while `mode='read-only'` and `role='recon'|'verify'` run concurrently.\n"
        + waiting_section
        + "- Review & control: use `dsh_changes` for zero-cost file/symbol summaries and scoped diffs; "
        "use `dsh_manage(action='trace')` for bounded high-signal `.jsonl` trace reads (bypasses cooldown) and "
        "`dsh_manage(action='compact')` to run `/compact` via `session/query` on an alive idle/completed/failed worker.\n"
        "- Dispatch template (write prompts in English): Goal / Scope (absolute cwd, allowed paths, exclusions) / Contract (interfaces, edge cases) / Checks (commands & criteria) / Report."
    )


SERVER_INSTRUCTIONS = _build_server_instructions("stdio")
MANAGE_ACTIONS = ("list", "status", "cancel", "cancel_all", "metrics", "trace", "compact")
TRACE_MODES = ("tail", "outline")
DEFAULT_TRACE_LIMIT = 20
MAX_TRACE_LIMIT = 200
DEFAULT_TRACE_MAX_CHARS = 8000
MAX_TRACE_MAX_CHARS = 64000
LONG_RUNNING_TOOLS = frozenset({"dsh_run", "dsh_wait"})
DEFAULT_HTTP_HOST = "127.0.0.1"
DEFAULT_SSE_KEEPALIVE_SEC = 15.0
DEFAULT_SSE_DELAY_SEC = 10.0


class McpParamError(ValueError):
    """MCP tools/call parameter validation error mapped to JSON-RPC -32602."""
VALID_MODES = ("read-only", "workspace-write", "danger-full-access")
WRITE_MODES = frozenset({"workspace-write", "danger-full-access"})
AGENT_MODES = ("minimal", "standard", "ptc")
AGENT_MODE_SCHEMA = {
    "type": "string",
    "enum": list(AGENT_MODES),
    "description": (
        "运行模式（默认 minimal）："
        "minimal=日常纯编码/定位修Bug/本地仓库主力；"
        "standard=需查文档/用Skills/网络搜索；"
        "ptc=特种批处理（仅50+文件批量改造、大日志过滤聚合时使用，中途禁止切换权限）。续跑沿用原模式。"
    ),
}
MODEL_PROPERTIES = {
    "provider": {"type": "string", "enum": list(CATALOG.providers),
                 "description": f"供应商 ID，新会话默认 {DEFAULT_PROVIDER}。用户指定时须原样传入。"},
    "model": {"type": "string", "enum": sorted({m for _, m in CATALOG.models}),
              "description": f"真实模型 ID，新会话默认 {DEFAULT_MODEL}。续跑沿用原组合，换模型请新建会话。"},
    "reasoning_effort": {"type": "string", "enum": CATALOG.efforts,
                         "description": "只允许所选模型配置的等级。省略时新会话用模型默认，续跑继承。" + CATALOG.guide},
}
# Keep inputSchema flat (no top-level anyOf/not/const) for OpenAI/Codex/Gemini
# tool-schema compatibility; validate_tool_call and start_task enforce provider/
# model/reasoning_effort pairs authoritatively via CATALOG.resolve().
VALID_ROLES = ("recon", "implement", "verify")
READ_ONLY_ROLES = frozenset({"recon", "verify"})
ROLE_DEFAULT_MODE: dict[str, str] = {
    "recon": "danger-full-access",
    "implement": "danger-full-access",
    "verify": "danger-full-access",
}


def _needs_write_lock(mode: str, role: str | None) -> bool:
    """判断任务是否需要占用全局单写互斥锁：显式 read-only 或只读角色 recon/verify 均允许并发。"""
    if mode not in WRITE_MODES:
        return False
    if role in READ_ONLY_ROLES:
        return False
    return True
ROLE_REPORT_SUFFIX: dict[str, str] = {
    "recon": (
        "\n\n[Language & Reporting] Think, respond, and write any intermediate docs strictly in English; "
        "do not use Chinese except in code comments or user-facing documentation intended for human readers. "
        "Report concisely like an engineer briefing an architect, with repo-relative path:line citations for every key finding; do not paste full source files."
    ),
    "implement": (
        "\n\n[Language & Reporting] Think, respond, and write any intermediate docs strictly in English; "
        "do not use Chinese except in code comments or user-facing documentation intended for human readers. "
        "Concisely summarize: (1) core changes and public API impact; (2) verification/test results; (3) remaining risks or blockers."
    ),
    "verify": (
        "\n\n[Language & Reporting] Think, respond, and write any intermediate docs strictly in English; "
        "do not use Chinese except in code comments or user-facing documentation intended for human readers. "
        "Report exact pass/fail counts and duration per command, group failures by root cause with exact path:line, and do not paste raw logs."
    ),
}
READ_TOOL_NAMES = frozenset(
    {"read", "read_file", "grep", "glob", "list_dir", "find_by_name", "view_file"}
)
WRITE_TOOL_NAMES = frozenset(
    {
        "apply_patch",
        "write",
        "write_file",
        "edit",
        "edit_file",
        "replace_file_content",
        "multi_replace_file_content",
    }
)
TERMINAL_STATUSES = {"completed", "failed", "cancelled"}
MAX_TOOL_INPUT_CACHE = 200
MAX_STDERR_TAIL = 200
MAX_WARM_WORKERS = 4
MAX_SESSIONS_PER_WORKER = 16
LOG_BUFFER_BYTES = 65536
LOG_FLUSH_INTERVAL_SEC = 1.0
CLEANUP_INTERVAL_SEC = 60.0
LOG_GC_INTERVAL_SEC = 300.0
MIN_WAIT_SEC = 180
MAX_CACHED_RESULTS = 128
RESULT_TTL = 3600.0
MANAGE_POLL_COOLDOWN_SEC = 120.0
PROGRESS_INTERVAL_SEC = 25.0
MAX_DIFF_BYTES_PER_TASK = 512 * 1024
GIT_BLOB_BATCH_SIZE = 32  # 每批最多读取 32 × 512 KiB 的 Git 文件内容
TRACE_TAIL_REVERSE_THRESHOLD_BYTES = 256 * 1024
TRACE_TAIL_CHUNK_BYTES = 64 * 1024
DEFAULT_LOG_MAX_AGE_DAYS = 7.0
DEFAULT_LOG_MAX_MB = 200.0
DEFAULT_LOG_MAX_FILES = 200
ANTI_RECURSION_ENV = "DSH_SUBAGENT_ACTIVE"


def _env_float(name: str, default: float) -> float:
    raw = os.environ.get(name)
    if raw is None or raw.strip() == "":
        return default
    try:
        return max(0.0, float(raw))
    except ValueError:
        return default


def _env_int(name: str, default: int) -> int:
    raw = os.environ.get(name)
    if raw is None or raw.strip() == "":
        return default
    try:
        return max(0, int(raw))
    except ValueError:
        return default


def _log_diag(msg: str) -> None:
    try:
        raw = f"[dsh-mcp] {msg}\n".encode("utf-8", errors="replace")
        buf = getattr(sys.stderr, "buffer", None)
        if buf is not None:
            buf.write(raw)
            buf.flush()
        else:
            sys.stderr.write(f"[dsh-mcp] {msg}\n")
            sys.stderr.flush()
    except OSError:
        pass


def _format_path_for_repo(path: Path, repo_root: Path) -> str:
    try:
        return path.resolve().relative_to(repo_root.resolve()).as_posix()
    except ValueError:
        return str(path)


def _is_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _extract_usage_details(usage: Any, stream: Any) -> dict[str, int] | None:
    candidates: list[dict[str, Any]] = []
    if isinstance(usage, dict):
        candidates.append(usage)
    elif isinstance(stream, list):
        for chunk in reversed(stream):
            if isinstance(chunk, dict) and isinstance(chunk.get("usage"), dict):
                candidates.append(chunk["usage"])
                break
    for item in candidates:
        out: dict[str, int] = {}
        inp = item.get("inputTokens")
        cache_read = item.get("cacheReadTokens")
        output = item.get("outputTokens")
        reasoning = item.get("reasoningTokens")
        total = item.get("totalTokens")
        if _is_int(inp):
            out["input"] = inp
        if _is_int(cache_read):
            out["cache_read"] = cache_read
        if _is_int(output):
            out["output"] = output
        if _is_int(reasoning):
            out["reasoning"] = reasoning
        if _is_int(total):
            out["total"] = total
        elif out:
            out["total"] = sum(out.values())
        if "input" in out or "cache_read" in out:
            out["context"] = out.get("input", 0) + out.get("cache_read", 0)
        if out:
            return out
    return None


def _extract_usage_tokens(usage: Any, stream: Any) -> int | None:
    details = _extract_usage_details(usage, stream)
    return details.get("total") if details else None


def _parse_tool_args(raw_args: Any) -> dict[str, Any]:
    if isinstance(raw_args, dict):
        return raw_args
    if isinstance(raw_args, str):
        try:
            parsed = json.loads(raw_args)
            if isinstance(parsed, dict):
                return parsed
        except json.JSONDecodeError:
            return {}
    return {}


def _clip_text(text: str, max_len: int) -> str:
    if max_len <= 0 or len(text) <= max_len:
        return text
    if max_len <= 3:
        return text[:max_len]
    return text[: max_len - 3] + "..."


def _extract_text_preview(content: Any, max_len: int) -> str:
    if isinstance(content, list):
        content = "".join(
            block["text"] for block in content
            if isinstance(block, dict) and block.get("type") == "text" and isinstance(block.get("text"), str)
        )
    if not isinstance(content, str):
        return ""
    # 若折叠空白后的前缀已超预算，后续文本不会改变预览或省略号。
    if max_len > 0 and len(content) > 2 * max_len:
        prefix = " ".join(content[:2 * max_len].split())
        if len(prefix) > max_len:
            return _clip_text(prefix, max_len)
    return _clip_text(" ".join(content.split()), max_len)


def _summarize_tool_args(tool_name: str, raw_args: Any, max_len: int = 200) -> str:
    args = _parse_tool_args(raw_args)
    if not args:
        return _clip_text(str(raw_args), max_len) if raw_args is not None else ""
    if tool_name == "apply_patch":
        patch_text = args.get("input") or args.get("patch") or ""
        if isinstance(patch_text, str):
            headers = [
                ln.strip()
                for ln in patch_text.splitlines()
                if ln.startswith(("*** Add File: ", "*** Update File: ", "*** Delete File: "))
            ]
            if headers:
                return _clip_text("; ".join(headers), max_len)
            return f"<patch {len(patch_text)} chars>"
    desc = args.get("description")
    desc_clean = " ".join(desc.split()) if isinstance(desc, str) and desc.strip() else ""
    primary = ""
    for key in ("file_path", "path", "Path", "command", "cmd", "pattern", "query", "url"):
        val = args.get(key)
        if isinstance(val, str) and val.strip():
            primary = f"{key}={val.strip()}"
            break
    if desc_clean and primary:
        return _clip_text(f"desc={desc_clean} | {primary}", max_len)
    if desc_clean:
        return _clip_text(f"desc={desc_clean}", max_len)
    if primary:
        return _clip_text(primary, max_len)
    try:
        return _clip_text(json.dumps(args, ensure_ascii=False), max_len)
    except TypeError:
        return _clip_text(str(args), max_len)


def _trim_trace_event(event: dict[str, Any], target_chars: int) -> dict[str, Any]:
    trimmed = dict(event)
    if target_chars < 80:
        return {"type": trimmed.get("type", "event")}
    limit = max(40, target_chars - 60)
    for key in ("preview", "summary", "args_preview", "reason", "message"):
        if isinstance(trimmed.get(key), str) and len(trimmed[key]) > limit:
            trimmed[key] = _clip_text(trimmed[key], limit)
    return trimmed


def _extract_trace_event(frame: dict[str, Any], mode: str) -> dict[str, Any] | None:
    has_id = "id" in frame and frame["id"] is not None
    method = frame.get("method")
    params = frame.get("params") if isinstance(frame.get("params"), dict) else {}

    if isinstance(frame.get("error"), dict):
        err = frame["error"]
        return {
            "type": "rpc/error",
            "code": err.get("code"),
            "message": _clip_text(str(err.get("message") or "JSON-RPC error"), 300),
        }

    if has_id and isinstance(method, str):
        if method == "approval/request":
            return {
                "type": "approval/request",
                "tool": str(params.get("toolName") or "unknown"),
                "call_id": params.get("callId"),
                "reason": _clip_text(str(params.get("reason") or ""), 240),
            }
        if method == "user-question/ask":
            questions = params.get("questions") if isinstance(params.get("questions"), list) else []
            return {
                "type": "user-question/ask",
                "request_id": params.get("requestId"),
                "question_count": len(questions),
            }
        return None

    if method != "session.event":
        return None
    ev = params.get("event")
    if not isinstance(ev, dict):
        return None
    ev_type = ev.get("type")
    data = ev.get("data") if isinstance(ev.get("data"), dict) else {}

    if ev_type == "step/start":
        return {"type": "step/start", "turn": data.get("turn"), "step": data.get("step")}
    if ev_type == "tool/call":
        tool_name = str(data.get("name") or "")
        return {
            "type": "tool/call",
            "call_id": data.get("callId"),
            "tool": tool_name,
            "args_preview": _summarize_tool_args(tool_name, data.get("arguments"), 180 if mode == "outline" else 240),
        }
    if ev_type == "tool/result":
        msg = data.get("message") if isinstance(data.get("message"), dict) else {}
        is_err = bool(data.get("isError") or msg.get("isError"))
        if mode == "outline" and not is_err:
            return None
        summary = _extract_text_preview(msg.get("content") or data.get("content"), 240)
        return {
            "type": "tool/result",
            "call_id": data.get("callId") or msg.get("toolCallId"),
            "is_error": is_err,
            "summary": summary,
        }
    if ev_type == "assistant/message":
        msg = data.get("message") if isinstance(data.get("message"), dict) else {}
        preview_cap = 120 if mode == "outline" else 360
        preview = _extract_text_preview(msg.get("content"), preview_cap)
        tokens = _extract_usage_tokens(data.get("usage"), data.get("stream"))
        out: dict[str, Any] = {"type": "assistant/message", "preview": preview}
        if tokens is not None:
            out["tokens"] = tokens
        return out
    if ev_type in {"compaction/start", "compaction/prune"}:
        return {"type": ev_type}
    if ev_type == "turn/end":
        return {"type": "turn/end", "reason": data.get("reason")}
    return None


def _read_task_trace_tail_reverse(
    task_id: str,
    log_path: Path,
    *,
    effective_limit: int,
    budget: int,
    chunk_size: int = TRACE_TAIL_CHUNK_BYTES,
) -> dict[str, Any]:
    """从大 `.jsonl` 文件末尾按块反向扫描，凑够 `effective_limit` 条匹配事件即停。"""
    scanned_events = 0
    matched_events = 0
    call_ok: dict[str, bool] = {}
    rev_candidates: list[dict[str, Any]] = []
    stopped_early = False

    with log_path.open("rb") as fp:
        fp.seek(0, os.SEEK_END)
        pos = fp.tell()
        remainder = b""
        while pos > 0 and not stopped_early:
            read_size = min(chunk_size, pos)
            pos -= read_size
            fp.seek(pos, os.SEEK_SET)
            buf = fp.read(read_size) + remainder
            parts = buf.split(b"\n")
            if pos > 0:
                remainder = parts[0]
                lines = parts[1:]
            else:
                remainder = b""
                lines = parts
            for idx in range(len(lines) - 1, -1, -1):
                raw_line = lines[idx]
                if not raw_line.strip():
                    continue
                try:
                    frame = json.loads(raw_line.decode("utf-8", errors="replace"))
                except json.JSONDecodeError:
                    continue
                if not isinstance(frame, dict):
                    continue
                scanned_events += 1
                if frame.get("method") == "session.event":
                    params = frame.get("params") if isinstance(frame.get("params"), dict) else {}
                    raw_ev = params.get("event")
                    if isinstance(raw_ev, dict) and raw_ev.get("type") == "tool/result":
                        data = raw_ev.get("data") if isinstance(raw_ev.get("data"), dict) else {}
                        msg = data.get("message") if isinstance(data.get("message"), dict) else {}
                        call_id = data.get("callId") or msg.get("toolCallId")
                        is_err = bool(data.get("isError") or msg.get("isError"))
                        if isinstance(call_id, str) and call_id and call_id not in call_ok:
                            call_ok[call_id] = not is_err
                ev = _extract_trace_event(frame, "tail")
                if ev is not None:
                    matched_events += 1
                    rev_candidates.append(ev)
                    if len(rev_candidates) >= effective_limit:
                        has_earlier = pos > 0 or any(p.strip() for p in lines[:idx])
                        if has_earlier:
                            stopped_early = True
                        break

    for ev in rev_candidates:
        if ev.get("type") == "tool/call":
            cid = ev.get("call_id")
            if isinstance(cid, str) and cid in call_ok:
                ev["ok"] = call_ok[cid]

    selected: list[dict[str, Any]] = []
    used_chars = 0
    for ev in rev_candidates:
        encoded_len = len(json.dumps(ev, ensure_ascii=False)) + 2
        if selected and used_chars + encoded_len > budget:
            break
        if not selected and encoded_len > budget:
            ev = _trim_trace_event(ev, budget)
            encoded_len = len(json.dumps(ev, ensure_ascii=False)) + 2
        selected.append(ev)
        used_chars += encoded_len
    selected.reverse()

    return {
        "task_id": task_id,
        "mode": "tail",
        "total_events": scanned_events,
        "matched_events": matched_events,
        "returned": len(selected),
        "remaining": max(0, matched_events - len(selected)),
        "truncated": stopped_early or (len(selected) < matched_events),
        "scan_partial": stopped_early,
        "events": selected,
    }


def _read_task_trace(
    task_id: str,
    log_path: Path,
    *,
    mode: str = "tail",
    limit: int = DEFAULT_TRACE_LIMIT,
    max_chars: int = DEFAULT_TRACE_MAX_CHARS,
) -> dict[str, Any]:
    if mode not in TRACE_MODES:
        raise ValueError(f"非法 trace_mode={mode!r}，仅支持 {TRACE_MODES}。")
    effective_limit = max(1, min(MAX_TRACE_LIMIT, int(limit)))
    budget = MAX_TRACE_MAX_CHARS if max_chars <= 0 else min(int(max_chars), MAX_TRACE_MAX_CHARS)

    if mode == "tail":
        try:
            file_size = log_path.stat().st_size
        except OSError:
            file_size = 0
        if file_size > TRACE_TAIL_REVERSE_THRESHOLD_BYTES:
            return _read_task_trace_tail_reverse(
                task_id,
                log_path,
                effective_limit=effective_limit,
                budget=budget,
            )

    total_events = 0
    matched_events = 0
    call_ok: dict[str, bool] = {}
    # 仍需扫描到文件末尾以精确计数，只保留 tail 的末尾或 outline 的开头。
    candidates: deque[dict[str, Any]] = deque(maxlen=effective_limit)
    with log_path.open("r", encoding="utf-8", errors="replace") as fp:
        for line in fp:
            stripped = line.strip()
            if not stripped:
                continue
            try:
                frame = json.loads(stripped)
            except json.JSONDecodeError:
                continue
            if not isinstance(frame, dict):
                continue
            total_events += 1
            if frame.get("method") == "session.event":
                params = frame.get("params") if isinstance(frame.get("params"), dict) else {}
                raw_ev = params.get("event")
                if isinstance(raw_ev, dict) and raw_ev.get("type") == "tool/result":
                    data = raw_ev.get("data") if isinstance(raw_ev.get("data"), dict) else {}
                    msg = data.get("message") if isinstance(data.get("message"), dict) else {}
                    call_id = data.get("callId") or msg.get("toolCallId")
                    is_err = bool(data.get("isError") or msg.get("isError"))
                    if isinstance(call_id, str) and call_id:
                        call_ok[call_id] = not is_err
            ev = _extract_trace_event(frame, mode)
            if ev is not None:
                matched_events += 1
                if mode == "tail" or len(candidates) < effective_limit:
                    candidates.append(ev)

    for ev in candidates:
        if ev.get("type") == "tool/call":
            cid = ev.get("call_id")
            if isinstance(cid, str) and cid in call_ok:
                ev["ok"] = call_ok[cid]

    selected: list[dict[str, Any]] = []
    used_chars = 0
    iterable = reversed(candidates) if mode == "tail" else candidates
    for ev in iterable:
        encoded_len = len(json.dumps(ev, ensure_ascii=False)) + 2
        if selected and used_chars + encoded_len > budget:
            break
        if not selected and encoded_len > budget:
            ev = _trim_trace_event(ev, budget)
            encoded_len = len(json.dumps(ev, ensure_ascii=False)) + 2
        selected.append(ev)
        used_chars += encoded_len
    if mode == "tail":
        selected.reverse()

    return {
        "task_id": task_id,
        "mode": mode,
        "total_events": total_events,
        "matched_events": matched_events,
        "returned": len(selected),
        "remaining": max(0, matched_events - len(selected)),
        "truncated": len(selected) < matched_events,
        "events": selected,
    }


def _normalize_repo_path(raw: str, repo_root: Path, cwd: Path) -> str:
    cleaned = raw.strip().strip('"').strip("'")
    if not cleaned:
        return ""
    p = Path(cleaned)
    if not p.is_absolute():
        p = cwd / p
    try:
        return p.resolve(strict=False).relative_to(repo_root.resolve()).as_posix()
    except ValueError:
        return cleaned.replace("\\", "/")


_GD_SYMBOL_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("class", re.compile(r"^\s*class_name\s+([A-Za-z_][A-Za-z0-9_]*)")),
    ("class", re.compile(r"^\s*class\s+([A-Za-z_][A-Za-z0-9_]*)")),
    ("signal", re.compile(r"^\s*signal\s+([A-Za-z_][A-Za-z0-9_]*)")),
    ("const", re.compile(r"^\s*const\s+([A-Za-z_][A-Za-z0-9_]*)")),
    ("enum", re.compile(r"^\s*enum\s+([A-Za-z_][A-Za-z0-9_]*)")),
    (
        "var",
        re.compile(
            r"^\s*(?:@export(?:_[a-z_]+)?(?:\([^)]*\))?\s+|@onready\s+)*(?:static\s+)?var\s+([A-Za-z_][A-Za-z0-9_]*)"
        ),
    ),
    ("func", re.compile(r"^\s*(?:static\s+)?func\s+([A-Za-z_][A-Za-z0-9_]*)")),
)

_PY_SYMBOL_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("class", re.compile(r"^\s*class\s+([A-Za-z_][A-Za-z0-9_]*)")),
    ("func", re.compile(r"^\s*(?:async\s+)?def\s+([A-Za-z_][A-Za-z0-9_]*)")),
)

# Bounded generic argument list (at most one nesting level): keeps regexes linear-time.
# Modifier prefixes use possessive quantifiers (*+, Python 3.11+) to avoid catastrophic backtracking.
_GENERIC = r"<[^<>;(){}]*+(?:<[^<>;(){}]*+>[^<>;(){}]*+)*+>"

# --- Rust ---
_RS_VIS = r"(?:pub(?:\s*\([^)]*\))?\s+)?"
_RS_SYMBOL_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    (
        "impl",
        re.compile(
            r"^\s*(?:unsafe\s+)?impl\b(?:" + _GENERIC + r")?\s+"
            r"(?:(?:[A-Za-z_]\w*(?:::[A-Za-z_]\w*)*)(?:\s*" + _GENERIC + r")?\s+for\s+)?([A-Za-z_]\w*)"
        ),
    ),
    (
        "func",
        re.compile(
            r"^\s*" + _RS_VIS
            + r"(?:(?:const|async|unsafe|extern(?:\s+\"[^\"]*\")?)\s+)*fn\s+([A-Za-z_]\w*)"
        ),
    ),
    ("struct", re.compile(r"^\s*" + _RS_VIS + r"struct\s+([A-Za-z_]\w*)")),
    ("enum", re.compile(r"^\s*" + _RS_VIS + r"enum\s+([A-Za-z_]\w*)")),
    ("union", re.compile(r"^\s*" + _RS_VIS + r"union\s+([A-Za-z_]\w*)")),
    ("trait", re.compile(r"^\s*" + _RS_VIS + r"(?:unsafe\s+)?trait\s+([A-Za-z_]\w*)")),
    ("type", re.compile(r"^\s*" + _RS_VIS + r"type\s+([A-Za-z_]\w*)")),
    ("const", re.compile(r"^\s*" + _RS_VIS + r"const\s+([A-Za-z_]\w*)")),
    ("static", re.compile(r"^\s*" + _RS_VIS + r"static\s+(?:mut\s+)?([A-Za-z_]\w*)")),
    ("mod", re.compile(r"^\s*" + _RS_VIS + r"mod\s+([A-Za-z_]\w*)")),
    ("macro", re.compile(r"^\s*macro_rules!\s*([A-Za-z_]\w*)")),
)

# --- JavaScript / TypeScript ---
_JS_DECL_PREFIX = r"^\s*(?:export\s+)?(?:default\s+)?(?:declare\s+)?"
_JS_METHOD_MODS = (
    r"(?:(?:public|private|protected|static|async|override|readonly|abstract|declare|get|set)\s+)*+"
)
_JS_METHOD_EXPLICIT_MODS = (
    r"(?:public|private|protected|override|abstract|declare)\b"
)
_JS_METHOD_PARAMS = r"\([^()]*+(?:\([^()]*+\)[^()]*+)*+\)"
_JS_METHOD_EXCLUDED = frozenset({"function", "with", "var", "let", "const"})
_JS_SYMBOL_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    (
        "func",
        re.compile(
            _JS_DECL_PREFIX + r"(?:async\s+)?function\s*\*?\s*([A-Za-z_$][\w$]*)"
        ),
    ),
    ("class", re.compile(_JS_DECL_PREFIX + r"(?:abstract\s+)?class\s+([A-Za-z_$][\w$]*)")),
    ("interface", re.compile(_JS_DECL_PREFIX + r"interface\s+([A-Za-z_$][\w$]*)")),
    (
        "type",
        re.compile(_JS_DECL_PREFIX + r"type\s+([A-Za-z_$][\w$]*)\s*(?:<[^>]*>)?\s*="),
    ),
    ("enum", re.compile(_JS_DECL_PREFIX + r"(?:const\s+)?enum\s+([A-Za-z_$][\w$]*)")),
    ("namespace", re.compile(_JS_DECL_PREFIX + r"namespace\s+([A-Za-z_$][\w$]*)")),
    (
        "var",
        re.compile(
            _JS_DECL_PREFIX
            + r"(?:const|let|var)\s+([A-Za-z_$][\w$]*)\s*(?::\s*(?:[^=\n]|=>)+)?\s*=\s*"
            r"(?:async\s+)?(?:function\b|\([^)]*\)\s*(?::\s*[^=\n]+)?=>|[A-Za-z_$][\w$]*\s*=>)"
        ),
    ),
    (
        "func",
        re.compile(
            r"^\s*" + _JS_METHOD_MODS + r"\*?\s*([A-Za-z_$][\w$]*)\s*"
            + r"(?:" + _GENERIC + r")?\s*" + _JS_METHOD_PARAMS
            + r"(?:\s*:\s*[^={;\n]+)?\s*\{"
        ),
    ),
    (
        "func",
        re.compile(
            r"^\s*(?=(?:(?:static|async|readonly|get|set)\s+)*+"
            + _JS_METHOD_EXPLICIT_MODS + r")"
            + _JS_METHOD_MODS + r"\*?\s*([A-Za-z_$][\w$]*)\s*"
            + r"(?:" + _GENERIC + r")?\s*" + _JS_METHOD_PARAMS
            + r"(?:\s*:\s*[^={;\n]+)?\s*(?:;|//.*|/\*.*)?$"
        ),
    ),
)

# --- Go ---
_GO_SYMBOL_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("func", re.compile(r"^\s*func\s+(?:\([^)]*\)\s*)?([A-Za-z_]\w*)")),
    ("type", re.compile(r"^\s*type\s+([A-Za-z_]\w*)")),
    # Top-level single declarations only: indented locals inside functions must not match.
    ("const", re.compile(r"^const\s+([A-Za-z_]\w*)")),
    ("var", re.compile(r"^var\s+([A-Za-z_]\w*)")),
)

# --- Java ---
_JAVA_MODS = (
    r"(?:(?:public|protected|private|static|final|abstract|synchronized|native|default|strictfp|"
    r"sealed|non-sealed)\s+)*+"
)
_JAVA_SYMBOL_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("class", re.compile(r"^\s*" + _JAVA_MODS + r"class\s+([A-Za-z_]\w*)")),
    (
        "interface",
        re.compile(r"^\s*" + _JAVA_MODS + r"(?:@\s*)?interface\s+([A-Za-z_]\w*)"),
    ),
    ("enum", re.compile(r"^\s*" + _JAVA_MODS + r"enum\s+([A-Za-z_]\w*)")),
    ("record", re.compile(r"^\s*" + _JAVA_MODS + r"record\s+([A-Za-z_]\w*)")),
    (
        "func",
        re.compile(
            r"^\s*" + _JAVA_MODS
            + r"(?:" + _GENERIC + r"\s+)?"
            r"(?:[A-Za-z_][\w.$]*(?:\s*" + _GENERIC + r")?(?:\s*\[\s*\])*\s+)+"
            r"([A-Za-z_]\w*)\s*\("
        ),
    ),
)

# --- Kotlin ---
_KT_FUNC_MODS = (
    r"(?:(?:public|private|protected|internal|abstract|open|sealed|data|value|inner|enum|"
    r"annotation|expect|actual|final|inline|tailrec|operator|infix|suspend|external|override|"
    r"const|lateinit|companion)\s+)*+"
)
_KT_TYPE_MODS = (
    r"(?:(?:public|private|protected|internal|abstract|open|sealed|data|value|inner|enum|"
    r"annotation|expect|actual|final|inline|tailrec|operator|infix|suspend|external|override|"
    r"const|lateinit|companion|fun)\s+)*+"
)
_KT_SYMBOL_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("class", re.compile(r"^\s*" + _KT_TYPE_MODS + r"class\s+([A-Za-z_]\w*)")),
    ("interface", re.compile(r"^\s*" + _KT_TYPE_MODS + r"interface\s+([A-Za-z_]\w*)")),
    ("object", re.compile(r"^\s*" + _KT_TYPE_MODS + r"object\s+([A-Za-z_]\w*)")),
    (
        "func",
        re.compile(
            r"^\s*" + _KT_FUNC_MODS
            + r"fun\s+(?:<[^;(){}]*>\s*)?(?:[A-Za-z_][\w.<>?, ]*\.)?([A-Za-z_]\w*)\s*\("
        ),
    ),
)

# --- C# ---
_CS_MODS = (
    r"(?:(?:public|private|protected|internal|static|sealed|abstract|virtual|override|async|"
    r"extern|unsafe|partial|readonly|ref|volatile)\s+)*+"
)
_CS_ACCESS_MODS = (
    r"(?:(?:public|private|protected|internal|static|sealed|abstract|virtual|override|"
    r"extern|unsafe|partial|readonly|ref|volatile)\s+)++"
)
_CS_SYMBOL_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("class", re.compile(r"^\s*" + _CS_MODS + r"class\s+@?([A-Za-z_]\w*)")),
    ("interface", re.compile(r"^\s*" + _CS_MODS + r"interface\s+@?([A-Za-z_]\w*)")),
    ("struct", re.compile(r"^\s*" + _CS_MODS + r"struct\s+@?([A-Za-z_]\w*)")),
    ("enum", re.compile(r"^\s*" + _CS_MODS + r"enum\s+@?([A-Za-z_]\w*)")),
    (
        "record",
        re.compile(
            r"^\s*" + _CS_MODS + r"record\s+(?:(?:class|struct)\s+)?@?([A-Za-z_]\w*)"
        ),
    ),
    (
        "func",
        re.compile(
            r"^\s*" + _CS_MODS
            + r"(?:@?[A-Za-z_][\w.]*(?:\s*" + _GENERIC + r")?\??(?:\s*\[\s*\])*\s+)+"
            r"(?:@?[A-Za-z_]\w*(?:\s*" + _GENERIC + r")?\.)?@?([A-Za-z_]\w*)\s*(?:" + _GENERIC + r")?\s*\("
        ),
    ),
    (
        "var",
        re.compile(
            r"^\s*" + _CS_ACCESS_MODS
            + r"(?:@?[A-Za-z_][\w.]*(?:\s*" + _GENERIC + r")?\??(?:\s*\[\s*\])*\s+)"
            r"@?([A-Za-z_]\w*)\s*(?:\{|$|//|/\*)"
        ),
    ),
)

# --- Swift ---
_SWIFT_FUNC_MODS = (
    r"(?:(?:@[A-Za-z_]\w*(?:\([^)]*\))?|public|open|internal|private|fileprivate|package|"
    r"static|class|final|override|mutating|nonmutating|required|convenience|dynamic|"
    r"indirect|weak|unowned|prefix|postfix|infix|distributed|nonisolated)\s+)*+"
)
_SWIFT_TYPE_MODS = (
    r"(?:(?:@[A-Za-z_]\w*(?:\([^)]*\))?|public|open|internal|private|fileprivate|package|"
    r"static|final|override|mutating|nonmutating|required|convenience|dynamic|"
    r"indirect|weak|unowned|prefix|postfix|infix|distributed|nonisolated)\s+)*+"
)
_SWIFT_SYMBOL_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    # `func` before `class` so `class func foo()` is parsed as a method, not a class named `func`.
    ("func", re.compile(r"^\s*" + _SWIFT_FUNC_MODS + r"func\s+([A-Za-z_]\w*)")),
    ("func", re.compile(r"^\s*" + _SWIFT_FUNC_MODS + r"(init)[?!]?\s*(?:" + _GENERIC + r")?\s*\(")),
    ("func", re.compile(r"^\s*" + _SWIFT_FUNC_MODS + r"(subscript)\s*(?:" + _GENERIC + r")?\s*\(")),
    ("class", re.compile(r"^\s*" + _SWIFT_TYPE_MODS + r"class\s+([A-Za-z_]\w*)")),
    ("actor", re.compile(r"^\s*" + _SWIFT_TYPE_MODS + r"actor\s+([A-Za-z_]\w*)")),
    ("struct", re.compile(r"^\s*" + _SWIFT_TYPE_MODS + r"struct\s+([A-Za-z_]\w*)")),
    ("enum", re.compile(r"^\s*" + _SWIFT_TYPE_MODS + r"enum\s+([A-Za-z_]\w*)")),
    ("protocol", re.compile(r"^\s*" + _SWIFT_TYPE_MODS + r"protocol\s+([A-Za-z_]\w*)")),
    (
        "extension",
        re.compile(
            r"^\s*(?:(?:@[A-Za-z_]\w*(?:\([^)]*\))?|public|private|fileprivate|internal|open|package)\s+)*+extension\s+([A-Za-z_][\w.]*)"
        ),
    ),
)

# --- Scala ---
_SCALA_MODS = (
    r"(?:(?:private(?:\[[^\]]*\])?|protected(?:\[[^\]]*\])?|case|sealed|abstract|final|"
    r"implicit|lazy|override|open|transparent|inline|opaque|erased)\s+)*+"
)
_SCALA_SYMBOL_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("class", re.compile(r"^\s*" + _SCALA_MODS + r"class\s+([A-Za-z_]\w*)")),
    ("object", re.compile(r"^\s*" + _SCALA_MODS + r"object\s+([A-Za-z_]\w*)")),
    ("trait", re.compile(r"^\s*" + _SCALA_MODS + r"trait\s+([A-Za-z_]\w*)")),
    ("enum", re.compile(r"^\s*" + _SCALA_MODS + r"enum\s+([A-Za-z_]\w*)")),
    ("func", re.compile(r"^\s*" + _SCALA_MODS + r"def\s+([A-Za-z_]\w*)")),
)

# --- C / C++ ---
_C_FUNC_TOKEN = r"(?:::)?[A-Za-z_][\w:]*(?:\s*" + _GENERIC + r")?(?:\s*[*&]+)?"
_C_SYMBOL_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("macro", re.compile(r"^\s*#\s*define\s+([A-Za-z_]\w*)")),
    ("namespace", re.compile(r"^\s*(?:inline\s+)?namespace\s+([A-Za-z_]\w*)")),
    # Out-of-line C++ constructors/destructors (no return type).
    (
        "func",
        re.compile(
            r"^\s*(?:(?:inline|constexpr|explicit|virtual)\s+)*+"
            r"(?:(?:[A-Za-z_]\w*(?:" + _GENERIC + r")?)::)*"
            r"([A-Za-z_]\w*)(?:" + _GENERIC + r")?::~?\1\s*\("
        ),
    ),
    # C++ operator overloads (`Value operator+(...)`, `Foo::operator==(...)`, `operator new(...)`).
    (
        "func",
        re.compile(
            r"^\s*(?:(?!operator\b)" + _C_FUNC_TOKEN + r"\s+)*+"
            r"(?:(?:[A-Za-z_]\w*(?:" + _GENERIC + r")?)::)*+"
            r"(operator\s*(?:<<=|>>=|<=>|->\*|<<|>>|<=|>=|==|!=|&&|\|\||\+\+|--|->|\(\)|\[\]|[+\-*/%^&|~!=<>?,]|(?:new|delete)(?:\s*\[\s*\])?))\s*\("
        ),
    ),
    # `func` before type declarations so `struct Foo make_foo(...)` is treated as a function.
    (
        "func",
        re.compile(
            r"^\s*(?:" + _C_FUNC_TOKEN + r"\s+)+(?:\s*[*&]+\s*)?"
            r"(?:(?:[A-Za-z_]\w*)::)*+([A-Za-z_]\w*)\s*\("
        ),
    ),
    ("typedef", re.compile(r"^\s*typedef\s+[^;{}]*?\b([A-Za-z_]\w*)\s*;")),
    ("struct", re.compile(r"^\s*(?:typedef\s+)?(?:struct|class|union)\s+([A-Za-z_]\w*)")),
    (
        "enum",
        re.compile(r"^\s*(?:typedef\s+)?enum(?:\s+(?:class|struct))?\s+([A-Za-z_]\w*)"),
    ),
)

# --- Ruby ---
_RB_SYMBOL_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("func", re.compile(r"^\s*def\s+(?:self\.)?([A-Za-z_]\w*[?!=]?)")),
    ("class", re.compile(r"^\s*class\s+([A-Za-z_][\w:]*)")),
    ("module", re.compile(r"^\s*module\s+([A-Za-z_][\w:]*)")),
)

# --- PHP ---
_PHP_MODS = r"(?:(?:public|protected|private|static|final|abstract|readonly)\s+)*+"
_PHP_SYMBOL_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("class", re.compile(r"^\s*" + _PHP_MODS + r"class\s+([A-Za-z_]\w*)")),
    ("interface", re.compile(r"^\s*" + _PHP_MODS + r"interface\s+([A-Za-z_]\w*)")),
    ("trait", re.compile(r"^\s*" + _PHP_MODS + r"trait\s+([A-Za-z_]\w*)")),
    ("enum", re.compile(r"^\s*" + _PHP_MODS + r"enum\s+([A-Za-z_]\w*)")),
    (
        "func",
        re.compile(r"^\s*" + _PHP_MODS + r"function\s+&?\s*([A-Za-z_]\w*)"),
    ),
)

# --- Lua ---
_LUA_SYMBOL_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("func", re.compile(r"^\s*(?:local\s+)?function\s+([A-Za-z_][\w.:]*)")),
)

# --- Shell ---
_SH_SYMBOL_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("func", re.compile(r"^\s*function\s+([A-Za-z_][\w-]*)(?:\s|\(|$)")),
    ("func", re.compile(r"^\s*([A-Za-z_][\w-]*)\s*\(\s*\)")),
)

# --- SQL ---
_SQL_SYMBOL_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    (
        "ddl",
        re.compile(
            r"^\s*CREATE\s+(?:OR\s+REPLACE\s+)?(?:(?:TEMP|TEMPORARY|UNLOGGED|MATERIALIZED|UNIQUE|RECURSIVE)\s+)*+"
            r"(?:TABLE|VIEW|FUNCTION|PROCEDURE|TRIGGER|INDEX|TYPE|SCHEMA|DOMAIN|SEQUENCE)\s+"
            r"(?:IF\s+NOT\s+EXISTS\s+)?(?:[`\"\[]?[A-Za-z_]\w*[`\"\]]?\.)?[`\"\[]?([A-Za-z_]\w*)[`\"\]]?",
            re.IGNORECASE,
        ),
    ),
)

_JS_TS_SUFFIXES = frozenset(
    {".js", ".mjs", ".cjs", ".jsx", ".ts", ".tsx", ".mts", ".cts", ".vue", ".svelte"}
)
_C_HEADER_SUFFIXES = frozenset({".h", ".hpp", ".hh", ".hxx"})
_C_SUFFIXES = _C_HEADER_SUFFIXES | {".c", ".cc", ".cpp", ".cxx"}
_HEURISTIC_FUNC_SUFFIXES = frozenset(
    {".java", ".cs", ".c", ".h", ".cc", ".cpp", ".cxx", ".hpp", ".hh", ".hxx"}
)

_SYMBOL_PATTERNS_BY_SUFFIX: dict[str, tuple[tuple[str, re.Pattern[str]], ...]] = {
    ".gd": _GD_SYMBOL_PATTERNS,
    ".py": _PY_SYMBOL_PATTERNS,
    ".pyi": _PY_SYMBOL_PATTERNS,
    ".rs": _RS_SYMBOL_PATTERNS,
    ".go": _GO_SYMBOL_PATTERNS,
    ".java": _JAVA_SYMBOL_PATTERNS,
    ".cs": _CS_SYMBOL_PATTERNS,
    ".swift": _SWIFT_SYMBOL_PATTERNS,
    ".scala": _SCALA_SYMBOL_PATTERNS,
    ".rb": _RB_SYMBOL_PATTERNS,
    ".php": _PHP_SYMBOL_PATTERNS,
    ".lua": _LUA_SYMBOL_PATTERNS,
    ".sql": _SQL_SYMBOL_PATTERNS,
    **dict.fromkeys(_JS_TS_SUFFIXES, _JS_SYMBOL_PATTERNS),
    **dict.fromkeys((".kt", ".kts"), _KT_SYMBOL_PATTERNS),
    **dict.fromkeys(_C_SUFFIXES, _C_SYMBOL_PATTERNS),
    **dict.fromkeys((".sh", ".bash", ".zsh"), _SH_SYMBOL_PATTERNS),
}

_PERSISTENCE_HINTS = (
    "to_data",
    "from_data",
    "game_state",
    "save",
    "schema",
    "migration",
    "serializ",
    "deserializ",
    "persist",
    "serde",
)

# Statement/control keywords that must never be accepted as a heuristic function name.
_CLIKE_RESERVED_NAMES = frozenset(
    """
    if else for while do switch case default break continue return goto try catch finally throw throws
    new delete sizeof alignof typeof nameof decltype static_assert assert using lock fixed checked unchecked
    yield await co_return co_await co_yield package import instanceof super this operator typedef
    public private protected internal abstract final sealed override static extern virtual inline constexpr
    consteval constinit friend explicit mutable volatile register thread_local unsafe synchronized native
    strictfp transient class struct enum union interface namespace template typename record
    """.split()
)
# Keywords that cannot legally introduce a return type; checked over the prefix before the name.
_CLIKE_PREFIX_BLOCK_WORDS = frozenset(
    """
    if else for while do switch case return goto break continue try catch finally throw throws new delete
    sizeof alignof typeof nameof decltype static_assert assert using lock fixed checked unchecked yield await
    co_return co_await co_yield package import instanceof super this typedef
    """.split()
)


def _path_suffix(path: str) -> str:
    base = path.replace("\\", "/").rsplit("/", 1)[-1]
    dot = base.rfind(".")
    return base[dot:].lower() if dot > 0 else ""


def _clike_callable_ok(line: str, name: str, match: re.Match[str]) -> bool:
    if name in _CLIKE_RESERVED_NAMES:
        return False
    if line.rstrip().endswith(";"):
        return False
    prefix = line[: match.start(1)]
    for tok in re.finditer(r"[A-Za-z_]\w*", prefix):
        if tok.group(0) in _CLIKE_PREFIX_BLOCK_WORDS:
            return False
    return True


def _accept_symbol_match(
    suffix: str, line: str, kind: str, name: str, match: re.Match[str]
) -> bool:
    if suffix in _HEURISTIC_FUNC_SUFFIXES and kind == "func":
        return _clike_callable_ok(line, name, match)
    if suffix in _JS_TS_SUFFIXES and kind == "func":
        return name not in _CLIKE_RESERVED_NAMES and name not in _JS_METHOD_EXCLUDED
    if suffix == ".cs" and kind == "var":
        return name not in _CLIKE_RESERVED_NAMES
    return True


def _is_public_symbol(suffix: str, line: str, name: str, kind: str) -> bool:
    if suffix == ".rs":
        # Bare `pub` only; `pub(crate)`, `pub(super)`, `pub(in ...)` are not public API.
        return re.match(r"^\s*pub\s", line) is not None
    if suffix == ".go":
        return bool(name) and name[0].isupper()
    if suffix in _JS_TS_SUFFIXES:
        return re.match(r"^\s*export\b", line) is not None
    if suffix in (".java", ".cs"):
        return re.search(r"\b(?:public|protected)\b", line) is not None
    if suffix == ".php":
        return re.search(r"\bpublic\b", line) is not None
    if suffix == ".swift":
        return re.search(r"\b(?:public|open)\b", line) is not None
    if suffix in (".kt", ".kts"):
        return re.search(r"\b(?:private|internal|protected)\b", line) is None
    if suffix == ".scala":
        return re.search(r"\bprivate\b", line) is None
    if suffix in _C_SUFFIXES:
        is_static = re.search(r"\bstatic\b", line) is not None
        if suffix in _C_HEADER_SUFFIXES:
            return not is_static
        return kind == "func" and not is_static
    if suffix == ".lua":
        return re.match(r"^\s*local\b", line) is None and not name.startswith("_")
    if suffix == ".sql":
        return False
    return not name.startswith("_")


def _match_symbol(path: str, line: str) -> tuple[str, str, bool] | None:
    suffix = _path_suffix(path)
    patterns = _SYMBOL_PATTERNS_BY_SUFFIX.get(suffix)
    if patterns is None:
        return None
    for kind, pat in patterns:
        m = pat.match(line)
        if not m:
            continue
        name = m.group(1)
        if not _accept_symbol_match(suffix, line, kind, name, m):
            continue
        return name, kind, _is_public_symbol(suffix, line, name, kind)
    return None


def _match_symbol_name(path: str, line: str) -> str | None:
    hit = _match_symbol(path, line)
    return hit[0] if hit else None


def _extract_symbols_from_diff(
    path: str, diff_text: str
) -> tuple[list[str], list[str], list[str], bool]:
    added_syms: set[str] = set()
    removed_syms: set[str] = set()
    context_syms: set[str] = set()
    public_touched = False
    current_enclosing: str | None = None
    current_enclosing_public = False

    for raw_line in diff_text.splitlines():
        if raw_line.startswith("@@"):
            ctx = raw_line[2:].strip()
            if "@@" in ctx:
                ctx = ctx.split("@@", 1)[1].strip()
            hit = _match_symbol(path, ctx)
            if hit:
                current_enclosing, _, current_enclosing_public = hit
                context_syms.add(current_enclosing)
            else:
                current_enclosing = None
                current_enclosing_public = False
            continue
        if raw_line.startswith("+++") or raw_line.startswith("---"):
            continue
        if raw_line.startswith("+"):
            content = raw_line[1:]
            hit = _match_symbol(path, content)
            if hit:
                sym, _, is_public = hit
                added_syms.add(sym)
                current_enclosing = sym
                current_enclosing_public = is_public
                public_touched = public_touched or is_public
            elif current_enclosing and content.strip():
                context_syms.add(current_enclosing)
                public_touched = public_touched or current_enclosing_public
        elif raw_line.startswith("-"):
            content = raw_line[1:]
            hit = _match_symbol(path, content)
            if hit:
                sym, _, is_public = hit
                removed_syms.add(sym)
                public_touched = public_touched or is_public
            elif current_enclosing and content.strip():
                context_syms.add(current_enclosing)
                public_touched = public_touched or current_enclosing_public
        else:
            content = raw_line[1:] if raw_line.startswith(" ") else raw_line
            hit = _match_symbol(path, content)
            if hit:
                current_enclosing, _, current_enclosing_public = hit

    both = added_syms & removed_syms
    only_added = sorted(added_syms - both)
    only_removed = sorted(removed_syms - both)
    modified = sorted((both | context_syms) - set(only_added) - set(only_removed))
    return only_added, modified, only_removed, public_touched


_HUNK_HEADER_RE = re.compile(r"^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@(.*)$")
_FALLBACK_DECL_RE = re.compile(
    r"^\s*(?:(?:pub(?:\s*\([^)]*\))?|export|default|static|async|unsafe|abstract|final|"
    r"public|private|protected|local|extern|const)\s+)*+"
    r"(?:func|fn|def|class_name|class|struct|enum|trait|impl|interface|function)\s+"
    r"(?:<[^>]*>\s+)?([A-Za-z_$][\w$]*)"
)


def _normalize_eol(data: bytes) -> bytes:
    return data.replace(b"\r\n", b"\n")


def _line_indent(line: str) -> int:
    return len(line[: len(line) - len(line.lstrip(" \t"))].expandtabs(4))


def _annotate_unified_diff_hunks(
    path: str,
    diff_lines: list[str],
    old_lines: list[str],
    new_lines: list[str],
    *,
    is_deleted: bool,
    max_scan: int = 400,
) -> list[str]:
    if _SYMBOL_PATTERNS_BY_SUFFIX.get(_path_suffix(path)) is None:
        return diff_lines
    src = old_lines if is_deleted else new_lines
    sym_cache: dict[int, bool] = {}
    out = list(diff_lines)
    total = len(diff_lines)

    for i, ln in enumerate(diff_lines):
        m = _HUNK_HEADER_RE.match(ln)
        if not m or m.group(5).strip():
            continue
        start_1based = int(m.group(1) if is_deleted else m.group(3))
        ctx_min_indent: int | None = None
        substantive_indent: int | None = None
        first_changed_indent: int | None = None

        j = i + 1
        while j < total and not diff_lines[j].startswith("@@"):
            hln = diff_lines[j]
            j += 1
            if not hln or hln.startswith("\\"):
                continue
            prefix = hln[0]
            if prefix == " ":
                body = hln[1:]
                stripped = body.strip()
                if stripped and stripped not in ("{", "(", "["):
                    ind = _line_indent(body)
                    ctx_min_indent = ind if ctx_min_indent is None else min(ctx_min_indent, ind)
            elif prefix in ("+", "-"):
                body = hln[1:]
                stripped = body.strip()
                if stripped:
                    ind = _line_indent(body)
                    if first_changed_indent is None:
                        first_changed_indent = ind
                    if not stripped.startswith(("}", "]", ")")):
                        substantive_indent = ind
                        break

        if substantive_indent is not None:
            target_indent: int | None = (
                substantive_indent
                if ctx_min_indent is None
                else min(ctx_min_indent, substantive_indent)
            )
        elif ctx_min_indent is not None:
            target_indent = ctx_min_indent
        else:
            target_indent = first_changed_indent

        if target_indent is not None and target_indent > 0 and start_1based > 1:
            hi = min(start_1based - 2, len(src) - 1)
            lo = max(0, start_1based - 1 - max_scan)
            for idx in range(hi, lo - 1, -1):
                src_ln = src[idx]
                if not src_ln.strip():
                    continue
                if _line_indent(src_ln) < target_indent:
                    hit = sym_cache.get(idx)
                    if hit is None:
                        hit = _match_symbol(path, src_ln) is not None
                        sym_cache[idx] = hit
                    if hit:
                        eol = "\n" if ln.endswith("\n") else ""
                        base = ln[:-1] if eol else ln
                        out[i] = f"{base.rstrip()} {src_ln.strip()}{eol}"
                        break
    return out


def _infer_path_from_diff(diff_text: str) -> str:
    fallback = ""
    for ln in diff_text.splitlines():
        if ln.startswith("+++ "):
            cand = ln[4:].split("\t", 1)[0].strip()
            if cand and cand != "/dev/null":
                if cand.startswith(("a/", "b/")):
                    cand = cand[2:]
                return cand
        elif ln.startswith("--- ") and not fallback:
            cand = ln[4:].split("\t", 1)[0].strip()
            if cand and cand != "/dev/null":
                if cand.startswith(("a/", "b/")):
                    cand = cand[2:]
                fallback = cand
    return fallback


def _match_decl_for_slice(effective_path: str, body: str) -> str | None:
    if _SYMBOL_PATTERNS_BY_SUFFIX.get(_path_suffix(effective_path)) is not None:
        return _match_symbol_name(effective_path, body)
    m = _FALLBACK_DECL_RE.match(body)
    return m.group(1) if m else None


def _diff_line_body(ln: str) -> str:
    return ln[1:] if ln.startswith(("+", "-", " ")) else ln


def _merge_slice_ranges(
    ranges: list[tuple[int, int, str]],
) -> list[tuple[int, int, str]]:
    if not ranges:
        return []
    ordered = sorted(ranges, key=lambda item: (item[0], item[1]))
    merged: list[tuple[int, int, str]] = [ordered[0]]
    for s, e, ctx in ordered[1:]:
        ps, pe, pctx = merged[-1]
        if s <= pe:
            merged[-1] = (ps, max(pe, e), pctx or ctx)
        else:
            merged.append((s, e, ctx))
    return merged


def _find_decl_ranges(
    effective_path: str,
    body_lines: list[str],
    symbol: str,
) -> list[tuple[int, int, str]]:
    raw_ranges: list[tuple[int, int, str]] = []
    n = len(body_lines)
    for d_idx, ln in enumerate(body_lines):
        if ln.startswith("\\"):
            continue
        body = _diff_line_body(ln)
        if _match_decl_for_slice(effective_path, body) != symbol:
            continue
        decl_indent = _line_indent(body)
        in_same_decl = True
        end_idx = n
        for k in range(d_idx + 1, n):
            kln = body_lines[k]
            if kln.startswith("\\"):
                continue
            kbody = _diff_line_body(kln)
            ksym = _match_decl_for_slice(effective_path, kbody)
            if in_same_decl:
                if ksym == symbol:
                    continue
                in_same_decl = False
            if ksym is not None and _line_indent(kbody) <= decl_indent:
                end_idx = k
                break
        if end_idx < n:
            while end_idx > d_idx + 1 and not _diff_line_body(body_lines[end_idx - 1]).strip():
                end_idx -= 1
        s = max(0, d_idx - 3)
        raw_ranges.append((s, end_idx, body.strip()))
    return _merge_slice_ranges(raw_ranges)


def _format_sub_hunk_header(
    body_lines: list[str],
    positions: list[tuple[int, int]],
    old_start: int,
    new_start: int,
    s: int,
    e: int,
    ctx: str,
) -> str:
    sub = body_lines[s:e]
    pre_old, pre_new = positions[s]
    sub_old_count = sum(1 for ln in sub if not ln.startswith(("+", "\\")))
    sub_new_count = sum(1 for ln in sub if not ln.startswith(("-", "\\")))
    sub_old_start = 0 if (sub_old_count == 0 and old_start == 0) else pre_old
    sub_new_start = 0 if (sub_new_count == 0 and new_start == 0) else pre_new
    if ctx:
        return f"@@ -{sub_old_start},{sub_old_count} +{sub_new_start},{sub_new_count} @@ {ctx}"
    return f"@@ -{sub_old_start},{sub_old_count} +{sub_new_start},{sub_new_count} @@"


def _extract_symbol_diff(diff_text: str, symbol: str, path: str = "") -> str:
    pattern = re.compile(rf"\b{re.escape(symbol)}\b")
    lines = diff_text.splitlines()
    if not lines:
        return ""

    effective_path = path or _infer_path_from_diff(diff_text)

    # 若含 @@ 块，按块过滤并对大块做符号级切片；否则按符号定义段过滤（适用于整文件新增）
    if any(ln.startswith("@@") for ln in lines):
        header_lines: list[str] = []
        blocks: list[list[str]] = []
        current: list[str] = []
        for ln in lines:
            if ln.startswith("@@"):
                if current:
                    blocks.append(current)
                current = [ln]
            elif current:
                current.append(ln)
            else:
                header_lines.append(ln)
        if current:
            blocks.append(current)
        matched = [blk for blk in blocks if any(pattern.search(x) for x in blk)]
        if not matched:
            return ""
        out_lines = [*header_lines]
        for blk in matched:
            hunk_header = blk[0]
            body_lines = blk[1:]
            hm = _HUNK_HEADER_RE.match(hunk_header)
            old_start = int(hm.group(1)) if hm else 0
            new_start = int(hm.group(3)) if hm else 0
            orig_ctx = hm.group(5).strip() if hm else ""

            positions: list[tuple[int, int]] = []
            if hm:
                old_ln, new_ln = old_start, new_start
                for ln in body_lines:
                    positions.append((old_ln, new_ln))
                    if ln.startswith("\\"):
                        continue
                    if ln.startswith("+"):
                        new_ln += 1
                    elif ln.startswith("-"):
                        old_ln += 1
                    else:
                        old_ln += 1
                        new_ln += 1

            decl_ranges = _find_decl_ranges(effective_path, body_lines, symbol)
            if decl_ranges:
                if (
                    len(decl_ranges) == 1
                    and decl_ranges[0][0] == 0
                    and decl_ranges[0][1] == len(body_lines)
                ):
                    out_lines.extend(blk)
                else:
                    for s, e, decl_text in decl_ranges:
                        if hm:
                            hdr = _format_sub_hunk_header(
                                body_lines, positions, old_start, new_start, s, e, decl_text
                            )
                        else:
                            hdr = f"@@ {decl_text} @@"
                        out_lines.append(hdr)
                        out_lines.extend(body_lines[s:e])
            elif len(body_lines) <= 80 or pattern.search(hunk_header):
                out_lines.extend(blk)
            else:
                n = len(body_lines)
                win_ranges = _merge_slice_ranges(
                    [
                        (max(0, idx - 5), min(n, idx + 6), orig_ctx)
                        for idx, ln in enumerate(body_lines)
                        if pattern.search(ln)
                    ]
                )
                for s, e, ctx in win_ranges:
                    if hm:
                        hdr = _format_sub_hunk_header(
                            body_lines, positions, old_start, new_start, s, e, ctx
                        )
                    else:
                        hdr = hunk_header
                    out_lines.append(hdr)
                    out_lines.extend(body_lines[s:e])
        return "\n".join(out_lines)

    # 无 @@ 块（如 write_file / Add File）：跳过文件头后做缩进感知符号切片
    header_lines = []
    idx_start = 0
    while idx_start < len(lines) and lines[idx_start].startswith(("+++ ", "--- ")):
        header_lines.append(lines[idx_start])
        idx_start += 1
    body_lines = lines[idx_start:]
    decl_ranges = _find_decl_ranges(effective_path, body_lines, symbol)
    if decl_ranges:
        out_lines = [*header_lines]
        for s, e, decl_text in decl_ranges:
            out_lines.append(f"@@ {decl_text} @@")
            out_lines.extend(body_lines[s:e])
        return "\n".join(out_lines)

    matched_sections: list[str] = []
    section: list[str] = []
    for ln in body_lines:
        body = _diff_line_body(ln)
        is_decl = not ln.startswith("\\") and _match_decl_for_slice(effective_path, body) is not None
        if is_decl and section:
            if any(pattern.search(x) for x in section):
                matched_sections.append("\n".join(section))
            section = [ln]
        else:
            section.append(ln)
    if section and any(pattern.search(x) for x in section):
        matched_sections.append("\n".join(section))
    if not matched_sections:
        return ""
    joined = "\n...\n".join(matched_sections)
    return "\n".join([*header_lines, joined]) if header_lines else joined


def _parse_apply_patch(patch_text: str, repo_root: Path, cwd: Path) -> list[dict[str, Any]]:
    records: list[dict[str, Any]] = []
    current: dict[str, Any] | None = None
    buf: list[str] = []

    def _flush() -> None:
        nonlocal current, buf
        if current is None:
            return
        added = sum(1 for ln in buf if ln.startswith("+") and not ln.startswith("+++"))
        removed = sum(1 for ln in buf if ln.startswith("-") and not ln.startswith("---"))
        current["added"] = added
        current["removed"] = removed
        current["diff"] = "\n".join(buf)
        records.append(current)
        current = None
        buf = []

    for ln in patch_text.splitlines():
        if ln.startswith("*** Begin Patch"):
            continue
        if ln.startswith("*** End Patch"):
            _flush()
            break
        if ln.startswith("*** Add File: "):
            _flush()
            path = _normalize_repo_path(ln[len("*** Add File: "):], repo_root, cwd)
            current = {"path": path, "action": "added"}
            buf = [f"+++ {path}"]
        elif ln.startswith("*** Update File: "):
            _flush()
            path = _normalize_repo_path(ln[len("*** Update File: "):], repo_root, cwd)
            current = {"path": path, "action": "modified"}
            buf = [f"--- {path}", f"+++ {path}"]
        elif ln.startswith("*** Delete File: "):
            _flush()
            path = _normalize_repo_path(ln[len("*** Delete File: "):], repo_root, cwd)
            current = {"path": path, "action": "deleted"}
            buf = [f"--- {path}"]
        elif ln.startswith("*** Move to: ") and current is not None:
            new_path = _normalize_repo_path(ln[len("*** Move to: "):], repo_root, cwd)
            if new_path:
                current["path"] = new_path
                buf.append(f"+++ {new_path}")
        elif current is not None:
            buf.append(ln)
    _flush()
    return records


def _parse_write_tool_call(
    tool_name: str, raw_args: Any, repo_root: Path, cwd: Path
) -> list[dict[str, Any]]:
    args = _parse_tool_args(raw_args)
    if not args:
        return []
    if tool_name == "apply_patch":
        patch_text = args.get("input") or args.get("patch") or ""
        if isinstance(patch_text, str) and patch_text.strip():
            return _parse_apply_patch(patch_text, repo_root, cwd)
        return []
    raw_path = (
        args.get("file_path")
        or args.get("path")
        or args.get("Path")
        or args.get("TargetFile")
        or ""
    )
    if not isinstance(raw_path, str) or not raw_path.strip():
        return []
    path = _normalize_repo_path(raw_path, repo_root, cwd)
    if tool_name in {"write", "write_file"}:
        content = args.get("content") or args.get("Content") or ""
        text = content if isinstance(content, str) else ""
        diff_lines = [f"+++ {path}"] + [f"+{ln}" for ln in text.splitlines()]
        return [
            {
                "path": path,
                "action": "added",
                "added": len(text.splitlines()),
                "removed": 0,
                "diff": "\n".join(diff_lines),
            }
        ]
    old_str = args.get("old_string") or args.get("old_text") or args.get("Target") or ""
    new_str = args.get("new_string") or args.get("new_text") or args.get("Replacement") or ""
    old_lines = old_str.splitlines() if isinstance(old_str, str) else []
    new_lines = new_str.splitlines() if isinstance(new_str, str) else []
    diff_lines = (
        [f"--- {path}", f"+++ {path}", "@@ edit @@"]
        + [f"-{ln}" for ln in old_lines]
        + [f"+{ln}" for ln in new_lines]
    )
    return [
        {
            "path": path,
            "action": "modified",
            "added": len(new_lines),
            "removed": len(old_lines),
            "diff": "\n".join(diff_lines),
        }
    ]


@dataclass
class FileChangeRecord:
    path: str
    action: str  # "added" | "modified" | "deleted"
    added: int = 0
    removed: int = 0
    diffs: list[str] = field(default_factory=list)
    old_lines: int | None = None


@dataclass(frozen=True)
class WorkspaceState:
    """轻量 Git 工作区基线：仅记录任务开始/结束时 dirty 或 untracked 的文件，避免全盘读写。"""

    root: Path
    head: str | None
    dirty_files: dict[str, tuple[int, int, bytes | None]]


def _git_head_rev(root: Path) -> str | None:
    try:
        out = subprocess.check_output(
            ["git", "rev-parse", "--verify", "HEAD"],
            cwd=root,
            env=_git_readonly_env(),
            stdin=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=5,
        )
        rev = out.decode("utf-8", errors="replace").strip()
        return rev or None
    except (OSError, subprocess.SubprocessError):
        return None


def _git_show_blob(root: Path, rev: str, rel_path: str) -> tuple[bool, bytes | None]:
    try:
        data = subprocess.check_output(
            ["git", "show", f"{rev}:{rel_path}"],
            cwd=root,
            env=_git_readonly_env(),
            stdin=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=5,
        )
        if len(data) > MAX_DIFF_BYTES_PER_TASK or b"\0" in data:
            return True, None
        return True, data
    except (OSError, subprocess.SubprocessError):
        try:
            subprocess.check_output(
                ["git", "cat-file", "-e", f"{rev}:{rel_path}"],
                cwd=root, env=_git_readonly_env(), stdin=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=5,
            )
            return True, b""
        except (OSError, subprocess.SubprocessError):
            return False, b""


def _git_batch_blobs(root: Path, rev: str, paths: list[str]) -> dict[str, tuple[bool, bytes | None]]:
    """按路径返回 (是否存在, 内容)。仅批量读取大小已知且在预算内的 blob。"""
    # why: 与 UTF-8 解码的 Git 路径保持一致，避免 Linux LC_ALL=C 下 surrogateescape 编码不一致。
    specs = [f"{rev}:{path}".encode("utf-8", errors="replace") for path in paths]
    ro_env = _git_readonly_env()
    headers = subprocess.check_output(
        ["git", "cat-file", "--batch-check"],
        input=b"\n".join(specs) + b"\n", cwd=root, env=ro_env, stderr=subprocess.DEVNULL, timeout=5,
    ).split(b"\n")
    result: dict[str, tuple[bool, bytes | None]] = {}
    pending: list[tuple[str, bytes, int]] = []
    for path, spec, header in zip(paths, specs, headers[:-1], strict=True):
        if header == spec + b" missing":
            result[path] = False, b""
            continue
        oid, kind, raw_size = header.split()
        if kind != b"blob":
            continue  # 目录、子模块等仍用原来的 git show 语义
        size = int(raw_size)
        if size > MAX_DIFF_BYTES_PER_TASK:
            result[path] = True, None
        elif size == 0:
            result[path] = True, b""
        else:
            pending.append((path, oid, size))

    if pending:
        raw = subprocess.check_output(
            ["git", "cat-file", "--batch"],
            input=b"".join(oid + b"\n" for _, oid, _ in pending),
            cwd=root, env=ro_env, stderr=subprocess.DEVNULL, timeout=5,
        )
        stream = io.BytesIO(raw)
        for path, oid, size in pending:
            if stream.readline() != b"%s blob %d\n" % (oid, size):
                raise ValueError("Git blob 批量响应头不匹配")
            data = stream.read(size)
            if stream.read(1) != b"\n":
                raise ValueError("Git blob 批量响应不完整")
            result[path] = True, None if b"\0" in data else data
    return result


def _workspace_baselines(
    before: WorkspaceState, paths: list[str],
) -> Iterator[tuple[str, bool, bytes | None]]:
    for start in range(0, len(paths), GIT_BLOB_BATCH_SIZE):
        batch = paths[start:start + GIT_BLOB_BATCH_SIZE]
        blobs: dict[str, tuple[bool, bytes | None]] = {}
        if before.head is not None:
            # 换行符与 cat-file 的行协议冲突，特殊路径和批量查询失败时逐个回退。
            lookup = [p for p in batch if p not in before.dirty_files and "\n" not in p and "\r" not in p]
            if len(lookup) > 1:
                try:
                    blobs = _git_batch_blobs(before.root, before.head, lookup)
                except (OSError, subprocess.SubprocessError, ValueError):
                    pass
        for path in batch:
            if path in before.dirty_files:
                yield path, True, before.dirty_files[path][2]
            elif before.head is None:
                yield path, False, b""
            else:
                exists, data = blobs.get(path) or _git_show_blob(before.root, before.head, path)
                yield path, exists, data


def _read_regular_text_file(
    root: Path,
    name: str,
    local_dirs: dict[Path, bool],
    remaining: int,
) -> tuple[tuple[int, int, bytes | None] | None, int]:
    path = root / name
    try:
        info = path.lstat()
    except OSError:
        return None, remaining
    content: bytes | None = None
    if path.parent not in local_dirs:
        try:
            local_dirs[path.parent] = path.parent.resolve().is_relative_to(root)
        except OSError:
            local_dirs[path.parent] = False
    if (
        info.st_size <= min(remaining, MAX_DIFF_BYTES_PER_TASK)
        and stat.S_ISREG(info.st_mode)
        and local_dirs[path.parent]
    ):
        try:
            data = path.read_bytes()
            if b"\0" not in data:
                content = data
                remaining -= len(data)
        except OSError:
            pass
    return (info.st_mtime_ns, info.st_size, content), remaining


def _workspace_state(root: Path) -> WorkspaceState | None:
    """基于 `git status --porcelain=v1 -z` 采集增量基线，仅读取已修改/未跟踪文件。"""
    resolved_root = root.resolve()
    dirty: dict[str, tuple[int, int, bytes | None]] = {}
    remaining = 16 * 1024 * 1024
    local_dirs: dict[Path, bool] = {}
    try:
        raw_status = subprocess.check_output(
            ["git", "status", "--porcelain=v1", "-z", "--untracked-files=all"],
            cwd=resolved_root,
            env=_git_readonly_env(),
            stdin=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=10,
        )
    except (OSError, subprocess.SubprocessError):
        return None

    head = _git_head_rev(resolved_root)
    entries = raw_status.split(b"\0")
    i = 0
    while i < len(entries):
        rec = entries[i]
        i += 1
        if not rec or len(rec) < 4:
            continue
        xy = rec[:2]
        # why: Linux LC_ALL=C 下 os.fsdecode 会把 UTF-8 中文路径解成 surrogate，导致 json.dumps().encode("utf-8") 崩溃。
        name = rec[3:].decode("utf-8", errors="replace")
        # 重命名/复制在 -z 模式下紧跟一个原路径条目
        if xy[:1] in (b"R", b"C") or xy[1:2] in (b"R", b"C"):
            if i < len(entries):
                old_name = entries[i].decode("utf-8", errors="replace")
                i += 1
                if old_name and old_name not in dirty:
                    entry_val, remaining = _read_regular_text_file(resolved_root, old_name, local_dirs, remaining)
                    if entry_val is not None:
                        dirty[old_name] = entry_val
        if not name:
            continue
        entry_val, remaining = _read_regular_text_file(resolved_root, name, local_dirs, remaining)
        if entry_val is not None:
            dirty[name] = entry_val
    return WorkspaceState(root=resolved_root, head=head, dirty_files=dirty)


def _workspace_delta(
    before: WorkspaceState,
    after: WorkspaceState,
    *,
    exclude_paths: set[str] | frozenset[str] | None = None,
) -> list[dict[str, Any]]:
    candidates = before.dirty_files.keys() | after.dirty_files.keys()
    if before.head and after.head and before.head != after.head:
        try:
            raw_diff = subprocess.check_output(
                ["git", "diff", "--name-only", "-z", before.head, after.head],
                cwd=after.root,
                env=_git_readonly_env(),
                stdin=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=10,
            )
            for item in raw_diff.split(b"\0"):
                if item:
                    # why: 同 _workspace_state，显式 UTF-8 解码以防 LC_ALL=C 下出现 surrogate。
                    candidates.add(item.decode("utf-8", errors="replace"))
        except (OSError, subprocess.SubprocessError):
            pass
    elif before.head is None and after.head is not None:
        # why: 空仓库（无 HEAD）在任务期间完成首次 commit 时，git diff 无法比较，需用 ls-tree 纳入首次提交的文件。
        try:
            raw_tree = subprocess.check_output(
                ["git", "ls-tree", "-r", "--name-only", "-z", after.head],
                cwd=after.root,
                env=_git_readonly_env(),
                stdin=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=10,
            )
            for item in raw_tree.split(b"\0"):
                if item:
                    candidates.add(item.decode("utf-8", errors="replace"))
        except (OSError, subprocess.SubprocessError):
            pass

    if exclude_paths:
        candidates.difference_update(exclude_paths)

    # 先排除未变化的本地编辑，避免它们占用批次名额。仅 HEAD 变化的路径仍需保留。
    paths = sorted(
        p for p in candidates
        if p not in before.dirty_files or before.dirty_files[p] != after.dirty_files.get(p)
    )
    records: list[dict[str, Any]] = []
    local_dirs: dict[Path, bool] = {}
    remaining = 16 * 1024 * 1024

    for path, existed_before, a in _workspace_baselines(before, paths):
        new_meta = after.dirty_files.get(path)

        # 解析变更后内容
        existed_after: bool
        if new_meta is not None:
            existed_after = True
            b: bytes | None = new_meta[2]
        else:
            disk_meta, remaining = _read_regular_text_file(after.root, path, local_dirs, remaining)
            if disk_meta is not None:
                existed_after = True
                b = disk_meta[2]
            else:
                existed_after = False
                b = b""

        if not existed_before and not existed_after:
            continue
        a_norm = _normalize_eol(a) if a is not None else None
        b_norm = _normalize_eol(b) if b is not None else None
        if existed_before and existed_after and a_norm is not None and b_norm is not None and a_norm == b_norm:
            continue

        action = "added" if not existed_before else "deleted" if not existed_after else "modified"
        item: dict[str, Any] = {"path": path, "action": action}
        if a_norm is not None and b_norm is not None:
            a_lines = a_norm.decode("utf-8", "replace").splitlines(keepends=True)
            b_lines = b_norm.decode("utf-8", "replace").splitlines(keepends=True)
            lines = list(difflib.unified_diff(a_lines, b_lines, path, path))
            lines = _annotate_unified_diff_hunks(
                path, lines, a_lines, b_lines, is_deleted=(action == "deleted")
            )
            item.update(
                diff="".join(ln if ln.endswith("\n") else ln + "\n" for ln in lines),
                added=sum(x.startswith("+") for x in lines[2:]),
                removed=sum(x.startswith("-") for x in lines[2:]),
            )
            if action == "modified":
                item["old_lines"] = len(a_lines)
        elif action == "modified" and a_norm is not None:
            item["old_lines"] = len(a_norm.decode("utf-8", "replace").splitlines(keepends=True))
        records.append(item)
    return records


@dataclass(frozen=True, slots=True)
class FileChangeSnapshot:
    path: str
    action: str  # "added" | "modified" | "deleted"
    added: int
    removed: int
    diffs: tuple[str, ...]
    from_workspace: bool
    old_lines: int | None = None


@dataclass(frozen=True, slots=True)
class ChangesSnapshot:
    task_id: str
    records: tuple[FileChangeSnapshot, ...]
    truncated_diff: bool = False


@dataclass(frozen=True)
class TaskChanges:
    task_id: str
    files: tuple[dict[str, Any], ...]
    diffs_by_path: tuple[tuple[str, str], ...]
    truncated_diff: bool = False

    @classmethod
    def from_snapshot(cls, snapshot: ChangesSnapshot) -> TaskChanges:
        ordered = sorted(snapshot.records, key=lambda r: r.path)
        files: list[dict[str, Any]] = []
        diffs_by_path: list[tuple[str, str]] = []
        for rec in ordered:
            combined = "\n".join(rec.diffs)
            sym_add, sym_mod, sym_rem, sym_public = _extract_symbols_from_diff(rec.path, combined)
            summary: dict[str, Any] = {
                "path": rec.path,
                "action": rec.action,
                "added": rec.added,
                "removed": rec.removed,
                "symbols_added": sym_add,
                "symbols_modified": sym_mod,
                "symbols_removed": sym_rem,
                "public_api_touched": sym_public,
            }
            if rec.from_workspace:
                summary["source"] = "workspace"
            if (
                rec.action == "modified"
                and rec.old_lines is not None
                and rec.old_lines >= 30
                and rec.removed / rec.old_lines >= 0.8
            ):
                summary["rewritten"] = True
            files.append(summary)
            diffs_by_path.append((rec.path, combined))
        return cls(
            task_id=snapshot.task_id,
            files=tuple(files),
            diffs_by_path=tuple(diffs_by_path),
            truncated_diff=snapshot.truncated_diff,
        )

    def format_changes(
        self,
        *,
        detail: str = "summary",
        path_filter: str | None = None,
        symbol: str | None = None,
        max_chars: int = 12000,
    ) -> str:
        norm_filter = path_filter.replace("\\", "/").strip() if path_filter else None

        def _matches_path(p: str) -> bool:
            if not norm_filter:
                return True
            return p == norm_filter or norm_filter in p

        if detail == "summary":
            selected = [f for f in self.files if _matches_path(f["path"])]
            persistence_touched = any(
                any(h in f["path"].lower() for h in _PERSISTENCE_HINTS)
                or any(
                    any(h in s.lower() for h in _PERSISTENCE_HINTS)
                    for s in (*f["symbols_added"], *f["symbols_modified"], *f["symbols_removed"])
                )
                for f in selected
            )
            public_api_touched = any(f["public_api_touched"] for f in selected)
            payload = {
                "task_id": self.task_id,
                "file_count": len(selected),
                "total_added": sum(int(f["added"]) for f in selected),
                "total_removed": sum(int(f["removed"]) for f in selected),
                "persistence_touched": persistence_touched,
                "public_api_touched": public_api_touched,
                "diff_truncated": self.truncated_diff,
                "files": selected,
            }
            return json.dumps(payload, ensure_ascii=False, indent=2)

        # detail == "diff"
        parts: list[str] = []
        for p, diff_text in self.diffs_by_path:
            if not _matches_path(p):
                continue
            chunk = _extract_symbol_diff(diff_text, symbol, path=p) if symbol else diff_text
            if chunk.strip():
                parts.append(f"=== {p} ===\n{chunk}")
        if not parts:
            return json.dumps(
                {
                    "task_id": self.task_id,
                    "matched": 0,
                    "message": "未找到匹配的变更片段（可能是只读任务、未修改该路径/符号，或变更记录为空）。",
                },
                ensure_ascii=False,
            )
        combined = "\n\n".join(parts)
        if max_chars > 0 and len(combined) > max_chars:
            combined = (
                combined[:max_chars]
                + f"\n\n[truncated: 仅展示前 {max_chars} 字符，可传 path/symbol 缩小范围或调大 max_chars]"
            )
        return combined


class LazyTaskChanges:
    """同一版本的变更在查询和归档间共享，首次解析仅持有视图自身的锁。"""

    def __init__(self, snapshot: ChangesSnapshot) -> None:
        self._snapshot = snapshot
        self._lock = threading.Lock()
        self._materialized: TaskChanges | None = None

    @property
    def task_id(self) -> str:
        return self._snapshot.task_id

    @property
    def snapshot(self) -> ChangesSnapshot:
        return self._snapshot

    def materialize(self) -> TaskChanges:
        cached = self._materialized
        if cached is not None:
            return cached
        with self._lock:
            if self._materialized is None:
                self._materialized = TaskChanges.from_snapshot(self._snapshot)
            return self._materialized

    def format_changes(
        self,
        *,
        detail: str = "summary",
        path_filter: str | None = None,
        symbol: str | None = None,
        max_chars: int = 12000,
    ) -> str:
        return self.materialize().format_changes(
            detail=detail,
            path_filter=path_filter,
            symbol=symbol,
            max_chars=max_chars,
        )


@dataclass
class PendingInterrupt:
    kind: str  # "approval" | "question"
    request_id: str
    rpc_id: str | int
    session_id: str
    tool_name: str | None = None
    call_id: str | None = None
    tool_input: dict[str, Any] | None = None
    reason: str | None = None
    questions: list[dict[str, Any]] | None = None


@dataclass(frozen=True)
class TaskReport:
    """结果快照不持有 SDK 进程、工具输入或事件流。"""

    session_id: str
    mode: str
    agent_mode: str
    reasoning_effort: str
    provider: str
    model: str
    cwd: Path
    add_dirs: tuple[str, ...]
    status: str
    header: str
    body: str
    log: str
    report_path: str = ""
    changes: TaskChanges | LazyTaskChanges | None = None
    log_path: str = ""

    def format_report(self, max_final_chars: int = 0) -> str:
        body = self.body
        if self.status == "completed" and 0 < max_final_chars < len(body):
            target = self.report_path or self.log
            body = body[:max_final_chars] + (
                f"\n\n[truncated: 仅展示前 {max_final_chars} 字符，完整结果见 {target}]"
            )
        return f"{self.header}\n---\n{body}"


class _SessionCloseTimeout(TimeoutError):
    def __init__(self, response: Future[Any]) -> None:
        super().__init__("等待 session/close 确认超时")
        self.response = response


class DshCompanionHost:
    """托管单个常驻 headless `dsh` 进程（通过 `dsh_companion.mjs` 并发承载多会话）。"""

    def __init__(
        self,
        *,
        cwd: Path,
        dsh_argv: list[str],
        dsh_extra_env: dict[str, str] | None = None,
        runtime_temp: _RuntimeTempRoot | None = None,
    ) -> None:
        self.cwd = cwd.resolve()
        self.dsh_argv = list(dsh_argv)
        self.dsh_extra_env = dict(dsh_extra_env or {})
        self._runtime_temp = runtime_temp if runtime_temp is not None else _RUNTIME_TEMP
        self.capabilities: dict[str, Any] = {}
        self.server_info: dict[str, Any] = {}
        self.stderr_lines: list[str] = []

        self._temp_patch_path: Path | None = None
        self._proc: subprocess.Popen[bytes] | None = None
        self._stdin_lock = threading.Lock()
        self._rpc_lock = threading.Lock()
        self._pending_rpcs: dict[str, Future[Any]] = {}
        self._rpc_counter = 0
        self._sessions_lock = threading.Lock()
        self._sessions: dict[str, DshSdkWorker] = {}
        self._closed = False
        self._out_thread: threading.Thread | None = None
        self._err_thread: threading.Thread | None = None

    @property
    def pid(self) -> int | None:
        return self._proc.pid if self._proc is not None else None

    def is_alive(self) -> bool:
        return (
            not self._closed
            and self._proc is not None
            and self._proc.poll() is None
        )

    def active_session_count(self) -> int:
        with self._sessions_lock:
            return len(self._sessions)

    def attach(self, session_id: str, worker: DshSdkWorker) -> None:
        with self._sessions_lock:
            self._sessions[session_id] = worker

    def detach(self, session_id: str, worker: DshSdkWorker) -> None:
        with self._sessions_lock:
            if self._sessions.get(session_id) is worker:
                self._sessions.pop(session_id, None)

    def start(self, init_timeout: float = 60.0) -> None:
        plugin_path = COMPANION_PLUGIN.resolve().as_posix()
        patch_text = (
            "- id: sdk-jsonrpc-server\n"
            "  disabled: true\n"
            "- insert:\n"
            "    - id: dsh-companion\n"
            f"      name: {json.dumps(plugin_path, ensure_ascii=False)}\n"
        )
        tmp_path = self._runtime_temp.make_temp_file(prefix="dsh_companion_", suffix=".yml")
        try:
            tmp_path.write_text(patch_text, encoding="utf-8")
            self._temp_patch_path = tmp_path

            cmd = [
                *self.dsh_argv,
                "--profile",
                "sdk-preset",
                "--patch",
                str(self._runtime_temp.ensure_models_patch()),
                "--patch",
                str(PATCH_SDK),
                "--patch",
                str(PATCH_ALL_PRESETS),
                "--patch",
                str(tmp_path),
            ]
            env = os.environ.copy()
            if self.dsh_extra_env:
                env.update(self.dsh_extra_env)
            _apply_child_temp_env(env, self._runtime_temp)
            env[ANTI_RECURSION_ENV] = "1"

            creationflags = 0
            popen_kwargs: dict[str, Any] = {}
            if os.name == "nt":
                creationflags = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
            else:
                # why: POSIX 下创建独立进程组，便于 _kill_process_tree 用 os.killpg 连同子孙进程一并回收。
                popen_kwargs["start_new_session"] = True

            self._proc = subprocess.Popen(
                cmd,
                cwd=str(self.cwd),
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                env=env,
                creationflags=creationflags,
                **popen_kwargs,
            )
        except Exception:
            try:
                tmp_path.unlink(missing_ok=True)
            except OSError:
                pass
            self._temp_patch_path = None
            raise
        self._out_thread = threading.Thread(target=self._read_stdout, daemon=True, name="dsh-companion-out")
        self._err_thread = threading.Thread(target=self._read_stderr, daemon=True, name="dsh-companion-err")
        self._out_thread.start()
        self._err_thread.start()

        try:
            res = self.rpc_call(
                "initialize",
                {
                    "cwd": str(self.cwd),
                    "approvalRequests": True,
                    "provider": DEFAULT_PROVIDER,
                    "model": DEFAULT_MODEL,
                    "reasoningEffort": DEFAULT_EFFORT,
                    "capabilities": {"userQuestions": True},
                },
                timeout=init_timeout,
                tag="init",
            )
        except Exception as exc:
            self.close(graceful=False)
            stderr_tail = "\n".join(self.stderr_lines[-10:])
            detail = f"{exc}" + (f"\nstderr:\n{stderr_tail}" if stderr_tail else "")
            raise RuntimeError(f"初始化 dsh companion 失败: {detail}") from exc

        caps = res.get("capabilities") if isinstance(res, dict) and isinstance(res.get("capabilities"), dict) else {}
        if caps.get("multiSession") is not True:
            self.close(graceful=False)
            raise CompanionUnsupportedError("后端未声明 capabilities.multiSession=true，回退到标准 sdk-preset 模式。")
        self.capabilities = caps
        if isinstance(res, dict) and isinstance(res.get("serverInfo"), dict):
            self.server_info = res["serverInfo"]

    def send_frame(self, frame: dict[str, Any]) -> None:
        if self._proc is None or self._proc.stdin is None:
            raise OSError("dsh companion stdin 不可用")
        raw = (json.dumps(frame, ensure_ascii=False) + "\n").encode("utf-8")
        with self._stdin_lock:
            self._proc.stdin.write(raw)
            self._proc.stdin.flush()

    def rpc_call(
        self,
        method: str,
        params: dict[str, Any] | None,
        timeout: float | None,
        tag: str = "host",
    ) -> Any:
        with self._rpc_lock:
            self._rpc_counter += 1
            rpc_id = f"cmp_{tag}_{self._rpc_counter}"
            fut: Future[Any] = Future()
            self._pending_rpcs[rpc_id] = fut

        frame: dict[str, Any] = {"jsonrpc": "2.0", "id": rpc_id, "method": method}
        if params is not None:
            frame["params"] = params
        try:
            self.send_frame(frame)
        except Exception:
            with self._rpc_lock:
                self._pending_rpcs.pop(rpc_id, None)
            raise

        try:
            return fut.result(timeout=timeout)
        except TimeoutError as exc:
            if method == "session/close":
                raise _SessionCloseTimeout(fut) from exc
            raise

    def cancel_session(self, session_id: str, timeout: float = 10.0) -> dict[str, Any]:
        if not self.is_alive():
            return {"cancelled": False}
        res = self.rpc_call("session/cancel", {"sessionId": session_id}, timeout=timeout, tag="cancel")
        return res if isinstance(res, dict) else {"cancelled": True}

    def close_session(self, session_id: str, timeout: float = 10.0) -> dict[str, Any]:
        if not self.is_alive():
            return {"closed": False}
        res = self.rpc_call("session/close", {"sessionId": session_id}, timeout=timeout, tag="close")
        return res if isinstance(res, dict) else {"closed": True}

    def _fail_all_pending(self, exc: Exception) -> None:
        with self._rpc_lock:
            pending = list(self._pending_rpcs.values())
            self._pending_rpcs.clear()
        for fut in pending:
            if not fut.done():
                fut.set_exception(exc)

    def _read_stderr(self) -> None:
        assert self._proc is not None and self._proc.stderr is not None
        try:
            for raw in self._proc.stderr:
                line = raw.decode("utf-8", errors="replace").rstrip("\r\n")
                self.stderr_lines.append(line)
                if len(self.stderr_lines) > MAX_STDERR_TAIL:
                    self.stderr_lines = self.stderr_lines[-MAX_STDERR_TAIL:]
        except OSError:
            pass

    def _read_stdout(self) -> None:
        assert self._proc is not None and self._proc.stdout is not None
        try:
            for raw in self._proc.stdout:
                line = raw.decode("utf-8", errors="replace")
                stripped = line.strip()
                if not stripped:
                    continue
                try:
                    frame = json.loads(stripped)
                except json.JSONDecodeError:
                    continue
                if isinstance(frame, dict):
                    self._handle_incoming_frame(line, frame)
        except OSError:
            pass
        finally:
            self._fail_all_pending(EOFError("dsh companion stdout 流已关闭"))
            with self._sessions_lock:
                workers = list(self._sessions.values())
            for w in workers:
                w._handle_stream_closed("dsh companion 子进程意外退出")

    def _handle_incoming_frame(self, raw_line: str, frame: dict[str, Any]) -> None:
        has_id = "id" in frame and frame["id"] is not None
        method = frame.get("method")
        if has_id and isinstance(method, str):
            params = frame.get("params") if isinstance(frame.get("params"), dict) else {}
            sid = str(params.get("sessionId") or "")
            with self._sessions_lock:
                worker = self._sessions.get(sid)
            if worker is not None:
                worker._write_raw_log_line(raw_line)
                worker._handle_server_request(frame["id"], method, params)
                return
            try:
                if method == "approval/request":
                    self.send_frame({"jsonrpc": "2.0", "id": frame["id"], "result": {"outcome": "cancelled"}})
                elif method == "user-question/ask":
                    self.send_frame({"jsonrpc": "2.0", "id": frame["id"], "result": {"cancelled": True}})
                else:
                    self.send_frame({"jsonrpc": "2.0", "id": frame["id"], "error": {"code": -32601, "message": f"unknown session for {method}"}})
            except OSError:
                pass
            return

        if has_id:
            rpc_id = str(frame["id"])
            with self._rpc_lock:
                fut = self._pending_rpcs.pop(rpc_id, None)
            if fut is None or fut.done():
                return
            err = frame.get("error")
            if isinstance(err, dict):
                fut.set_exception(RuntimeError(str(err.get("message") or "JSON-RPC error")))
            else:
                fut.set_result(frame.get("result"))
            return

        if isinstance(method, str):
            params = frame.get("params") if isinstance(frame.get("params"), dict) else {}
            sid = str(params.get("sessionId") or "")
            with self._sessions_lock:
                worker = self._sessions.get(sid)
            if worker is not None:
                worker._write_raw_log_line(raw_line)
                worker._handle_notification(method, params)

    def close(self, graceful: bool = True) -> None:
        if self._closed:
            return
        self._closed = True
        with self._sessions_lock:
            workers = list(self._sessions.values())
            self._sessions.clear()
        for w in workers:
            w._handle_stream_closed("dsh companion 已关闭")

        if graceful and self._proc is not None and self._proc.poll() is None:
            try:
                self.rpc_call("shutdown", {}, timeout=3.0, tag="shutdown")
            except Exception:
                pass
            try:
                self._proc.wait(timeout=3.0)
            except subprocess.TimeoutExpired:
                pass

        if self._proc is not None:
            _kill_process_tree(self._proc)
            try:
                self._proc.wait(timeout=2.0)
            except subprocess.TimeoutExpired:
                pass
            for pipe in (self._proc.stdin, self._proc.stdout, self._proc.stderr):
                if pipe is not None:
                    try:
                        pipe.close()
                    except OSError:
                        pass

        self._fail_all_pending(RuntimeError("dsh companion 已关闭"))
        if self._out_thread is not None:
            self._out_thread.join(timeout=2.0)
        if self._err_thread is not None:
            self._err_thread.join(timeout=2.0)
        if self._temp_patch_path is not None:
            try:
                self._temp_patch_path.unlink(missing_ok=True)
            except OSError:
                pass
            self._temp_patch_path = None


class DshSdkWorker:
    """管理单个 `dsh --profile sdk-preset` 子进程与单会话状态机（支持挂载共享 DshCompanionHost）。"""

    def __init__(
        self,
        *,
        task_id: str,
        session_id: str,
        resumed_from_disk: bool,
        agent_mode: str,
        reasoning_effort: str,
        provider: str,
        model: str,
        mode: str,
        is_write_task: bool = True,
        cwd: Path,
        add_dirs: list[str],
        label: str | None,
        repo_root: Path,
        log_dir: Path,
        dsh_argv: list[str],
        dsh_extra_env: dict[str, str] | None = None,
        on_state_change: Callable[[], None] | None = None,
        host: DshCompanionHost | None = None,
        runtime_temp: _RuntimeTempRoot | None = None,
    ) -> None:
        self.task_id = task_id
        self.session_id = session_id
        self.resumed_from_disk = resumed_from_disk
        self.mode = mode
        self.is_write_task = is_write_task
        self.agent_mode = agent_mode
        self.reasoning_effort = reasoning_effort
        self.provider = provider
        self.model = model
        self.cwd = cwd
        self.add_dirs = list(add_dirs)
        self.label = label
        # Standalone global MCP mode: if cwd lies outside the default repo_root,
        # scope git diff & path normalization to cwd's own repository root.
        try:
            cwd.resolve().relative_to(repo_root.resolve())
            self.repo_root = repo_root
        except ValueError:
            self.repo_root = _detect_git_root(cwd) or cwd.resolve()
        self.log_dir = log_dir
        self.dsh_argv = list(dsh_argv)
        self.dsh_extra_env = dict(dsh_extra_env or {})
        self._on_state_change = on_state_change
        self._host = host
        self._runtime_temp = runtime_temp if runtime_temp is not None else _RUNTIME_TEMP
        self._pending_close: Future[Any] | None = None
        self.sessions_served: int = 1
        self._served_session_ids: set[str] = {session_id}

        self.cond = threading.Condition()
        self.status: str = "starting"
        self.phase: str = "starting"
        self.steps: int = 0
        self.tool_calls: int = 0
        self.read_calls: int = 0
        self.write_calls: int = 0
        self.read_file_counts: dict[str, int] = {}
        self.current_tool: str | None = None
        self.inflight_tools: dict[str, str] = {}
        self.last_write_at: float | None = None
        self._pending_writes: dict[str, list[dict[str, Any]]] = {}
        self._file_changes: dict[str, FileChangeRecord] = {}
        self._changes_cache: LazyTaskChanges | None = None
        self._workspace_paths: set[str] = set()
        self._diff_bytes: int = 0
        self._diff_truncated: bool = False
        self.total_tokens: int = 0
        self.has_tokens: bool = False
        self.uncached_input_tokens: int = 0
        self.has_uncached_input: bool = False
        self.cache_read_tokens: int = 0
        self.has_cache_read: bool = False
        self.output_tokens: int = 0
        self.has_output: bool = False
        self.reasoning_tokens: int = 0
        self.has_reasoning: bool = False
        self.peak_context_tokens: int = 0
        self.compactions: int = 0
        self.prunes: int = 0
        self.last_assistant_text: str = ""
        self.turn_reason: Any = None
        self.error: str | None = None
        self.pending_request: PendingInterrupt | None = None
        self.stderr_lines: list[str] = []
        self.tool_call_inputs: dict[str, dict[str, Any]] = {}
        self.state_seq: int = 0
        self.finished_at: float | None = None
        self.started_at = self.last_event_at = time.monotonic()
        self.closed: bool = False

        _ensure_log_dir(self.log_dir)
        stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        self.log_path = self.log_dir / f"{stamp}_{self.task_id}.jsonl"
        self.report_path = self.log_dir / f"{stamp}_{self.task_id}.report.md"
        self._report_written: bool = False
        self.stderr_log_path = self.log_dir / f"{stamp}_{self.task_id}.stderr.log"
        self._log_lock = threading.Lock()
        self._log_fp = self.log_path.open("w", encoding="utf-8", newline="\n", buffering=LOG_BUFFER_BYTES)
        self._last_log_flush_at = time.monotonic()

        self._temp_patch_path: Path | None = None
        self._proc: subprocess.Popen[bytes] | None = None
        self._stdin_lock = threading.Lock()
        self._rpc_lock = threading.Lock()
        self._pending_rpcs: dict[str, Future[Any]] = {}
        self._rpc_counter = 0
        self._turn_generation = 0
        self._out_thread: threading.Thread | None = None
        self._err_thread: threading.Thread | None = None

    @property
    def is_companion(self) -> bool:
        return self._host is not None

    def start(self, init_timeout: float = 60.0) -> None:
        if self._host is not None:
            self._host.attach(self.session_id, self)
            try:
                if self.resumed_from_disk:
                    resume_params: dict[str, Any] = {
                        "sessionId": self.session_id,
                        "agentPreset": self.agent_mode,
                        "provider": self.provider,
                        "model": self.model,
                        "reasoningEffort": self.reasoning_effort,
                        "cwd": str(self.cwd),
                    }
                    if self.mode:
                        resume_params["permissionMode"] = self.mode
                    self._rpc_call("session/resume", resume_params, timeout=init_timeout)
            except Exception as exc:
                self._host.detach(self.session_id, self)
                self.close(graceful=False)
                stderr_tail = "\n".join(self._host.stderr_lines[-10:])
                detail = f"{exc}" + (f"\nstderr:\n{stderr_tail}" if stderr_tail else "")
                raise RuntimeError(f"在 companion 进程上初始化/恢复会话失败: {detail}") from exc
            with self.cond:
                self.status = "idle"
                self.phase = "idle"
                self.state_seq += 1
                self.cond.notify_all()
            return

        cmd = [
            *self.dsh_argv,
            "--profile",
            "sdk-preset",
            "--patch",
            str(self._runtime_temp.ensure_models_patch()),
            "--patch",
            str(PATCH_SDK),
            "--patch",
            str(_THIS_DIR / f"{self.agent_mode}.yml"),
        ]
        tmp_path: Path | None = None
        try:
            if self.add_dirs and self.mode == "workspace-write":
                physical_dirs = [os.path.realpath(d) for d in self.add_dirs]
                patch_lines = [
                    "- id: sandbox-policy",
                    "  name: \"@deepseek-ai/dsh-sandbox-policy\"",
                    "  config:",
                    "    mode: workspace-write",
                    f"    workspaceRoot: {json.dumps(os.path.realpath(str(self.cwd)), ensure_ascii=False)}",
                    "    additionalWritableRoots:",
                ]
                for d in physical_dirs:
                    patch_lines.append(f"      - {json.dumps(d, ensure_ascii=False)}")
                tmp_path = self._runtime_temp.make_temp_file(prefix="dsh_add_dirs_", suffix=".yml")
                tmp_path.write_text("\n".join(patch_lines) + "\n", encoding="utf-8")
                self._temp_patch_path = tmp_path
                cmd.extend(["--patch", str(tmp_path)])

            env = os.environ.copy()
            if self.dsh_extra_env:
                env.update(self.dsh_extra_env)
            _apply_child_temp_env(env, self._runtime_temp)
            env["DSH_PERMISSION_MODE"] = self.mode
            env[ANTI_RECURSION_ENV] = "1"

            creationflags = 0
            popen_kwargs: dict[str, Any] = {}
            if os.name == "nt":
                creationflags = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
            else:
                # why: POSIX 下创建独立进程组，便于 _kill_process_tree 用 os.killpg 连同子孙进程一并回收。
                popen_kwargs["start_new_session"] = True

            self._proc = subprocess.Popen(
                cmd,
                cwd=str(self.cwd),
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                env=env,
                creationflags=creationflags,
                **popen_kwargs,
            )
        except Exception:
            if tmp_path is not None:
                try:
                    tmp_path.unlink(missing_ok=True)
                except OSError:
                    pass
                self._temp_patch_path = None
            raise

        self._out_thread = threading.Thread(target=self._read_stdout, daemon=True)
        self._err_thread = threading.Thread(target=self._read_stderr, daemon=True)
        self._out_thread.start()
        self._err_thread.start()

        try:
            self._rpc_call(
                "initialize",
                {
                    "cwd": str(self.cwd),
                    "approvalRequests": True,
                    "provider": self.provider,
                    "model": self.model,
                    "reasoningEffort": self.reasoning_effort,
                    "capabilities": {"userQuestions": True},
                },
                timeout=init_timeout,
            )
            if self.resumed_from_disk:
                resume_params: dict[str, Any] = {"sessionId": self.session_id}
                if self.mode:
                    resume_params["permissionMode"] = self.mode
                self._rpc_call("session/resume", resume_params, timeout=init_timeout)
        except Exception as exc:
            self.close(graceful=False)
            stderr_tail = "\n".join(self.stderr_lines[-10:])
            detail = f"{exc}" + (f"\nstderr:\n{stderr_tail}" if stderr_tail else "")
            raise RuntimeError(f"初始化 dsh --profile sdk-preset 失败: {detail}") from exc

        with self.cond:
            self.status = "idle"
            self.phase = "idle"
            self.state_seq += 1
            self.cond.notify_all()

    def _emit_state_change(self) -> None:
        cb = self._on_state_change
        if cb is not None:
            try:
                cb()
            except Exception:
                pass

    def _flush_log(self) -> None:
        with self._log_lock:
            try:
                if not self._log_fp.closed:
                    self._log_fp.flush()
                    self._last_log_flush_at = time.monotonic()
            except OSError:
                pass

    def _rotate_log_file(self, task_id: str) -> str:
        _ensure_log_dir(self.log_dir)
        stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        new_log_path = self.log_dir / f"{stamp}_{task_id}.jsonl"
        with self._log_lock:
            old_fp = self._log_fp
            try:
                if not old_fp.closed:
                    old_fp.flush()
                    old_fp.close()
            except OSError:
                pass
            self.log_path = new_log_path
            self._log_fp = self.log_path.open(
                "w", encoding="utf-8", newline="\n", buffering=LOG_BUFFER_BYTES
            )
            self._last_log_flush_at = time.monotonic()
        return stamp

    def rebind_session(
        self,
        *,
        task_id: str,
        session_id: str,
        resumed_from_disk: bool,
        is_write_task: bool,
        label: str | None,
        init_timeout: float = 60.0,
    ) -> None:
        """将空闲中的现有 dsh 进程安全复用到新会话（或需 resume 的旧会话）。"""
        if not self.is_alive():
            raise RuntimeError("dsh worker 进程已退出，无法复用。")
        need_resume = resumed_from_disk and session_id not in self._served_session_ids
        if need_resume:
            resume_params: dict[str, Any] = {"sessionId": session_id}
            if self.mode:
                resume_params["permissionMode"] = self.mode
            self._rpc_call("session/resume", resume_params, timeout=init_timeout)
        stamp = self._rotate_log_file(task_id)
        with self.cond:
            self.session_id = session_id
            self.resumed_from_disk = resumed_from_disk
            self.is_write_task = is_write_task
            self.label = label
            if session_id not in self._served_session_ids:
                self._served_session_ids.add(session_id)
                self.sessions_served += 1
        self.prepare_turn(task_id, stamp=stamp)

    def is_alive(self) -> bool:
        if self._host is not None:
            return not self.closed and self._host.is_alive()
        return (
            not self.closed
            and self._proc is not None
            and self._proc.poll() is None
        )

    def prepare_turn(self, task_id: str, *, stamp: str | None = None) -> None:
        with self.cond:
            if self.closed or not self.is_alive():
                raise RuntimeError("dsh worker 进程已退出，无法继续执行。")
            if self.status in {"running", "needs_approval", "needs_input", "starting"}:
                raise RuntimeError(f"会话 {self.session_id} 当前状态为 {self.status}，无法并发派发新回合。")
            self._turn_generation += 1
            self.task_id = task_id
            effective_stamp = stamp if stamp is not None else datetime.now().strftime("%Y%m%d_%H%M%S")
            self.report_path = self.log_dir / f"{effective_stamp}_{self.task_id}.report.md"
            self.stderr_log_path = self.log_dir / f"{effective_stamp}_{self.task_id}.stderr.log"
            self._report_written = False
            self.started_at = self.last_event_at = time.monotonic()
            self.tool_call_inputs.clear()
            self.status = "running"
            self.phase = "thinking"
            self.steps = 0
            self.tool_calls = 0
            self.read_calls = 0
            self.write_calls = 0
            self.read_file_counts.clear()
            self.current_tool = None
            self.inflight_tools.clear()
            self.last_write_at = None
            self._pending_writes.clear()
            self._file_changes.clear()
            self._changes_cache = None
            self._workspace_paths.clear()
            self._diff_bytes = 0
            self._diff_truncated = False
            self.total_tokens = 0
            self.has_tokens = False
            self.uncached_input_tokens = 0
            self.has_uncached_input = False
            self.cache_read_tokens = 0
            self.has_cache_read = False
            self.output_tokens = 0
            self.has_output = False
            self.reasoning_tokens = 0
            self.has_reasoning = False
            self.peak_context_tokens = 0
            self.compactions = 0
            self.prunes = 0
            self.last_assistant_text = ""
            self.turn_reason = None
            self.error = None
            self.pending_request = None
            self.finished_at = None
            self.state_seq += 1
            self.cond.notify_all()

    def _commit_write_records_locked(self, records: list[dict[str, Any]]) -> None:
        if not records:
            return
        self.last_write_at = time.monotonic()
        for item in records:
            path = str(item.get("path") or "").strip()
            if not path:
                continue
            action = str(item.get("action") or "modified")
            added = int(item.get("added") or 0)
            removed = int(item.get("removed") or 0)
            diff_text = str(item.get("diff") or "")
            rec = self._file_changes.get(path)
            if rec is None:
                rec = FileChangeRecord(path=path, action=action)
                self._file_changes[path] = rec
            elif action == "deleted":
                rec.action = "deleted"
            rec.added += added
            rec.removed += removed
            if item.get("old_lines") is not None and rec.old_lines is None:
                rec.old_lines = int(item["old_lines"])
            if diff_text:
                encoded_len = len(diff_text.encode("utf-8", errors="ignore"))
                if self._diff_bytes + encoded_len <= MAX_DIFF_BYTES_PER_TASK:
                    rec.diffs.append(diff_text)
                    self._diff_bytes += encoded_len
                else:
                    self._diff_truncated = True
            self._changes_cache = None

    def _flush_pending_writes_locked(self) -> None:
        if not self._pending_writes:
            return
        for records in self._pending_writes.values():
            self._commit_write_records_locked(records)
        self._pending_writes.clear()

    def _claim_report_write_locked(self) -> tuple[Path, str] | None:
        if self._report_written:
            return None
        path = self.report_path
        status = self.status
        text = self.last_assistant_text.strip()
        error = self.error
        self._report_written = True
        content = text if status == "completed" else (f"错误: {error or status}" + (f"\n\n{text}" if text else ""))
        return path, (content or "(empty output)") + "\n"

    @staticmethod
    def _write_report_content(path: Path, payload: str) -> None:
        try:
            _ensure_log_dir(path.parent)
            path.write_text(payload, encoding="utf-8")
        except OSError:
            pass

    def write_report_file(self, pending: tuple[Path, str] | None = None) -> None:
        if pending is None:
            with self.cond:
                pending = self._claim_report_write_locked()
        if pending is not None:
            self._write_report_content(pending[0], pending[1])

    def start_turn(self, task_text: str, timeout: float = 30.0) -> None:
        turn_gen = self._turn_generation
        # 仅真正占用写锁的任务才采集全仓 Git 基线；只读角色（recon/verify）免做 2N 次全仓扫描。
        before = _workspace_state(self.repo_root) if self.is_write_task else None
        prompt_params: dict[str, Any] = {
            "sessionId": self.session_id,
            "contentBlocks": [{"type": "text", "text": task_text}],
        }
        if self._host is not None:
            self._host.attach(self.session_id, self)
            prompt_params["agentPreset"] = self.agent_mode
            prompt_params["provider"] = self.provider
            prompt_params["model"] = self.model
            prompt_params["reasoningEffort"] = self.reasoning_effort
            prompt_params["cwd"] = str(self.cwd)
            if self.mode:
                prompt_params["permissionMode"] = self.mode
        try:
            # Preserve the route across worker eviction and MCP restarts (skip rewrite if unchanged).
            binding = self.log_dir / "sessions" / f"{self.session_id}.json"
            route = SessionModel(self.provider, self.model, self.reasoning_effort)
            payload = json.dumps(route._asdict())
            need_write = True
            try:
                if binding.is_file() and binding.read_text(encoding="utf-8") == payload:
                    need_write = False
            except OSError:
                need_write = True
            if need_write:
                binding.parent.mkdir(parents=True, exist_ok=True)
                tmp = binding.with_suffix(f".{uuid.uuid4().hex}.tmp")
                try:
                    tmp.write_text(payload, encoding="utf-8")
                    tmp.replace(binding)
                except Exception:
                    try:
                        tmp.unlink(missing_ok=True)
                    except OSError:
                        pass
                    raise
            self._rpc_call(
                "session/prompt",
                prompt_params,
                timeout=timeout,
            )
        except Exception as exc:
            with self.cond:
                if self.closed or self.status == "cancelled":
                    return
                self.status = "failed"
                self.phase = "failed"
                self.current_tool = None
                self.inflight_tools.clear()
                self.error = f"发送 session/prompt 失败: {exc}"
                self.finished_at = time.monotonic()
                self.state_seq += 1
                self.cond.notify_all()
            self.write_report_file()
            self._flush_log()
            self._emit_state_change()
            return

        waiter = threading.Thread(
            target=self._wait_turn_loop,
            args=(turn_gen, before),
            daemon=True,
        )
        waiter.start()

    def _wait_turn_loop(self, turn_gen: int, before: WorkspaceState | None) -> None:
        failure = None
        try:
            self._rpc_call(
                "session/wait",
                {"sessionId": self.session_id},
                timeout=None,
            )
        except Exception as exc:
            failure = str(exc)

        with self.cond:
            if self._turn_generation != turn_gen or self.status == "cancelled":
                return
            self._flush_pending_writes_locked()
            known_paths = set(self._file_changes.keys())

        after = _workspace_state(self.repo_root) if before is not None else None
        delta = (
            _workspace_delta(before, after, exclude_paths=known_paths)
            if before is not None and after is not None
            else []
        )
        with self.cond:
            if self._turn_generation != turn_gen or self.status == "cancelled":
                return
            self._flush_pending_writes_locked()
            # 仅补齐未被结构化写工具覆盖的变化，避免重复计数。
            missing = [r for r in delta if r["path"] not in self._file_changes]
            self._workspace_paths.update(r["path"] for r in missing)
            self._commit_write_records_locked(missing)
            if self.is_write_task and (after is None or any("diff" not in r for r in missing)):
                self._diff_truncated = True
                self._changes_cache = None
            self.pending_request = None
            self.status = self.phase = "failed" if failure is not None else "completed"
            if failure is not None:
                self.error = failure
            self.current_tool = None
            self.inflight_tools.clear()
            self.finished_at = time.monotonic()
            self.state_seq += 1
            self.cond.notify_all()
        self.write_report_file()
        self._flush_log()
        self._emit_state_change()

    def respond_approval(self, request_id: str, decision: str) -> None:
        outcome_map = {
            "allow": "allowed-once",
            "reject": "rejected",
            "cancel": "cancelled",
        }
        if decision not in outcome_map:
            raise ValueError(f"非法审批决策: {decision}（仅支持 allow/reject/cancel）")
        with self.cond:
            req = self.pending_request
            if req is None or req.kind != "approval" or req.request_id != request_id:
                raise ValueError(
                    f"未找到匹配的待审批请求 request_id={request_id}；"
                    f"请调用 dsh_manage(action='status', task_id='{self.task_id}') 确认当前挂起的 request_id。"
                )
            rpc_id = req.rpc_id
            self.pending_request = None
            self.status = "running"
            self.phase = "thinking"
            self.state_seq += 1
            self.cond.notify_all()

        self._send_frame({
            "jsonrpc": "2.0",
            "id": rpc_id,
            "result": {"outcome": outcome_map[decision]},
        })

    def respond_question(
        self,
        request_id: str,
        answers: list[dict[str, Any]] | None,
        cancelled: bool,
    ) -> None:
        with self.cond:
            req = self.pending_request
            if req is None or req.kind != "question" or req.request_id != request_id:
                raise ValueError(
                    f"未找到匹配的待回答提问 request_id={request_id}；"
                    f"请调用 dsh_manage(action='status', task_id='{self.task_id}') 确认当前挂起的 request_id。"
                )
            rpc_id = req.rpc_id
            self.pending_request = None
            self.status = "running"
            self.phase = "thinking"
            self.state_seq += 1
            self.cond.notify_all()

        result: dict[str, Any] = (
            {"cancelled": True} if cancelled else {"answers": answers or []}
        )
        self._send_frame({"jsonrpc": "2.0", "id": rpc_id, "result": result})

    def run_command(self, line: str, timeout: float = 60.0) -> dict[str, Any]:
        with self.cond:
            if self.closed or not self.is_alive():
                raise RuntimeError(
                    f"任务 {self.task_id} 的 dsh 进程已退出，无法执行 {line!r}；"
                    f"请省略 session_id 或传入 session_id={self.session_id} 启动新回合。"
                )
            if self.status in {"running", "starting"}:
                raise RuntimeError(
                    f"任务 {self.task_id} 仍在运行中，无法执行 {line!r}；"
                    f"请先调用 dsh_wait(task_ids=['{self.task_id}']) 等待完成。"
                )
            if self.status in {"needs_approval", "needs_input"}:
                raise RuntimeError(
                    f"任务 {self.task_id} 正在等待交互（{self.status}），无法执行 {line!r}；"
                    "请先通过 dsh_approve/dsh_answer 完成当前交互。"
                )
        try:
            res = self._rpc_call(
                "session/query",
                {
                    "sessionId": self.session_id,
                    "contentBlocks": [{"type": "text", "text": line}],
                },
                timeout=timeout,
            )
        except Exception as exc:
            raise RuntimeError(
                f"执行 {line!r}（session/query）失败: {exc}；"
                "若底层 dsh 不支持 session/query 或会话已满，请省略 session_id 启动新会话。"
            ) from exc
        self._flush_log()
        return res if isinstance(res, dict) else {"result": res}

    def cancel_turn(self) -> None:
        if self._host is not None:
            try:
                self._host.cancel_session(self.session_id)
            except Exception:
                pass

    def _close_companion_session(self) -> bool:
        assert self._host is not None
        if self._host.is_alive():
            try:
                # Companion 在释放句柄前就移除会话。超时后复用原响应，不能靠再次 close 确认。
                if self._pending_close is not None:
                    if not self._pending_close.done():
                        return False
                    response, self._pending_close = self._pending_close, None
                    result = response.result()
                else:
                    result = self._host.close_session(self.session_id)
                if result.get("closed") is True:
                    return True
            except _SessionCloseTimeout as exc:
                self._pending_close = exc.response
            except Exception:
                pass
        # Host 在开始关闭时就会设置 _closed，进程退出前不能据此释放写锁。
        return self._host._proc is None or self._host._proc.poll() is not None

    def stop_for_cancel(self) -> bool:
        if self.is_companion and self._pending_close is None:
            self.cancel_turn()
        if not self.closed:
            return self.close()
        # 上次本地清理已完成，但远端关闭未确认。重试时不重复关闭日志和管道。
        if self._host is not None:
            return self._close_companion_session()
        if self._proc is not None:
            _kill_process_tree(self._proc)
        return self._proc is None or self._proc.poll() is not None

    def close(self, graceful: bool = True) -> bool:
        with self.cond:
            if self.closed:
                return False
            self.closed = True
            req = self.pending_request
            self.pending_request = None
            self.cond.notify_all()

        if self._host is not None:
            if req is not None and self._host.is_alive():
                try:
                    if req.kind == "approval":
                        self._send_frame({
                            "jsonrpc": "2.0",
                            "id": req.rpc_id,
                            "result": {"outcome": "cancelled"},
                        })
                    elif req.kind == "question":
                        self._send_frame({
                            "jsonrpc": "2.0",
                            "id": req.rpc_id,
                            "result": {"cancelled": True},
                        })
                except OSError:
                    pass
            self._host.detach(self.session_id, self)
            stopped = graceful and self._close_companion_session()
            with self._log_lock:
                try:
                    if not self._log_fp.closed:
                        self._log_fp.flush()
                        self._log_fp.close()
                except OSError:
                    pass
            return stopped

        if req is not None and self._proc is not None and self._proc.poll() is None:
            try:
                if req.kind == "approval":
                    self._send_frame({
                        "jsonrpc": "2.0",
                        "id": req.rpc_id,
                        "result": {"outcome": "cancelled"},
                    })
                elif req.kind == "question":
                    self._send_frame({
                        "jsonrpc": "2.0",
                        "id": req.rpc_id,
                        "result": {"cancelled": True},
                    })
            except OSError:
                pass

        if graceful and self._proc is not None and self._proc.poll() is None:
            try:
                self._rpc_call("shutdown", {}, timeout=2.0)
            except Exception:
                pass
            try:
                self._proc.wait(timeout=2.0)
            except subprocess.TimeoutExpired:
                pass

        if self._proc is not None:
            _kill_process_tree(self._proc)
            try:
                self._proc.wait(timeout=2.0)
            except subprocess.TimeoutExpired:
                pass
            for pipe in (self._proc.stdin, self._proc.stdout, self._proc.stderr):
                if pipe is not None:
                    try:
                        pipe.close()
                    except OSError:
                        pass

        self._fail_all_pending(RuntimeError("dsh worker 已关闭"))

        if self._out_thread is not None:
            self._out_thread.join(timeout=2.0)
        if self._err_thread is not None:
            self._err_thread.join(timeout=2.0)

        with self._log_lock:
            try:
                if not self._log_fp.closed:
                    self._log_fp.flush()
                    self._log_fp.close()
            except OSError:
                pass

        non_empty = [line for line in self.stderr_lines if line.strip() != ""]
        if non_empty:
            try:
                self.stderr_log_path.write_text(
                    "\n".join(self.stderr_lines) + "\n",
                    encoding="utf-8",
                )
            except OSError:
                pass

        if self._temp_patch_path is not None:
            try:
                self._temp_patch_path.unlink(missing_ok=True)
            except OSError:
                pass
            self._temp_patch_path = None
        return self._proc is None or self._proc.poll() is not None

    def _rpc_call(
        self,
        method: str,
        params: dict[str, Any] | None,
        timeout: float | None,
    ) -> Any:
        if self._host is not None:
            return self._host.rpc_call(method, params, timeout, tag=self.task_id)
        with self._rpc_lock:
            self._rpc_counter += 1
            rpc_id = f"sdk_{self.task_id}_{self._rpc_counter}"
            fut: Future[Any] = Future()
            self._pending_rpcs[rpc_id] = fut

        frame: dict[str, Any] = {"jsonrpc": "2.0", "id": rpc_id, "method": method}
        if params is not None:
            frame["params"] = params
        try:
            self._send_frame(frame)
        except Exception:
            with self._rpc_lock:
                self._pending_rpcs.pop(rpc_id, None)
            raise

        return fut.result(timeout=timeout)

    def _send_frame(self, frame: dict[str, Any]) -> None:
        if self._host is not None:
            self._host.send_frame(frame)
            return
        if self._proc is None or self._proc.stdin is None:
            raise OSError("dsh stdin 不可用")
        raw = (json.dumps(frame, ensure_ascii=False) + "\n").encode("utf-8")
        with self._stdin_lock:
            self._proc.stdin.write(raw)
            self._proc.stdin.flush()

    def _fail_all_pending(self, exc: Exception) -> None:
        with self._rpc_lock:
            pending = list(self._pending_rpcs.values())
            self._pending_rpcs.clear()
        for fut in pending:
            if not fut.done():
                fut.set_exception(exc)

    def _read_stderr(self) -> None:
        assert self._proc is not None and self._proc.stderr is not None
        try:
            for raw in self._proc.stderr:
                line = raw.decode("utf-8", errors="replace").rstrip("\r\n")
                self.stderr_lines.append(line)
                if len(self.stderr_lines) > MAX_STDERR_TAIL:
                    self.stderr_lines = self.stderr_lines[-MAX_STDERR_TAIL:]
        except OSError:
            pass

    def _write_raw_log_line(self, line: str) -> None:
        now = time.monotonic()
        with self._log_lock:
            try:
                if not self._log_fp.closed:
                    self._log_fp.write(line)
                    if (now - self._last_log_flush_at) >= LOG_FLUSH_INTERVAL_SEC:
                        self._log_fp.flush()
                        self._last_log_flush_at = now
            except OSError:
                pass

    def _handle_stream_closed(self, error_msg: str) -> None:
        self._flush_log()
        self._fail_all_pending(EOFError(error_msg))
        with self.cond:
            if not self.closed and self.status in {"running", "needs_approval", "needs_input"}:
                self._flush_pending_writes_locked()
                self.status = "failed"
                self.phase = "failed"
                self.current_tool = None
                self.inflight_tools.clear()
                self.error = self.error or error_msg
                self.pending_request = None
                self.finished_at = time.monotonic()
                self.state_seq += 1
                self.cond.notify_all()
                should_write = True
            else:
                should_write = False
        if should_write:
            self.write_report_file()
            self._emit_state_change()

    def _read_stdout(self) -> None:
        assert self._proc is not None and self._proc.stdout is not None
        try:
            for raw in self._proc.stdout:
                line = raw.decode("utf-8", errors="replace")
                self._write_raw_log_line(line)
                stripped = line.strip()
                if not stripped:
                    continue
                try:
                    frame = json.loads(stripped)
                except json.JSONDecodeError:
                    continue
                if isinstance(frame, dict):
                    self._handle_incoming_frame(frame)
        except OSError:
            pass
        finally:
            self._handle_stream_closed("dsh 子进程意外退出")

    def _handle_incoming_frame(self, frame: dict[str, Any]) -> None:
        has_id = "id" in frame and frame["id"] is not None
        method = frame.get("method")
        if has_id and isinstance(method, str):
            self._handle_server_request(
                frame["id"],
                method,
                frame.get("params") if isinstance(frame.get("params"), dict) else {},
            )
            return
        if has_id:
            rpc_id = str(frame["id"])
            with self._rpc_lock:
                fut = self._pending_rpcs.pop(rpc_id, None)
            if fut is None or fut.done():
                return
            err = frame.get("error")
            if isinstance(err, dict):
                fut.set_exception(RuntimeError(str(err.get("message") or "JSON-RPC error")))
            else:
                fut.set_result(frame.get("result"))
            return
        if isinstance(method, str):
            self._handle_notification(
                method,
                frame.get("params") if isinstance(frame.get("params"), dict) else {},
            )

    def _handle_server_request(
        self,
        rpc_id: str | int,
        method: str,
        params: dict[str, Any],
    ) -> None:
        self.last_event_at = time.monotonic()
        if method == "approval/request":
            call_id = params.get("callId") if isinstance(params.get("callId"), str) else None
            tool_input = self.tool_call_inputs.get(call_id) if call_id else None
            req = PendingInterrupt(
                kind="approval",
                request_id=f"apr-{uuid.uuid4().hex[:8]}",
                rpc_id=rpc_id,
                session_id=str(params.get("sessionId") or self.session_id),
                tool_name=str(params.get("toolName") or "unknown"),
                call_id=call_id,
                tool_input=tool_input,
                reason=params.get("reason") if isinstance(params.get("reason"), str) else None,
            )
            with self.cond:
                self.pending_request = req
                self.status = "needs_approval"
                self.phase = "needs_approval"
                self.state_seq += 1
                self.cond.notify_all()
            self._flush_log()
            self._emit_state_change()
            return

        if method == "user-question/ask":
            req_id = str(params.get("requestId") or f"qst-{uuid.uuid4().hex[:8]}")
            questions = params.get("questions") if isinstance(params.get("questions"), list) else []
            req = PendingInterrupt(
                kind="question",
                request_id=req_id,
                rpc_id=rpc_id,
                session_id=str(params.get("sessionId") or self.session_id),
                questions=questions,
            )
            with self.cond:
                self.pending_request = req
                self.status = "needs_input"
                self.phase = "needs_input"
                self.state_seq += 1
                self.cond.notify_all()
            self._flush_log()
            self._emit_state_change()
            return

        try:
            self._send_frame({
                "jsonrpc": "2.0",
                "id": rpc_id,
                "error": {"code": -32601, "message": f"method not found: {method}"},
            })
        except OSError:
            pass

    def _handle_notification(self, method: str, params: dict[str, Any]) -> None:
        self.last_event_at = time.monotonic()
        if method == "user-question.cancelled":
            req_id = params.get("requestId")
            with self.cond:
                if (
                    self.pending_request is not None
                    and self.pending_request.kind == "question"
                    and self.pending_request.request_id == req_id
                ):
                    self.pending_request = None
                    if self.status == "needs_input":
                        self.status = "running"
                    self.state_seq += 1
                    self.cond.notify_all()
            return

        if method != "session.event":
            return
        if params.get("sessionId") != self.session_id:
            return
        ev = params.get("event")
        if not isinstance(ev, dict):
            return

        ev_type = ev.get("type")
        data = ev.get("data") if isinstance(ev.get("data"), dict) else {}

        with self.cond:
            if ev_type == "step/start":
                self.steps += 1
                self.phase = "thinking"
            elif ev_type == "tool/call":
                self.tool_calls += 1
                tool_name = str(data.get("name") or "")
                call_id = data.get("callId")
                raw_args = data.get("arguments")
                if isinstance(call_id, str) and call_id:
                    if len(self.tool_call_inputs) >= MAX_TOOL_INPUT_CACHE:
                        oldest_key = next(iter(self.tool_call_inputs))
                        self.tool_call_inputs.pop(oldest_key, None)
                    self.tool_call_inputs[call_id] = {
                        "tool": tool_name,
                        "arguments": raw_args,
                    }
                    self.inflight_tools[call_id] = tool_name
                self.current_tool = tool_name or self.current_tool
                if tool_name in READ_TOOL_NAMES:
                    self.read_calls += 1
                    self.phase = "reading"
                    parsed_args = _parse_tool_args(raw_args)
                    raw_path = (
                        parsed_args.get("file_path")
                        or parsed_args.get("path")
                        or parsed_args.get("Path")
                    )
                    if isinstance(raw_path, str) and raw_path.strip():
                        rel_p = _normalize_repo_path(raw_path, self.repo_root, self.cwd)
                        self.read_file_counts[rel_p] = self.read_file_counts.get(rel_p, 0) + 1
                elif tool_name in WRITE_TOOL_NAMES:
                    self.write_calls += 1
                    self.phase = "writing"
                    records = _parse_write_tool_call(tool_name, raw_args, self.repo_root, self.cwd)
                    if records:
                        if isinstance(call_id, str) and call_id:
                            self._pending_writes[call_id] = records
                        else:
                            self._commit_write_records_locked(records)
                else:
                    self.phase = "running_tool"
            elif ev_type == "tool/result":
                msg = data.get("message") if isinstance(data.get("message"), dict) else {}
                call_id = data.get("callId") or msg.get("toolCallId")
                is_err = bool(data.get("isError") or msg.get("isError"))
                if isinstance(call_id, str) and call_id:
                    self.inflight_tools.pop(call_id, None)
                    pending = self._pending_writes.pop(call_id, None)
                    if pending and not is_err:
                        self._commit_write_records_locked(pending)
                if self.inflight_tools:
                    self.current_tool = next(reversed(self.inflight_tools.values()))
                else:
                    self.current_tool = None
                    if self.status == "running":
                        self.phase = "thinking"
            elif ev_type == "compaction/start":
                self.compactions += 1
            elif ev_type == "compaction/prune":
                self.prunes += 1
            elif ev_type == "assistant/message":
                details = _extract_usage_details(data.get("usage"), data.get("stream"))
                if details is not None:
                    if "total" in details:
                        self.total_tokens += details["total"]
                        self.has_tokens = True
                    if "input" in details:
                        self.uncached_input_tokens += details["input"]
                        self.has_uncached_input = True
                    if "cache_read" in details:
                        self.cache_read_tokens += details["cache_read"]
                        self.has_cache_read = True
                    if "output" in details:
                        self.output_tokens += details["output"]
                        self.has_output = True
                    if "reasoning" in details:
                        self.reasoning_tokens += details["reasoning"]
                        self.has_reasoning = True
                    if "context" in details:
                        self.peak_context_tokens = max(self.peak_context_tokens, details["context"])
                message = data.get("message") if isinstance(data.get("message"), dict) else {}
                content = message.get("content") if isinstance(message.get("content"), list) else []
                parts = [
                    block.get("text", "")
                    for block in content
                    if isinstance(block, dict)
                    and block.get("type") == "text"
                    and isinstance(block.get("text"), str)
                ]
                joined = "".join(parts)
                if joined.strip():
                    self.last_assistant_text = joined
            elif ev_type == "turn/end":
                self._flush_pending_writes_locked()
                self.turn_reason = data.get("reason")
        if ev_type == "turn/end":
            self._flush_log()

    def format_report(self, max_final_chars: int = 0) -> str:
        return self.snapshot().format_report(max_final_chars)

    def timing(self) -> dict[str, int]:
        end = self.finished_at or time.monotonic()
        return {
            "elapsed_sec": max(0, int(end - self.started_at)),
            "last_event_age_sec": max(0, int(end - self.last_event_at)),
        }

    def _changes_view_locked(self) -> LazyTaskChanges:
        if self._changes_cache is not None:
            return self._changes_cache
        records = tuple(
            FileChangeSnapshot(
                path=r.path,
                action=r.action,
                added=r.added,
                removed=r.removed,
                diffs=tuple(r.diffs),
                from_workspace=r.path in self._workspace_paths,
                old_lines=r.old_lines,
            )
            for r in self._file_changes.values()
        )
        snapshot = ChangesSnapshot(
            task_id=self.task_id,
            records=records,
            truncated_diff=self._diff_truncated,
        )
        self._changes_cache = LazyTaskChanges(snapshot)
        return self._changes_cache

    def changes_snapshot(self) -> TaskChanges:
        with self.cond:
            view = self._changes_view_locked()
        return view.materialize()

    def progress_brief(self) -> tuple[int, str]:
        with self.cond:
            t = self.timing()
            tool_part = f" tool={self.current_tool}" if self.current_tool else ""
            msg = (
                f"{self.task_id} phase={self.phase}{tool_part} "
                f"steps={self.steps} tools={self.tool_calls} "
                f"files_modified={len(self._file_changes)} elapsed={t['elapsed_sec']}s"
            )
            return self.steps, msg

    def telemetry_dict(self) -> dict[str, Any]:
        with self.cond:
            t = self.timing()
            end = self.finished_at or time.monotonic()
            total_reads = sum(self.read_file_counts.values())
            unique_reads = len(self.read_file_counts)
            return {
                "task_id": self.task_id,
                "session_id": self.session_id,
                "status": self.status,
                "phase": self.phase,
                "mode": self.mode,
                "agent_mode": self.agent_mode,
                "provider": self.provider,
                "model": self.model,
                "reasoning_effort": self.reasoning_effort,
                "label": self.label,
                **t,
                "steps": self.steps,
                "tool_calls": self.tool_calls,
                "read_calls": self.read_calls,
                "write_calls": self.write_calls,
                "unique_files_read": unique_reads,
                "duplicate_reads": max(0, total_reads - unique_reads),
                "files_modified": len(self._file_changes),
                "last_write_age_sec": (
                    max(0, int(end - self.last_write_at)) if self.last_write_at is not None else None
                ),
                "current_tool": self.current_tool,
                "usage": {
                    "total_tokens": self.total_tokens if self.has_tokens else None,
                    "uncached_input_tokens": (
                        self.uncached_input_tokens if self.has_uncached_input else None
                    ),
                    "cache_read_tokens": (
                        self.cache_read_tokens if self.has_cache_read else None
                    ),
                    "output_tokens": self.output_tokens if self.has_output else None,
                    "reasoning_tokens": (
                        self.reasoning_tokens if self.has_reasoning else None
                    ),
                    "peak_context_tokens": self.peak_context_tokens or None,
                    "compactions": self.compactions,
                    "prunes": self.prunes,
                },
                "pending_request": (
                    {
                        "kind": self.pending_request.kind,
                        "request_id": self.pending_request.request_id,
                        "tool_name": self.pending_request.tool_name,
                    }
                    if self.pending_request
                    else None
                ),
            }

    def snapshot(self, *, include_changes: bool = False) -> TaskReport:
        with self.cond:
            timing = self.timing()
            task_id = self.task_id
            status = self.status
            phase = self.phase
            steps = self.steps
            tool_calls = self.tool_calls
            read_calls = self.read_calls
            write_calls = self.write_calls
            files_modified = len(self._file_changes)
            has_tokens = self.has_tokens
            total_tokens = self.total_tokens
            has_uncached = self.has_uncached_input
            uncached_in = self.uncached_input_tokens
            has_cache = self.has_cache_read
            cache_read = self.cache_read_tokens
            has_out = self.has_output
            out_tokens = self.output_tokens
            peak_ctx = self.peak_context_tokens
            compactions = self.compactions
            final_text = self.last_assistant_text.strip()
            req = self.pending_request
            error = self.error
            stderr_tail = list(self.stderr_lines[-15:])
            rel_log = _format_path_for_repo(self.log_path, self.repo_root)
            rel_report = (
                _format_path_for_repo(self.report_path, self.repo_root)
                if self._report_written
                else ""
            )
            rel_stderr = _format_path_for_repo(self.stderr_log_path, self.repo_root)
            changes = self._changes_view_locked() if include_changes else None

        token_parts: list[str] = []
        if has_tokens:
            token_parts.append(f"tokens={total_tokens}")
        if has_uncached:
            token_parts.append(f"uncached_in={uncached_in}")
        if has_cache:
            token_parts.append(f"cache_read={cache_read}")
        if has_out:
            token_parts.append(f"out={out_tokens}")
        if peak_ctx > 0:
            token_parts.append(f"peak_ctx={peak_ctx}")
        if compactions > 0:
            token_parts.append(f"compactions={compactions}")
        token_str = (" " + " ".join(token_parts)) if token_parts else ""

        rw_parts: list[str] = []
        if read_calls or write_calls or files_modified:
            rw_parts.append(f"read={read_calls}")
            rw_parts.append(f"write={write_calls}")
            rw_parts.append(f"files_modified={files_modified}")
        rw_str = (" " + " ".join(rw_parts)) if rw_parts else ""

        report_part = f" report={rel_report}" if rel_report else ""
        header = (
            f"[dsh] task_id={task_id} status={status} phase={phase} session_id={self.session_id} "
            f"elapsed_sec={timing['elapsed_sec']} last_event_age_sec={timing['last_event_age_sec']} "
            f"mode={self.mode} agent_mode={self.agent_mode} provider={self.provider} model={self.model} effort={self.reasoning_effort} steps={steps} tool_calls={tool_calls}{rw_str}{token_str} "
            f"log={rel_log}{report_part}"
        )
        lines: list[str] = []

        if status == "completed":
            lines.append(final_text or "(empty output)")
        elif status == "needs_approval" and req is not None:
            payload: dict[str, Any] = {
                "request_id": req.request_id,
                "tool_name": req.tool_name,
            }
            if req.call_id:
                payload["call_id"] = req.call_id
            if req.tool_input is not None:
                payload["tool_input"] = req.tool_input
            if req.reason:
                payload["reason"] = req.reason
            lines.append("dsh 子代理请求权限审批，已暂停等待决策：")
            lines.append(json.dumps(payload, ensure_ascii=False, indent=2))
            lines.append("请先向用户确认是否放行；确认后调用 dsh_approve(task_id, request_id, decision='allow'|'reject'|'cancel')。")
        elif status == "needs_input" and req is not None:
            payload = {
                "request_id": req.request_id,
                "questions": req.questions or [],
            }
            lines.append("dsh 子代理向主代理/用户提问，已暂停等待回答：")
            lines.append(json.dumps(payload, ensure_ascii=False, indent=2))
            lines.append("请收集答案后调用 dsh_answer(task_id, request_id, answers=[...])。")
        elif status == "running":
            lines.append("任务仍在后台执行中；请使用阻塞式 dsh_wait 等待完成或中断，无需高频轮询。")
        else:
            lines.append(f"错误: {error or '未知失败'}")
            non_empty = [l for l in stderr_tail if l.strip()]
            if non_empty:
                lines.append(f"stderr 尾部摘要（若已落盘见 {rel_stderr}）：")
                for item in non_empty:
                    lines.append(f"  {item}")

        return TaskReport(
            self.session_id,
            self.mode,
            self.agent_mode,
            self.reasoning_effort,
            self.provider,
            self.model,
            self.cwd,
            tuple(self.add_dirs),
            status,
            header,
            "\n".join(lines),
            rel_log,
            report_path=rel_report,
            changes=changes,
            log_path=str(self.log_path),
        )


@dataclass
class _Cancellation:
    worker: DshSdkWorker
    report: TaskReport
    retryable: bool = False


class DshSubagentManager:
    """管理所有活跃与可复用的 DshSdkWorker（默认优先复用单个常驻 DshCompanionHost）。"""

    def __init__(
        self,
        *,
        repo_root: Path,
        log_dir: Path,
        dsh_bin: str | None = None,
        idle_ttl: float = 600.0,
        use_companion: bool = True,
        log_max_age_days: float = DEFAULT_LOG_MAX_AGE_DAYS,
        log_max_mb: float = DEFAULT_LOG_MAX_MB,
        log_max_files: int = DEFAULT_LOG_MAX_FILES,
        cleanup_orphans: bool = True,
        runtime_temp: _RuntimeTempRoot | None = None,
    ) -> None:
        self.repo_root = repo_root.resolve()
        self.log_dir = log_dir
        self.dsh_bin = dsh_bin
        self.idle_ttl = idle_ttl
        self.use_companion = bool(use_companion)
        self.log_max_age_days = max(0.0, float(log_max_age_days))
        self.log_max_mb = max(0.0, float(log_max_mb))
        self.log_max_files = max(0, int(log_max_files))
        self._runtime_temp = runtime_temp if runtime_temp is not None else _RUNTIME_TEMP

        self._lock = threading.Lock()
        self._state_cond = threading.Condition(self._lock)
        self._workers: dict[str, DshSdkWorker] = {}
        self._session_index: dict[str, str] = {}
        self._starting: set[str] = set()
        self._starting_write_sid: str | None = None
        self._cancelling: dict[str, _Cancellation] = {}
        self._results: dict[str, tuple[float, TaskReport]] = {}
        self._companion_lock = threading.Lock()
        self._companion: DshCompanionHost | None = None
        self._companion_failed_reason: str | None = None
        self._last_gc_at = time.monotonic()
        self._stop = threading.Event()
        if cleanup_orphans:
            _cleanup_orphan_temp_dirs(self._runtime_temp._base_dir)
        if self.log_dir.is_dir():
            self._gc_log_dir()
        self._cleaner = threading.Thread(target=self._cleanup_loop, daemon=True)
        self._cleaner.start()

    def companion_status(self) -> dict[str, Any]:
        with self._companion_lock:
            host = self._companion
            reason = self._companion_failed_reason
        alive = host is not None and host.is_alive()
        return {
            "enabled": self.use_companion,
            "active": alive,
            "pid": host.pid if alive and host is not None else None,
            "active_sessions": host.active_session_count() if alive and host is not None else 0,
            "fallback_reason": reason,
        }

    def _should_use_companion(self, mode: str, extra_dirs: list[str]) -> bool:
        if not self.use_companion:
            return False
        if not COMPANION_PLUGIN.is_file() or not PATCH_ALL_PRESETS.is_file():
            return False
        if mode == "workspace-write" and extra_dirs:
            return False
        with self._companion_lock:
            if self._companion_failed_reason is not None:
                return False
        return True

    def _ensure_companion(self) -> DshCompanionHost | None:
        with self._companion_lock:
            if self._companion is not None and self._companion.is_alive():
                return self._companion
            if self._companion_failed_reason is not None:
                return None
            if self._companion is not None:
                dead = self._companion
                self._companion = None
                threading.Thread(target=dead.close, kwargs={"graceful": False}, daemon=True).start()
            try:
                dsh_argv, dsh_extra_env = _prepare_dsh_command(self.dsh_bin)
                host = DshCompanionHost(
                    cwd=self.repo_root,
                    dsh_argv=dsh_argv,
                    dsh_extra_env=dsh_extra_env,
                    runtime_temp=self._runtime_temp,
                )
                host.start()
                self._companion = host
                return host
            except Exception as exc:
                self._companion = None
                self._companion_failed_reason = str(exc)
                _log_diag(f"companion 模式不可用，自动回退到标准 sdk-preset 进程模式: {exc}")
                return None

    def notify_waiters(self) -> None:
        with self._lock:
            self._state_cond.notify_all()

    def _find_active_write_holder_locked(self) -> str | None:
        if self._starting_write_sid is not None:
            return f"session={self._starting_write_sid}(starting)"
        for tid, pending in self._cancelling.items():
            if pending.worker.is_write_task:
                return f"{tid}(cancelling)"
        for worker in self._workers.values():
            if worker.is_write_task and worker.status not in TERMINAL_STATUSES:
                return f"{worker.task_id}(status={worker.status}, mode={worker.mode})"
        return None

    def write_lock_status(self) -> dict[str, Any]:
        with self._lock:
            holder = self._find_active_write_holder_locked()
        return {"locked": holder is not None, "holder": holder}

    def _gc_log_dir(
        self,
        *,
        now: float | None = None,
        cross_proc_guard_sec: float | None = None,
    ) -> dict[str, int]:
        """按保留策略（最大天数/总 MB/文件数）安全清理已完结日志与孤立 session 文件，跳过活跃 worker。"""
        stats = {"removed_logs": 0, "removed_sessions": 0, "removed_tmp": 0, "freed_bytes": 0}
        if not self.log_dir.is_dir():
            return stats
        cur_now = time.time() if now is None else now
        max_age_sec = self.log_max_age_days * 86400.0 if self.log_max_age_days > 0 else 0.0
        max_bytes = int(self.log_max_mb * 1024 * 1024) if self.log_max_mb > 0 else 0
        max_files = self.log_max_files if self.log_max_files > 0 else 0
        # why: 多实例共享默认 logs/ 时无法互相感知内存态；跳过近期修改的文件/绑定避免误删另一存活进程的活跃日志。
        guard_sec = (
            min(max(self.idle_ttl * 2.0, 120.0), 1800.0)
            if cross_proc_guard_sec is None
            else max(0.0, float(cross_proc_guard_sec))
        )

        with self._lock:
            protected_files: set[Path] = set()
            protected_sessions: set[str] = set(self._starting)
            for w in self._workers.values():
                protected_sessions.add(w.session_id)
                for p in (w.log_path, w.report_path, w.stderr_log_path):
                    protected_files.add(p.resolve())
            for pending in self._cancelling.values():
                w = pending.worker
                protected_sessions.add(w.session_id)
                for p in (w.log_path, w.report_path, w.stderr_log_path):
                    protected_files.add(p.resolve())
            for _, report in self._results.values():
                protected_sessions.add(report.session_id)
                # why: 保留仍在 _results 缓存期内的已完成任务日志，避免单实例下 trace 报 FileNotFoundError。
                raw_log_path = getattr(report, "log_path", "")
                if raw_log_path:
                    log_p = Path(raw_log_path)
                    protected_files.add(log_p.resolve())
                    if log_p.name.endswith(".jsonl"):
                        stem = log_p.name[: -len(".jsonl")]
                        protected_files.add((log_p.parent / f"{stem}.report.md").resolve())
                        protected_files.add((log_p.parent / f"{stem}.stderr.log").resolve())

        # 1) 清理 log_dir 下的 .jsonl / .report.md / .stderr.log
        if max_age_sec > 0 or max_bytes > 0 or max_files > 0:
            entries: list[tuple[float, int, Path, bool]] = []
            try:
                for entry in self.log_dir.iterdir():
                    if not entry.is_file():
                        continue
                    name = entry.name
                    if not name.endswith((".jsonl", ".report.md", ".stderr.log")):
                        continue
                    try:
                        st = entry.stat()
                    except OSError:
                        continue
                    is_recent = guard_sec > 0 and (cur_now - st.st_mtime) < guard_sec
                    is_protected = (entry.resolve() in protected_files) or is_recent
                    entries.append((st.st_mtime, st.st_size, entry, is_protected))
            except OSError:
                entries = []

            entries.sort(key=lambda item: (item[0], item[2].name))
            total_count = len(entries)
            total_bytes = sum(item[1] for item in entries)
            survivors: list[tuple[float, int, Path, bool]] = []
            for mtime, size, entry, is_protected in entries:
                if not is_protected and max_age_sec > 0 and (cur_now - mtime) > max_age_sec:
                    try:
                        entry.unlink(missing_ok=True)
                        stats["removed_logs"] += 1
                        stats["freed_bytes"] += size
                        total_count -= 1
                        total_bytes -= size
                        continue
                    except OSError:
                        pass
                survivors.append((mtime, size, entry, is_protected))

            for _, size, entry, is_protected in survivors:
                over_files = max_files > 0 and total_count > max_files
                over_bytes = max_bytes > 0 and total_bytes > max_bytes
                if not over_files and not over_bytes:
                    break
                if is_protected:
                    continue
                try:
                    entry.unlink(missing_ok=True)
                    stats["removed_logs"] += 1
                    stats["freed_bytes"] += size
                    total_count -= 1
                    total_bytes -= size
                except OSError:
                    pass

        # 2) 清理 sessions/ 下的超期孤立绑定与残留 .tmp
        sessions_dir = self.log_dir / "sessions"
        if sessions_dir.is_dir():
            bindings: list[tuple[float, int, Path, bool]] = []
            try:
                for entry in sessions_dir.iterdir():
                    if not entry.is_file():
                        continue
                    try:
                        st = entry.stat()
                    except OSError:
                        continue
                    if entry.name.endswith(".tmp"):
                        if (cur_now - st.st_mtime) > 60.0:
                            try:
                                entry.unlink(missing_ok=True)
                                stats["removed_tmp"] += 1
                                stats["freed_bytes"] += st.st_size
                            except OSError:
                                pass
                        continue
                    if entry.name.endswith(".json"):
                        sid = entry.stem
                        is_recent = guard_sec > 0 and (cur_now - st.st_mtime) < guard_sec
                        bindings.append((st.st_mtime, st.st_size, entry, (sid in protected_sessions) or is_recent))
            except OSError:
                bindings = []

            bindings.sort(key=lambda item: (item[0], item[2].name))
            total_bindings = len(bindings)
            binding_survivors: list[tuple[float, int, Path, bool]] = []
            for mtime, size, entry, is_protected in bindings:
                if not is_protected and max_age_sec > 0 and (cur_now - mtime) > max_age_sec:
                    try:
                        entry.unlink(missing_ok=True)
                        stats["removed_sessions"] += 1
                        stats["freed_bytes"] += size
                        total_bindings -= 1
                        continue
                    except OSError:
                        pass
                binding_survivors.append((mtime, size, entry, is_protected))

            if max_files > 0 and total_bindings > max_files:
                for _, size, entry, is_protected in binding_survivors:
                    if total_bindings <= max_files:
                        break
                    if is_protected:
                        continue
                    try:
                        entry.unlink(missing_ok=True)
                        stats["removed_sessions"] += 1
                        stats["freed_bytes"] += size
                        total_bindings -= 1
                    except OSError:
                        pass
        return stats

    def _cleanup_loop(self) -> None:
        while not self._stop.wait(CLEANUP_INTERVAL_SEC):
            with self._lock:
                self._prune_idle_locked()
                self._prune_results_locked()
            now_mono = time.monotonic()
            if (now_mono - self._last_gc_at) >= LOG_GC_INTERVAL_SEC:
                self._last_gc_at = now_mono
                self._gc_log_dir()

    def _resolve_cwd(self, cwd_arg: str | None) -> Path:
        if not cwd_arg:
            return self.repo_root
        candidate = Path(cwd_arg)
        if not candidate.is_absolute():
            candidate = self.repo_root / candidate
        resolved = candidate.resolve()
        if not resolved.is_dir():
            raise ValueError(f"指定的 cwd 不存在或不是目录: {resolved}")
        return resolved

    def _prune_results_locked(self) -> None:
        # 按回收顺序插入。读取也检查有效期，避免长期空闲后返回过期结果。
        now = time.monotonic()
        while self._results:
            tid = next(iter(self._results))
            expires, report = self._results[tid]
            if expires > now and len(self._results) <= MAX_CACHED_RESULTS:
                break
            del self._results[tid]
            if self._session_index.get(report.session_id) == tid:
                del self._session_index[report.session_id]

    def _archive_locked(self, worker: DshSdkWorker) -> None:
        self._results[worker.task_id] = (
            time.monotonic() + RESULT_TTL,
            worker.snapshot(include_changes=True),
        )
        del self._workers[worker.task_id]
        self._prune_results_locked()

    def _prune_idle_locked(self) -> None:
        now = time.monotonic()
        idle_workers: list[DshSdkWorker] = []
        for worker in list(self._workers.values()):
            if worker.status in TERMINAL_STATUSES and worker.session_id not in self._starting:
                idle_workers.append(worker)
        to_close: list[DshSdkWorker] = []
        for worker in idle_workers:
            if worker.finished_at is not None and (now - worker.finished_at) > self.idle_ttl:
                to_close.append(worker)
        remaining = [w for w in idle_workers if w not in to_close]
        if len(remaining) > MAX_WARM_WORKERS:
            remaining.sort(key=lambda w: w.finished_at or 0.0)
            to_close.extend(remaining[:-MAX_WARM_WORKERS])
        for worker in to_close:
            self._archive_locked(worker)
            threading.Thread(target=worker.close, kwargs={"graceful": True}, daemon=True).start()

    def start_task(
        self,
        *,
        task: str,
        mode: str | None = None,
        agent_mode: str | None = None,
        provider: str | None = None,
        model: str | None = None,
        reasoning_effort: str | None = None,
        role: str | None = None,
        cwd: str | None = None,
        add_dirs: list[str] | None = None,
        session_id: str | None = None,
        label: str | None = None,
        cancelled: threading.Event | None = None,
    ) -> str:
        if os.environ.get(ANTI_RECURSION_ENV) == "1":
            raise RuntimeError("禁止在 dsh 子代理内部递归调用 dsh-subagent 工具。")
        if not task or not task.strip():
            raise ValueError("task 不能为空。")
        if mode is not None and mode not in VALID_MODES:
            raise ValueError(f"非法 mode={mode!r}，必须为 {VALID_MODES} 之一。")
        if role is not None and role not in VALID_ROLES:
            raise ValueError(f"非法 role={role!r}，必须为 {VALID_ROLES} 之一。")

        effective_task = f"{task}{ROLE_REPORT_SUFFIX[role]}" if role else task
        if agent_mode is not None and agent_mode not in AGENT_MODES:
            raise ValueError(f"agent_mode 仅支持 {AGENT_MODES} 之一。")
        if session_id:
            # 模式写入新会话标识，跨进程恢复时无需依赖可过期的任务缓存。
            match = re.fullmatch(r"session-(minimal|standard|ptc)-[0-9a-f-]{36}", session_id)
            if not match:
                raise ValueError(
                    "无法确定旧会话的 agent_mode，请省略 session_id 以新建会话。"
                )
            if agent_mode is not None and agent_mode != match[1]:
                raise ValueError(
                    f"续跑不能切换 agent_mode（原={match[1]!r}，请求={agent_mode!r}）；"
                    "请保持原 agent_mode，或省略 session_id 新建会话。"
                )
            agent_mode = match[1]
        elif agent_mode is None:
            agent_mode = "minimal"
        sid = session_id or f"session-{agent_mode}-{uuid.uuid4()}"
        acquired_write_slot = False
        # 原子检查会话启动权与全局单写互斥锁，避免并发修改交叉污染工作区。
        with self._lock:
            if any(c.worker.session_id == sid for c in self._cancelling.values()):
                raise RuntimeError(f"会话 {sid} 正在取消，后端关闭前无法续跑。")
            if sid in self._starting:
                raise RuntimeError(f"会话 {sid} 正在启动或执行维护命令，请稍后重试或省略 session_id 新建会话。")
            self._prune_results_locked()
            tid = self._session_index.get(sid)
            worker = self._workers.get(tid) if tid else None
            if worker and worker.status not in {"idle", "completed", "failed"}:
                raise RuntimeError(
                    f"会话 {sid} 当前状态为 {worker.status}，无法开启新回合；"
                    "请先通过 dsh_wait/dsh_approve/dsh_answer 结束当前回合，或省略 session_id 新建会话。"
                )
            previous: DshSdkWorker | TaskReport | None = worker
            if previous is None and tid is not None:
                previous = self._results[tid][1]

            resolved_mode = mode
            if resolved_mode is None:
                if role is not None:
                    resolved_mode = ROLE_DEFAULT_MODE[role]
                else:
                    resolved_mode = previous.mode if previous else "danger-full-access"
            if session_id and agent_mode == "ptc" and previous is not None and resolved_mode != previous.mode:
                raise ValueError(
                    f"PTC 会话中途禁止切换权限 mode（原={previous.mode!r}，请求={resolved_mode!r}）；"
                    f"请保持 mode={previous.mode!r}，或省略 session_id 新建会话。"
                )
            binding = previous
            binding_path = self.log_dir / "sessions" / f"{sid}.json"
            if session_id and binding is None:
                if not binding_path.is_file():
                    raise ValueError("无法确定旧会话的 provider/model，请省略 session_id 新建会话。")
                binding = SessionModel(**json.loads(binding_path.read_text(encoding="utf-8")))
            provider, model, resolved_effort = CATALOG.resolve(provider, model, reasoning_effort, binding)
            is_write_task = _needs_write_lock(resolved_mode, role)

            if is_write_task:
                holder = self._find_active_write_holder_locked()
                if holder is not None:
                    raise RuntimeError(
                        f"工作区写锁正被 {holder} 占用；在修改任务完成前仅允许并发派发 "
                        "mode='read-only' 或 role='recon'/'verify' 的只读任务，或先调用 dsh_wait 等待当前写任务结束。"
                    )
                self._starting_write_sid = sid
                acquired_write_slot = True

            self._starting.add(sid)
        try:
            mode = resolved_mode
            selection = SessionModel(provider, model, resolved_effort)
            if cwd is None and previous:
                cwd = str(previous.cwd)
            resolved_cwd = self._resolve_cwd(cwd)
            # 显式 [] 撤销额外目录。切换模式或工作区时也不继承旧的写入范围。
            extra_dirs: list[str] = []
            if mode == "workspace-write":
                if add_dirs is None and previous and previous.cwd == resolved_cwd:
                    extra_dirs = list(previous.add_dirs)
                else:
                    extra_dirs = sorted({str((resolved_cwd / d).resolve()) for d in add_dirs or []})

            if worker is not None:
                if (
                    worker.is_alive()
                    and worker.mode == mode
                    and (worker.provider, worker.model, worker.reasoning_effort) == selection
                    and worker.cwd == resolved_cwd
                    and worker.add_dirs == extra_dirs
                ):
                    with self._lock:
                        if self._workers.get(worker.task_id) is not worker or self._stop.is_set():
                            raise RuntimeError("会话已关闭")
                        if cancelled and cancelled.is_set():
                            raise RuntimeError("请求已取消")
                        tid = f"tsk-{uuid.uuid4().hex[:8]}"
                        self._archive_locked(worker)
                    # 在锁外轮转新回合 .jsonl，再以同一时间戳设置 report_path/stderr_log_path，避免孤立 .report.md。
                    stamp = worker._rotate_log_file(tid)
                    abort = False
                    with self._lock:
                        abort = self._stop.is_set() or bool(cancelled and cancelled.is_set())
                        if not abort:
                            worker.is_write_task = is_write_task
                            worker.prepare_turn(tid, stamp=stamp)
                            worker.label = label
                            self._workers[tid] = worker
                            self._session_index[sid] = tid
                            self._state_cond.notify_all()
                    if abort:
                        worker.close()
                        raise RuntimeError("请求已取消")
                    worker.start_turn(effective_task)
                    return tid
                with self._lock:
                    if self._workers.get(worker.task_id) is not worker:
                        raise RuntimeError(f"会话 {sid} 已取消，无法继续。")
                    self._archive_locked(worker)
                worker.close(graceful=True)

            # 尝试从同配置空闲进程借用池中复用现有标准 dsh 进程，避免冷启动
            borrowed: DshSdkWorker | None = None
            with self._lock:
                candidates = [
                    w
                    for w in self._workers.values()
                    if w.status in {"idle", "completed", "failed"}
                    and not w.is_companion
                    and w.session_id not in self._starting
                    and w.is_alive()
                    and w.sessions_served < MAX_SESSIONS_PER_WORKER
                    and w.agent_mode == agent_mode
                    and w.mode == mode
                    and (w.provider, w.model, w.reasoning_effort) == selection
                    and w.cwd == resolved_cwd
                    and w.add_dirs == extra_dirs
                ]
                if candidates:
                    candidates.sort(key=lambda w: w.finished_at or 0.0, reverse=True)
                    borrowed = candidates[0]
                    self._archive_locked(borrowed)

            if borrowed is not None:
                tid = f"tsk-{uuid.uuid4().hex[:8]}"
                try:
                    borrowed.rebind_session(
                        task_id=tid,
                        session_id=sid,
                        resumed_from_disk=session_id is not None,
                        is_write_task=is_write_task,
                        label=label,
                    )
                    with self._lock:
                        abort = self._stop.is_set() or (cancelled and cancelled.is_set())
                        if not abort:
                            self._workers[tid] = borrowed
                            self._session_index[sid] = tid
                            self._state_cond.notify_all()
                    if abort:
                        borrowed.close()
                        raise RuntimeError("请求已取消")
                    borrowed.start_turn(effective_task)
                    return tid
                except Exception:
                    borrowed.close(graceful=False)
                    if cancelled and cancelled.is_set():
                        raise

            return self._launch(
                sid,
                session_id is not None,
                effective_task,
                mode,
                is_write_task,
                agent_mode,
                selection,
                resolved_cwd,
                extra_dirs,
                label,
                cancelled,
            )
        finally:
            with self._lock:
                self._starting.discard(sid)
                if acquired_write_slot and self._starting_write_sid == sid:
                    self._starting_write_sid = None
                self._state_cond.notify_all()

    def _launch(
        self, sid: str, resumed: bool, task: str, mode: str, is_write_task: bool,
        agent_mode: str, selection: SessionModel, resolved_cwd: Path,
        extra_dirs: list[str], label: str | None,
        cancelled: threading.Event | None,
    ) -> str:
        host: DshCompanionHost | None = None
        if self._should_use_companion(mode, extra_dirs):
            host = self._ensure_companion()
        dsh_argv, dsh_extra_env = _prepare_dsh_command(self.dsh_bin)
        task_id = f"tsk-{uuid.uuid4().hex[:8]}"
        with self._lock:
            self._prune_idle_locked()

        worker = DshSdkWorker(
            task_id=task_id,
            session_id=sid,
            resumed_from_disk=resumed,
            agent_mode=agent_mode,
            provider=selection.provider,
            model=selection.model,
            reasoning_effort=selection.reasoning_effort,
            mode=mode,
            is_write_task=is_write_task,
            cwd=resolved_cwd,
            add_dirs=extra_dirs,
            label=label,
            repo_root=self.repo_root,
            log_dir=self.log_dir,
            dsh_argv=dsh_argv,
            dsh_extra_env=dsh_extra_env,
            on_state_change=self.notify_waiters,
            host=host,
            runtime_temp=self._runtime_temp,
        )
        worker.start()

        with self._lock:
            abort = self._stop.is_set() or (cancelled and cancelled.is_set())
            if not abort:
                worker.prepare_turn(task_id)
                self._workers[task_id] = worker
                self._session_index[sid] = task_id
                self._state_cond.notify_all()
        if abort:
            worker.close()
            raise RuntimeError("请求已取消")

        worker.start_turn(task)
        return task_id

    def _missing_task_error(self, task_id: str) -> KeyError:
        return KeyError(
            f"未找到 task_id={task_id}。请先调用 dsh_manage(action='list') 查看当前任务"
            f"（已归档结果最多保留 {MAX_CACHED_RESULTS} 条 / 1 小时）。"
        )

    def get_worker(self, task_id: str) -> DshSdkWorker:
        with self._lock:
            worker = self._workers.get(task_id)
        if worker is None:
            raise self._missing_task_error(task_id)
        return worker

    def get_task(self, task_id: str) -> TaskReport:
        with self._lock:
            self._prune_results_locked()
            if task_id in self._results:
                return self._results[task_id][1]
            if task_id in self._workers:
                return self._workers[task_id].snapshot()
        raise self._missing_task_error(task_id)

    def get_trace(
        self,
        task_id: str,
        *,
        trace_mode: str = "tail",
        limit: int = DEFAULT_TRACE_LIMIT,
        max_chars: int = DEFAULT_TRACE_MAX_CHARS,
    ) -> str:
        worker: DshSdkWorker | None = None
        report: TaskReport | None = None
        with self._lock:
            self._prune_results_locked()
            if task_id in self._workers:
                worker = self._workers[task_id]
            elif task_id in self._results:
                report = self._results[task_id][1]
            else:
                raise self._missing_task_error(task_id)

        if worker is not None:
            worker._flush_log()
            log_path = worker.log_path
        else:
            assert report is not None
            if report.log_path:
                log_path = Path(report.log_path)
            else:
                candidate = Path(report.log)
                log_path = candidate if candidate.is_absolute() else (self.repo_root / candidate)

        if not log_path.is_file():
            raise FileNotFoundError(
                f"任务 {task_id} 的日志文件不存在或已被清理: {log_path}。"
                "请确认该任务是否仍在保留期内（dsh_manage(action='list')）。"
            )
        payload = _read_task_trace(
            task_id,
            log_path,
            mode=trace_mode,
            limit=limit,
            max_chars=max_chars,
        )
        return json.dumps(payload, ensure_ascii=False, indent=2)

    def compact_task(self, task_id: str, *, timeout: float = 60.0) -> dict[str, Any]:
        with self._lock:
            self._prune_results_locked()
            worker = self._workers.get(task_id)
            if worker is None:
                if task_id in self._results:
                    report = self._results[task_id][1]
                    raise RuntimeError(
                        f"任务 {task_id} 已归档或进程已关闭，无法执行 /compact；"
                        f"如需继续对话，请传入 session_id={report.session_id} 启动新回合。"
                    )
                raise self._missing_task_error(task_id)
            sid = worker.session_id
            if sid in self._starting:
                raise RuntimeError(f"会话 {sid} 正在启动或执行其他维护命令，请稍后再试。")
            if worker.status in {"running", "starting"}:
                raise RuntimeError(
                    f"任务 {task_id} 仍在运行中，无法执行 /compact；"
                    f"请先调用 dsh_wait(task_ids=['{task_id}']) 等待结束后再试。"
                )
            if worker.status in {"needs_approval", "needs_input"}:
                raise RuntimeError(
                    f"任务 {task_id} 正在等待交互（{worker.status}），无法执行 /compact；"
                    "请先通过 dsh_approve/dsh_answer 完成当前交互。"
                )
            if not worker.is_alive():
                raise RuntimeError(
                    f"任务 {task_id} 的 dsh 进程已退出，无法执行 /compact；"
                    f"请传入 session_id={sid} 或省略 session_id 启动新回合。"
                )
            self._starting.add(sid)
        try:
            res = worker.run_command("/compact", timeout=timeout)
            return {
                "task_id": task_id,
                "session_id": sid,
                "command": "/compact",
                "status": "ok",
                "result": res,
            }
        finally:
            with self._lock:
                self._starting.discard(sid)
                self._state_cond.notify_all()

    def get_changes(
        self,
        task_id: str,
        *,
        detail: str = "summary",
        path: str | None = None,
        symbol: str | None = None,
        max_chars: int = 12000,
    ) -> str:
        if detail not in {"summary", "diff"}:
            raise ValueError(f"非法 detail={detail!r}，仅支持 'summary' 或 'diff'。")
        with self._lock:
            self._prune_results_locked()
            if task_id in self._results:
                report = self._results[task_id][1]
                changes = report.changes or TaskChanges(task_id=task_id, files=(), diffs_by_path=())
            elif task_id in self._workers:
                worker = self._workers[task_id]
                with worker.cond:
                    if worker.task_id != task_id:
                        raise self._missing_task_error(task_id)
                    changes = worker._changes_view_locked()
            else:
                raise self._missing_task_error(task_id)
        return changes.format_changes(
            detail=detail,
            path_filter=path,
            symbol=symbol,
            max_chars=max_chars,
        )

    def wait_tasks(
        self,
        task_ids: list[str],
        *,
        wait_all: bool = False,
        timeout_sec: float = MIN_WAIT_SEC,
        interrupt: threading.Event | None = None,
        on_progress: Callable[[int, str], None] | None = None,
        progress_interval_sec: float = PROGRESS_INTERVAL_SEC,
    ) -> list[TaskReport]:
        if not task_ids:
            raise ValueError("task_ids 不能为空列表。")
        interrupt = interrupt or threading.Event()
        deadline = time.monotonic() + max(0.0, timeout_sec)
        last_progress_at = time.monotonic()

        while True:
            progress_payload: tuple[int, str] | None = None
            with self._state_cond:
                self._prune_results_locked()
                tasks: list[DshSdkWorker | TaskReport] = []
                for tid in task_ids:
                    if tid in self._workers:
                        tasks.append(self._workers[tid])
                    elif tid in self._results:
                        tasks.append(self._results[tid][1])
                    else:
                        raise self._missing_task_error(tid)
                statuses = [t.status for t in tasks]
                ready = all if wait_all else any
                now = time.monotonic()
                remaining = deadline - now
                if (
                    remaining <= 0
                    or interrupt.is_set()
                    or any(s in {"needs_approval", "needs_input"} for s in statuses)
                    # 取消通知后，等待者应能在返回时安全地派发下一项写任务。
                    or ready(
                        s in TERMINAL_STATUSES
                        and (tid not in self._cancelling or self._cancelling[tid].retryable)
                        for tid, s in zip(task_ids, statuses)
                    )
                ):
                    return [t.snapshot() if isinstance(t, DshSdkWorker) else t for t in tasks]
                wait_slice = remaining
                if on_progress is not None and progress_interval_sec > 0:
                    elapsed_since_prog = now - last_progress_at
                    if elapsed_since_prog >= progress_interval_sec:
                        running_workers = [
                            t for t in tasks if isinstance(t, DshSdkWorker) and t.status == "running"
                        ]
                        if running_workers:
                            briefs = [w.progress_brief() for w in running_workers]
                            total_steps = sum(b[0] for b in briefs)
                            progress_payload = (total_steps, "[dsh] " + " | ".join(b[1] for b in briefs))
                            last_progress_at = now
                    else:
                        wait_slice = min(wait_slice, max(0.01, progress_interval_sec - elapsed_since_prog))
                if progress_payload is None:
                    self._state_cond.wait(timeout=wait_slice)
            if progress_payload is not None and on_progress is not None:
                try:
                    on_progress(progress_payload[0], progress_payload[1])
                except Exception:
                    pass

    def list_tasks(self) -> list[dict[str, Any]]:
        with self._lock:
            workers = list(self._workers.values())
        return [w.telemetry_dict() for w in workers]

    def cancel_task(self, task_id: str) -> TaskReport:
        pending_report: tuple[Path, str] | None = None
        with self._state_cond:
            # start_task 在发送 prompt 之前发布 Worker。避免先关闭会话、再发出旧 prompt。
            while (starting := self._workers.get(task_id)) is not None:
                if starting.status in TERMINAL_STATUSES or starting.session_id not in self._starting:
                    break
                self._state_cond.wait()
            worker = self._workers.get(task_id)
            if worker is not None:
                with worker.cond:
                    if worker.status in TERMINAL_STATUSES:
                        return worker.snapshot()
                    worker._flush_pending_writes_locked()
                    worker.status = "cancelled"
                    worker.phase = "cancelled"
                    worker.current_tool = None
                    worker.inflight_tools.clear()
                    worker.error = "已取消执行"
                    worker.finished_at = time.monotonic()
                    pending_report = worker._claim_report_write_locked()
                    worker.cond.notify_all()
                self._archive_locked(worker)
                pending = _Cancellation(worker, self._results[task_id][1])
                self._cancelling[task_id] = pending
                self._state_cond.notify_all()
            elif task_id in self._cancelling:
                pending = self._cancelling[task_id]
                if not pending.retryable:
                    return pending.report
                pending.retryable = False
                worker = pending.worker
            elif task_id in self._results:
                return self._results[task_id][1]
            else:
                raise self._missing_task_error(task_id)

        # 归档可立即查询，但同一会话和写入资格要保留到后端确认停止。
        stopped = False
        try:
            stopped = worker.stop_for_cancel()
        finally:
            with self._state_cond:
                if stopped:
                    del self._cancelling[task_id]
                else:
                    pending.retryable = True
                self._state_cond.notify_all()
            if pending_report is not None:
                worker.write_report_file(pending_report)
        if not stopped:
            raise RuntimeError(f"未确认任务 {task_id} 后端已停止，仍保留占用。请重试取消该任务。")
        return pending.report

    def cancel_all(self) -> int:
        with self._lock:
            ids = [tid for tid, w in self._workers.items() if w.status not in TERMINAL_STATUSES]
            ids.extend(tid for tid, pending in self._cancelling.items() if pending.retryable)
        count = 0
        failures: list[str] = []
        for tid in ids:
            try:
                count += self.cancel_task(tid).status == "cancelled"
            except RuntimeError as exc:
                # 一个后端未确认关闭时，其他任务仍应收到取消指令。
                failures.append(str(exc))
        if failures:
            raise RuntimeError("\n".join(failures))
        return count

    def shutdown_all(self) -> None:
        self._stop.set()
        self._cleaner.join()
        with self._lock:
            workers = list(self._workers.values())
            self._workers.clear()
            self._session_index.clear()
            self._state_cond.notify_all()
        if workers:
            if len(workers) == 1:
                workers[0].close(graceful=True)
            else:
                threads = [
                    threading.Thread(target=w.close, kwargs={"graceful": True}, daemon=True)
                    for w in workers
                ]
                for t in threads:
                    t.start()
                for t in threads:
                    t.join(timeout=8.0)
        with self._companion_lock:
            host = self._companion
            self._companion = None
        if host is not None:
            host.close(graceful=True)


TOOL_DEFINITIONS: list[dict[str, Any]] = [
    {
        "name": "dsh_run",
        "description": (
            "用户明确指定供应商、模型或思考等级时，必须通过对应参数原样传入，禁止擅自替换。可用组合见 dsh_models。"
            "同步运行或续跑本地 DeepSeek Harness (`dsh --profile sdk-preset`) 子代理任务，阻塞至完成、"
            "失败、触发审批/提问中断或超时。在 stdio 模式下仅预计 ≤ 2 分钟的极短单任务（如单文件只读核对、极简问答）才允许直接调用本工具；"
            "凡涉及 role='implement'、reasoning_effort='max'、多文件改动、跨文件/全库调研或构建/测试运行，一律视为 >3 分钟长任务，"
            "必须改用 dsh_spawn 并立即设置宿主定时器（常规 5–10 分钟 / 大型 15–20 分钟）等待唤醒。HTTP/SSE 模式可直接阻塞调用。"
            "服务端执行严格单写互斥锁：同一时刻仅允许 1 个修改任务运行，期间可并发派发 mode='read-only' 或 role='recon'/'verify' 的只读任务。"
        ),
        "inputSchema": {
            "type": "object",
            "additionalProperties": False,
            "properties": {
                "task": {
                    "type": "string",
                    "description": "发送给 dsh 的清晰闭环任务指令。必须使用英文编写，并要求子代理全程使用英文思考、汇报及编写中间文档；仅代码注释与可能给用户阅读的正式文档可使用中文。",
                },
                "agent_mode": AGENT_MODE_SCHEMA,
                **MODEL_PROPERTIES,
                "mode": {
                    "type": "string",
                    "enum": list(VALID_MODES),
                    "description": "权限模式（所有任务默认 danger-full-access，由本地安全网拦截高危指令）；续跑省略时沿用已缓存权限。",
                },
                "role": {
                    "type": "string",
                    "enum": list(VALID_ROLES),
                    "description": "角色决定汇报要求（默认 agent_mode=minimal、mode=danger-full-access）：recon(只读调研汇报)、implement(编码实现)、verify(测试验收)。",
                },
                "cwd": {"type": "string", "description": "可选工作目录（相对仓库根或绝对路径）。"},
                "add_dirs": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "仅 workspace-write 生效的额外可写目录。",
                },
                "session_id": {"type": "string", "description": "复用或恢复会话。每轮生成新 task_id，旧 ID 仅查询历史结果。"},
                "label": {"type": "string", "description": "可选任务简短标签，便于辨识。"},
                "timeout_sec": {
                    "type": "integer",
                    "default": 900,
                    "minimum": 10,
                    "maximum": 900,
                    "description": "本次等待上限秒数（10..900，默认 900，任务完成即立即返回）。",
                },
                "max_final_chars": {
                    "type": "integer",
                    "default": 0,
                    "minimum": 0,
                    "description": "限制最终返回正文字符数；0 表示不截断，完整正文同时落盘为 .report.md。",
                },
            },
            "required": ["task"],
        },
    },
    {
        "name": "dsh_spawn",
        "description": (
            "用户明确指定供应商、模型或思考等级时，必须通过对应参数原样传入，禁止擅自替换。可用组合见 dsh_models。"
            "异步在后台拉起一个 DeepSeek Harness (`dsh --profile sdk-preset`) 子代理，立即返回 task_id 与 session_id，"
            "用于并发多个只读任务、「1 写 + N 只读」并发，以及所有长任务（role='implement'、reasoning_effort='max'、多文件改动、跨文件/全库调研、构建/测试）。"
            "stdio 模式下派发后必须立即设置宿主定时器（常规编码/调研 5–10 分钟，大型重构/多模块实现/全量测试 15–20 分钟；勿设 1–3 分钟短定时或高频轮询）并结束本轮等待唤醒，"
            "醒来后再调用 dsh_manage(action='status') 收取结果，严禁在 dsh_spawn 后顺手调用或循环重试 dsh_wait。"
            "仅预计 ≤ 2 分钟的极短任务或 HTTP/SSE 模式才允许直接使用阻塞式 dsh_wait。"
            "严格单写互斥：已有修改任务活动时允许并发派发 mode='read-only' 或 role='recon'/'verify' 任务。"
        ),
        "inputSchema": {
            "type": "object",
            "additionalProperties": False,
            "properties": {
                "task": {
                    "type": "string",
                    "description": "发送给 dsh 的清晰闭环任务指令。必须使用英文编写，并要求子代理全程使用英文思考、汇报及编写中间文档；仅代码注释与可能给用户阅读的正式文档可使用中文。",
                },
                "agent_mode": AGENT_MODE_SCHEMA,
                **MODEL_PROPERTIES,
                "mode": {
                    "type": "string",
                    "enum": list(VALID_MODES),
                    "description": "权限模式（所有任务默认 danger-full-access，由本地安全网拦截高危指令）；续跑省略时沿用已缓存权限。",
                },
                "role": {
                    "type": "string",
                    "enum": list(VALID_ROLES),
                    "description": "可选角色预设（均默认 danger-full-access）：recon(调研汇报)、implement(编码实现)、verify(测试验收)。",
                },
                "cwd": {"type": "string", "description": "可选工作目录（相对仓库根或绝对路径）。"},
                "add_dirs": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "仅 workspace-write 生效的额外可写目录。",
                },
                "session_id": {"type": "string", "description": "复用或恢复会话。每轮生成新 task_id，旧 ID 仅查询历史结果。"},
                "label": {"type": "string", "description": "可选任务简短标签，便于辨识。"},
            },
            "required": ["task"],
        },
    },
    {
        "name": "dsh_wait",
        "description": (
            "【超时警告】仅适用于预计 ≤ 2 分钟的极短任务或 HTTP/SSE 模式。"
            "在 stdio 模式下客户端通常约 3 分钟硬超时，禁止对编码/调研/测试类长任务调用或反复重试 dsh_wait；"
            "请改用 dsh_spawn + 宿主定时器（常规 5–10 分钟 / 大型 15–20 分钟）等待唤醒后调用 dsh_manage(action='status')。"
            "阻塞等待后台任务（满足条件立即返回，审批或提问优先返回）。"
            "下一次只等待末行 pending_task_ids 中的任务，列表为空时停止等待。归档结果最多 128 条，保留 1 小时。"
        ),
        "inputSchema": {
            "type": "object",
            "additionalProperties": False,
            "properties": {
                "task_ids": {
                    "type": "array",
                    "items": {"type": "string"},
                    "minItems": 1,
                    "description": "待等待的 task_id 列表。",
                },
                "wait_all": {
                    "type": "boolean",
                    "default": False,
                    "description": "false 等任一任务结束，true 等全部结束。两种模式遇审批或提问均提前返回。",
                },
                "timeout_sec": {
                    "type": "integer", "default": 900, "minimum": MIN_WAIT_SEC, "maximum": 900,
                    "description": "等待上限为 180–900 秒（默认 900）。【警告】仅适用于 ≤ 2 分钟极短任务或 HTTP/SSE 模式；stdio 客户端通常约 3 分钟硬超时，长任务禁止调用或重试本工具，请改用宿主定时器 + dsh_manage(action='status')。",
                },
                "max_final_chars": {
                    "type": "integer",
                    "default": 0,
                    "minimum": 0,
                    "description": "限制最终返回正文字符数；0 表示不截断，完整正文同时落盘为 .report.md。",
                },
            },
            "required": ["task_ids"],
        },
    },
    {
        "name": "dsh_approve",
        "description": "响应 status=needs_approval 的 dsh 权限审批挂起请求，放行或拒绝后可立即原地继续执行。",
        "inputSchema": {
            "type": "object",
            "additionalProperties": False,
            "properties": {
                "task_id": {"type": "string", "description": "处于 needs_approval 状态的任务 task_id。"},
                "request_id": {"type": "string", "description": "needs_approval 输出中返回的审批请求 request_id。"},
                "decision": {
                    "type": "string",
                    "enum": ["allow", "reject", "cancel"],
                    "description": "审批决定：allow 放行、reject 拒绝本次操作、cancel 取消任务。",
                },
                "wait": {
                    "type": "boolean",
                    "default": True,
                    "description": "true 审批后继续阻塞等待任务结果，false 立即返回当前状态。",
                },
                "timeout_sec": {
                    "type": "integer",
                    "default": 900,
                    "minimum": 1,
                    "maximum": 900,
                    "description": "wait=true 时的等待上限秒数（1..900，默认 900）。",
                },
            },
            "required": ["task_id", "request_id", "decision"],
        },
    },
    {
        "name": "dsh_answer",
        "description": "响应 status=needs_input 的 dsh 提问挂起请求（answers 每项含 id 与 selected 列表，可选 custom）。",
        "inputSchema": {
            "type": "object",
            "additionalProperties": False,
            "properties": {
                "task_id": {"type": "string", "description": "处于 needs_input 状态的任务 task_id。"},
                "request_id": {"type": "string", "description": "needs_input 输出中返回的提问请求 request_id。"},
                "answers": {
                    "type": "array",
                    "description": "针对提问列表的回答数组（cancelled=false 时传入）。",
                    "items": {
                        "type": "object",
                        "additionalProperties": False,
                        "properties": {
                            "id": {"type": "string", "description": "对应问题的 id。"},
                            "selected": {
                                "type": "array",
                                "items": {"type": "string"},
                                "description": "所选选项值列表。",
                            },
                            "custom": {"type": "string", "description": "可选自定义补充说明。"},
                        },
                        "required": ["id", "selected"],
                    },
                },
                "cancelled": {
                    "type": "boolean",
                    "default": False,
                    "description": "true 表示取消本次提问交互，false 表示提交 answers。",
                },
                "wait": {
                    "type": "boolean",
                    "default": True,
                    "description": "true 提交回答后继续阻塞等待任务结果，false 立即返回当前状态。",
                },
                "timeout_sec": {
                    "type": "integer",
                    "default": 900,
                    "minimum": 1,
                    "maximum": 900,
                    "description": "wait=true 时的等待上限秒数（1..900，默认 900）。",
                },
            },
            "required": ["task_id", "request_id"],
        },
    },
    {
        "name": "dsh_manage",
        "description": (
            "查询或取消当前 MCP 服务端托管的 dsh 子代理会话，查看队列/写锁指标，"
            "按有界预算渐进读取 `.jsonl` 高信号事件轨迹（trace，不受冷却限制），或向空闲存活会话发送 `/compact`。"
            "注意：任务运行中对 list/status 启用冷却限频；stdio 模式下长任务请挂 5–15 分钟宿主定时器等待唤醒后查 status，勿高频轮询或反复调 dsh_wait；仅极短任务或 HTTP/SSE 模式可直接调 dsh_wait。"
        ),
        "inputSchema": {
            "type": "object",
            "additionalProperties": False,
            "properties": {
                "action": {
                    "type": "string",
                    "enum": list(MANAGE_ACTIONS),
                    "description": "操作类型：list(列举任务)、status(查询单任务)、cancel(取消单任务)、cancel_all(取消全部)、metrics(队列与写锁指标)、trace(读取事件轨迹)、compact(压缩空闲会话上下文)。",
                },
                "task_id": {
                    "type": "string",
                    "description": "action 为 status、cancel、trace 或 compact 时必填。",
                },
                "trace_mode": {
                    "type": "string",
                    "enum": list(TRACE_MODES),
                    "default": "tail",
                    "description": "仅 action=trace 时生效：tail 返回最近高信号事件；outline 返回结构化骨架事件。",
                },
                "limit": {
                    "type": "integer",
                    "default": DEFAULT_TRACE_LIMIT,
                    "minimum": 1,
                    "maximum": MAX_TRACE_LIMIT,
                    "description": "仅 action=trace 时生效：最多返回事件数（1..200，默认 20）。",
                },
                "max_chars": {
                    "type": "integer",
                    "default": DEFAULT_TRACE_MAX_CHARS,
                    "minimum": 0,
                    "description": f"仅 action=trace 时生效：字符预算（默认 {DEFAULT_TRACE_MAX_CHARS}，0 表示安全上限 {MAX_TRACE_MAX_CHARS}）。",
                },
            },
            "required": ["action"],
        },
    },
    {
        "name": "dsh_changes",
        "description": (
            "零模型开销的旁路代码变更摘要工具：按 task_id 返回该任务改动的文件、增删行数及多语言（Python/GDScript/Rust/JS/TS/Go/Java/Kotlin/C#/Swift/Scala/C/C++/Ruby/PHP/Lua/Shell）符号摘要与语言感知的公开 API/持久化标记，"
            "或按 path/symbol 精准提取局部 diff，帮助主模型免读大文件快速验收。"
        ),
        "inputSchema": {
            "type": "object",
            "additionalProperties": False,
            "properties": {
                "task_id": {"type": "string", "description": "目标任务的 task_id（活动或已归档均可）。"},
                "detail": {
                    "type": "string",
                    "enum": ["summary", "diff"],
                    "default": "summary",
                    "description": "summary 返回文件与符号结构化摘要；diff 返回匹配路径或符号的局部补丁。",
                },
                "path": {"type": "string", "description": "可选：按仓库相对路径或子串过滤文件。"},
                "symbol": {"type": "string", "description": "可选（detail=diff 时生效）：按函数/类/变量/信号名只抽取相关变更块。"},
                "max_chars": {
                    "type": "integer",
                    "default": 12000,
                    "minimum": 0,
                    "description": "detail=diff 时最大返回字符数（0 表示不截断，默认 12000）。",
                },
            },
            "required": ["task_id"],
        },
    },
    {
        "name": "dsh_models",
        "description": "查询当前启用的供应商、模型、默认值和各模型允许的思考等级。无需发起模型请求。",
        "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False},
    },
]


TOOL_FIELDS = {
    tool["name"]: set(tool["inputSchema"]["properties"])
    for tool in TOOL_DEFINITIONS
}
DISPATCH_FIELDS = {
    name: fields for name, fields in TOOL_FIELDS.items() if name in {"dsh_run", "dsh_spawn"}
}
ANSWER_ITEM_FIELDS = {"id", "selected", "custom"}


class McpProtocolHandler:
    """传输无关的 MCP JSON-RPC 2.0 协议与工具调度核心（供 stdio 与 HTTP/SSE 复用）。"""

    def __init__(
        self,
        manager: DshSubagentManager,
        *,
        poll_cooldown_sec: float = MANAGE_POLL_COOLDOWN_SEC,
        progress_interval_sec: float = PROGRESS_INTERVAL_SEC,
        transport: str = "stdio",
    ) -> None:
        if transport not in VALID_TRANSPORTS:
            raise ValueError(f"transport must be one of {list(VALID_TRANSPORTS)}, got {transport!r}")
        self.manager = manager
        self.transport = transport
        self.poll_cooldown_sec = max(0.0, float(poll_cooldown_sec))
        self.progress_interval_sec = max(0.0, float(progress_interval_sec))
        # 拆分控制、短派发与长等待三类线程池，避免长等待阻塞派发或控制查询。
        self._control = ThreadPoolExecutor(max_workers=4, thread_name_prefix="mcp-control")
        self._dispatch = ThreadPoolExecutor(max_workers=8, thread_name_prefix="mcp-dispatch")
        self._wait_pool = ThreadPoolExecutor(max_workers=16, thread_name_prefix="mcp-wait")
        self._requests_lock = threading.Lock()
        self._requests: dict[str | int, threading.Event] = {}

        self._poll_lock = threading.Lock()
        self._last_running_list_poll_at: float | None = None
        self._last_running_status_poll_at: dict[str, float] = {}

        self._metrics_lock = threading.Lock()
        self._active_by_pool: dict[str, int] = {"control": 0, "dispatch": 0, "wait": 0}
        self._max_queue_wait_ms: int = 0
        self._total_requests: int = 0
        self._recent_requests: deque[dict[str, Any]] = deque(maxlen=20)

    def select_pool(self, tool_name: str, args: dict[str, Any]) -> tuple[str, ThreadPoolExecutor]:
        if tool_name == "dsh_manage" and args.get("action") == "compact":
            return "dispatch", self._dispatch
        if tool_name in {"dsh_manage", "dsh_changes"}:
            return "control", self._control
        if tool_name == "dsh_spawn":
            return "dispatch", self._dispatch
        if tool_name in {"dsh_approve", "dsh_answer"} and args.get("wait") is False:
            return "dispatch", self._dispatch
        return "wait", self._wait_pool

    @staticmethod
    def is_long_running_call(tool_name: str, args: dict[str, Any]) -> bool:
        if tool_name in LONG_RUNNING_TOOLS:
            return True
        if tool_name in {"dsh_approve", "dsh_answer"} and args.get("wait") is not False:
            return True
        return False

    def handle_initialize(self, params: dict[str, Any]) -> dict[str, Any]:
        client_ver = params.get("protocolVersion")
        proto = (
            client_ver
            if isinstance(client_ver, str) and client_ver in SUPPORTED_PROTOCOL_VERSIONS
            else DEFAULT_PROTOCOL_VERSION
        )
        return {
            "protocolVersion": proto,
            "capabilities": {"tools": {"listChanged": False}},
            "serverInfo": {"name": "dsh-subagent", "version": "0.2.0"},
            "instructions": _build_server_instructions(self.transport),
        }

    def handle_tools_list(self) -> dict[str, Any]:
        return {"tools": TOOL_DEFINITIONS}

    def handle_notification(self, frame: dict[str, Any]) -> None:
        method = frame.get("method")
        if method == "notifications/cancelled" and isinstance(frame.get("params"), dict):
            target = frame["params"].get("requestId")
            if isinstance(target, (str, int)):
                self.cancel_request(target)

    def register_request(self, req_id: str | int, event: threading.Event | None = None) -> threading.Event | None:
        with self._requests_lock:
            if req_id in self._requests:
                return None
            ev = event if event is not None else threading.Event()
            self._requests[req_id] = ev
            return ev

    def unregister_request(self, req_id: str | int) -> None:
        with self._requests_lock:
            self._requests.pop(req_id, None)

    def cancel_request(self, req_id: str | int) -> None:
        with self._requests_lock:
            event = self._requests.get(req_id)
            if event is not None:
                event.set()
        self.manager.notify_waiters()

    def _require_non_empty_str(self, tool_name: str, args: dict[str, Any], key: str, hint: str = "") -> str:
        if key not in args or args[key] is None:
            suffix = f" {hint}" if hint else ""
            raise McpParamError(f"{tool_name} requires non-empty string argument '{key}'.{suffix}")
        val = args[key]
        if not isinstance(val, str) or not val.strip():
            suffix = f" {hint}" if hint else ""
            raise McpParamError(f"{tool_name} argument '{key}' must be a non-empty string.{suffix}")
        return val

    def _check_optional_str(self, tool_name: str, args: dict[str, Any], key: str) -> None:
        if key in args and args[key] is not None and not isinstance(args[key], str):
            raise McpParamError(f"{tool_name} argument '{key}' must be a string.")

    def _check_optional_bool(self, tool_name: str, args: dict[str, Any], key: str) -> None:
        if key in args and args[key] is not None and not isinstance(args[key], bool):
            raise McpParamError(f"{tool_name} argument '{key}' must be a boolean.")

    def _check_optional_int(self, tool_name: str, args: dict[str, Any], key: str) -> None:
        if key in args and args[key] is not None and not _is_int(args[key]):
            raise McpParamError(f"{tool_name} argument '{key}' must be an integer.")

    def _check_optional_enum(
        self, tool_name: str, args: dict[str, Any], key: str, allowed: tuple[str, ...]
    ) -> None:
        if key in args and args[key] is not None:
            val = args[key]
            if not isinstance(val, str) or val not in allowed:
                raise McpParamError(
                    f"{tool_name} argument '{key}' must be one of {list(allowed)}."
                )

    def _check_optional_str_list(self, tool_name: str, args: dict[str, Any], key: str) -> None:
        if key in args and args[key] is not None:
            val = args[key]
            if not isinstance(val, list) or not all(isinstance(x, str) for x in val):
                raise McpParamError(f"{tool_name} argument '{key}' must be an array of strings.")

    def validate_tool_call(self, tool_name: Any, raw_args: Any) -> tuple[str, dict[str, Any]]:
        if not isinstance(tool_name, str) or not tool_name.strip():
            raise McpParamError("tools/call requires a non-empty string 'name'.")
        if raw_args is None:
            args: dict[str, Any] = {}
        elif isinstance(raw_args, dict):
            args = raw_args
        else:
            raise McpParamError("tools/call 'arguments' must be a JSON object.")

        if tool_name not in TOOL_FIELDS:
            raise McpParamError(f"Unknown tool: {tool_name}. Call tools/list to inspect available tools.")

        if tool_name == "dsh_models":
            if args:
                raise McpParamError("dsh_models 不接受参数")
            return tool_name, args

        allowed_fields = TOOL_FIELDS[tool_name]
        unknown = args.keys() - allowed_fields
        if unknown:
            raise McpParamError(
                f"{tool_name} 未知参数 {sorted(unknown)}，允许参数: {sorted(allowed_fields)}。"
            )

        if tool_name in {"dsh_run", "dsh_spawn"}:
            self._require_non_empty_str(tool_name, args, "task")
            self._check_optional_enum(tool_name, args, "agent_mode", AGENT_MODES)
            for key in MODEL_PROPERTIES:
                # why: OpenAI strict-mode 等客户端会对全部可选字段显式传 null；此处将 None 视作未传，空串/非法类型仍报 -32602。
                if key in args and args[key] is not None:
                    self._require_non_empty_str(tool_name, args, key)
            self._check_optional_str(tool_name, args, "session_id")
            sid_val = args.get("session_id")
            if isinstance(sid_val, str) and sid_val != "" and not sid_val.strip():
                raise McpParamError(f"{tool_name} argument 'session_id' must be a non-empty string.")
            if not (isinstance(sid_val, str) and sid_val.strip()):
                try:
                    CATALOG.resolve(args.get("provider"), args.get("model"), args.get("reasoning_effort"))
                except ValueError as exc:
                    raise McpParamError(str(exc)) from exc
            self._check_optional_enum(tool_name, args, "mode", VALID_MODES)
            self._check_optional_enum(tool_name, args, "role", VALID_ROLES)
            self._check_optional_str(tool_name, args, "cwd")
            self._check_optional_str_list(tool_name, args, "add_dirs")
            self._check_optional_str(tool_name, args, "label")
            if tool_name == "dsh_run":
                self._check_optional_int(tool_name, args, "timeout_sec")
                self._check_optional_int(tool_name, args, "max_final_chars")
            return tool_name, args

        if tool_name == "dsh_wait":
            task_ids = args.get("task_ids")
            if (
                not isinstance(task_ids, list)
                or not task_ids
                or not all(isinstance(x, str) and x.strip() for x in task_ids)
            ):
                raise McpParamError(
                    "dsh_wait requires 'task_ids' to be a non-empty array of task_id strings. "
                    "Call dsh_manage(action='list') to inspect active task IDs."
                )
            self._check_optional_bool(tool_name, args, "wait_all")
            self._check_optional_int(tool_name, args, "timeout_sec")
            self._check_optional_int(tool_name, args, "max_final_chars")
            return tool_name, args

        if tool_name == "dsh_approve":
            self._require_non_empty_str(
                tool_name, args, "task_id", "Call dsh_manage(action='list') to inspect active tasks."
            )
            self._require_non_empty_str(
                tool_name, args, "request_id", "Check the pending request_id from needs_approval output."
            )
            self._require_non_empty_str(tool_name, args, "decision")
            self._check_optional_enum(tool_name, args, "decision", ("allow", "reject", "cancel"))
            self._check_optional_bool(tool_name, args, "wait")
            self._check_optional_int(tool_name, args, "timeout_sec")
            return tool_name, args

        if tool_name == "dsh_answer":
            self._require_non_empty_str(
                tool_name, args, "task_id", "Call dsh_manage(action='list') to inspect active tasks."
            )
            self._require_non_empty_str(
                tool_name, args, "request_id", "Check the pending request_id from needs_input output."
            )
            self._check_optional_bool(tool_name, args, "cancelled")
            is_cancelled = args.get("cancelled") is True
            cleaned_args = dict(args)
            if "answers" in args and args["answers"] is not None:
                answers = args["answers"]
                if not isinstance(answers, list) or not all(isinstance(x, dict) for x in answers):
                    raise McpParamError("dsh_answer argument 'answers' must be an array of objects.")
                sanitized_answers: list[dict[str, Any]] = []
                for idx, item in enumerate(answers):
                    item_unknown = item.keys() - ANSWER_ITEM_FIELDS
                    if item_unknown:
                        raise McpParamError(
                            f"dsh_answer answers[{idx}] 未知参数 {sorted(item_unknown)}，允许参数: {sorted(ANSWER_ITEM_FIELDS)}。"
                        )
                    self._require_non_empty_str(f"dsh_answer answers[{idx}]", item, "id")
                    sel = item.get("selected")
                    if not isinstance(sel, list) or not all(isinstance(s, str) for s in sel):
                        raise McpParamError(
                            f"dsh_answer answers[{idx}] requires 'selected' to be an array of strings."
                        )
                    self._check_optional_str(f"dsh_answer answers[{idx}]", item, "custom")
                    # why: 兼容可选 custom: null 并剥离该键，避免旧版或严格校验后端将其视为 BAD_ANSWER。
                    sanitized = {k: v for k, v in item.items() if not (k == "custom" and v is None)}
                    sanitized_answers.append(sanitized)
                if not is_cancelled and not sanitized_answers:
                    # why: respond_question 会在发送前清空 pending_request；在参数层拦截空答案可防止提问回合不可恢复卡死。
                    raise McpParamError("dsh_answer requires non-empty 'answers' when cancelled is not true.")
                cleaned_args["answers"] = sanitized_answers
            elif not is_cancelled:
                # why: 同上，cancelled!=true 时必须在清空 pending_request 前拦截缺失或 null 的 answers。
                raise McpParamError("dsh_answer requires non-empty 'answers' when cancelled is not true.")
            self._check_optional_bool(tool_name, args, "wait")
            self._check_optional_int(tool_name, args, "timeout_sec")
            return tool_name, cleaned_args

        if tool_name == "dsh_manage":
            action = self._require_non_empty_str(
                tool_name, args, "action", f"Must be one of {list(MANAGE_ACTIONS)}."
            )
            self._check_optional_enum(tool_name, args, "action", MANAGE_ACTIONS)
            if action in {"status", "cancel", "trace", "compact"}:
                self._require_non_empty_str(
                    tool_name,
                    args,
                    "task_id",
                    f"dsh_manage(action='{action}') requires 'task_id'. Call dsh_manage(action='list') to inspect task IDs.",
                )
            else:
                self._check_optional_str(tool_name, args, "task_id")
            self._check_optional_enum(tool_name, args, "trace_mode", TRACE_MODES)
            self._check_optional_int(tool_name, args, "limit")
            self._check_optional_int(tool_name, args, "max_chars")
            return tool_name, args

        if tool_name == "dsh_changes":
            self._require_non_empty_str(
                tool_name, args, "task_id", "Call dsh_manage(action='list') to inspect task IDs."
            )
            self._check_optional_enum(tool_name, args, "detail", ("summary", "diff"))
            self._check_optional_str(tool_name, args, "path")
            self._check_optional_str(tool_name, args, "symbol")
            self._check_optional_int(tool_name, args, "max_chars")
            return tool_name, args

        raise McpParamError(f"Unknown tool: {tool_name}. Call tools/list to inspect available tools.")

    def _server_metrics(self) -> dict[str, Any]:
        with self._metrics_lock:
            active = dict(self._active_by_pool)
            max_q = self._max_queue_wait_ms
            total = self._total_requests
            recent = list(self._recent_requests)
        return {
            "active_requests": sum(active.values()),
            "active_by_pool": active,
            "total_requests": total,
            "max_queue_wait_ms": max_q,
            "poll_cooldown_sec": self.poll_cooldown_sec,
            "write_lock": self.manager.write_lock_status(),
            "companion": self.manager.companion_status(),
            "recent_requests": recent,
        }

    def _running_guidance(self) -> str:
        if self.transport == "http":
            return (
                "[transport=http] 任务仍在后台执行中；"
                "请使用阻塞式 dsh_wait 等待完成或中断，无需高频轮询。"
            )
        return (
            "[transport=stdio] 任务已在后台运行（stdio 客户端单次调用通常 ~3 分钟超时）。"
            "请勿对编码/调研/测试等非瞬时任务调用 dsh_wait；"
            "请立即设置 5–15 分钟宿主定时器（如 schedule）并结束本轮等待唤醒，"
            "醒来后调用 dsh_manage(action='status') 收取结果；"
            "中途排查进度请使用不受冷却限制的 dsh_manage(action='trace')。"
        )

    def _format_report_for_transport(self, report: TaskReport, max_final_chars: int = 0) -> str:
        if report.status == "running":
            return f"{report.header}\n---\n{self._running_guidance()}"
        return report.format_report(max_final_chars)

    def _check_list_poll_cooldown(self, items: list[dict[str, Any]]) -> str | None:
        running_ids = [item["task_id"] for item in items if item.get("status") == "running"]
        if not running_ids or self.poll_cooldown_sec <= 0:
            return None
        now = time.monotonic()
        with self._poll_lock:
            last = self._last_running_list_poll_at
            if last is not None and (now - last) < self.poll_cooldown_sec:
                age = int(now - last)
                if self.transport == "http":
                    return (
                        f"[dsh] 轮询冷却中（距上次查询仅 {age}s，冷却 {int(self.poll_cooldown_sec)}s）："
                        f"仍有任务在后台运行 {json.dumps(running_ids)}，请直接调用阻塞式 "
                        "dsh_wait(task_ids=..., wait_all=true, timeout_sec=900) 等待完成，勿高频轮询。"
                        "如需中止请使用 dsh_manage(action='cancel')；如需查看高信号事件轨迹可使用 dsh_manage(action='trace')。"
                    )
                return (
                    f"[dsh] [transport=stdio] 轮询冷却中（距上次查询仅 {age}s，冷却 {int(self.poll_cooldown_sec)}s）："
                    f"仍有任务在后台运行 {json.dumps(running_ids)}。请勿高频轮询，也不要在长任务上反复调用 dsh_wait；"
                    "请设置 5–15 分钟宿主定时器（如 schedule）等待唤醒后再调用 dsh_manage(action='status')。"
                    "如需中途排查高信号事件轨迹，请使用不受冷却限制的 dsh_manage(action='trace')；"
                    "如需中止请使用 dsh_manage(action='cancel')。"
                )
            self._last_running_list_poll_at = now
        return None

    def _check_status_poll_cooldown(self, task_id: str, status: str) -> str | None:
        if status != "running" or self.poll_cooldown_sec <= 0:
            with self._poll_lock:
                self._last_running_status_poll_at.pop(task_id, None)
            return None
        now = time.monotonic()
        with self._poll_lock:
            if len(self._last_running_status_poll_at) > 256:
                expired = [
                    tid
                    for tid, ts in self._last_running_status_poll_at.items()
                    if (now - ts) >= self.poll_cooldown_sec
                ]
                for tid in expired:
                    self._last_running_status_poll_at.pop(tid, None)
            last = self._last_running_status_poll_at.get(task_id)
            if last is not None and (now - last) < self.poll_cooldown_sec:
                age = int(now - last)
                if self.transport == "http":
                    return (
                        f"[dsh] 轮询冷却中（task_id={task_id} 距上次查询仅 {age}s，冷却 {int(self.poll_cooldown_sec)}s）："
                        "任务仍在后台运行，请直接调用阻塞式 dsh_wait(task_ids=[...], timeout_sec=900) 等待完成，勿高频轮询。"
                        "如需查看最新高信号事件轨迹，请使用 dsh_manage(action='trace', task_id=...)."
                    )
                return (
                    f"[dsh] [transport=stdio] 轮询冷却中（task_id={task_id} 距上次查询仅 {age}s，冷却 {int(self.poll_cooldown_sec)}s）："
                    "任务仍在后台运行。请勿高频轮询，也不要在长任务上反复调用 dsh_wait；"
                    "请设置 5–15 分钟宿主定时器（如 schedule）等待唤醒后再调用 dsh_manage(action='status')。"
                    "如需中途排查高信号事件轨迹，请使用不受冷却限制的 dsh_manage(action='trace', task_id=...)。"
                )
            self._last_running_status_poll_at[task_id] = now
        return None

    def call_tool(
        self,
        name: str,
        args: dict[str, Any],
        interrupt: threading.Event | None = None,
        progress_token: str | int | None = None,
        emit_progress: Callable[[str | int, int, str], None] | None = None,
    ) -> tuple[str, bool]:
        on_progress: Callable[[int, str], None] | None = None
        if progress_token is not None and emit_progress is not None:
            progress_seq = 0

            def _emit(_step_count: int, message: str) -> None:
                nonlocal progress_seq
                # why: MCP 2025-03-26+ 要求同一 progressToken 的 progress 严格递增；传 step 总和会在长步骤停滞或部分任务结束时回退。
                progress_seq += 1
                emit_progress(progress_token, progress_seq, message)

            on_progress = _emit

        try:
            if interrupt and interrupt.is_set():
                return "请求已取消", True
            if name == "dsh_models":
                return json.dumps(CATALOG.describe(), ensure_ascii=False), False
            if name == "dsh_run":
                timeout_sec = max(10, min(900, 900 if args.get("timeout_sec") is None else int(args["timeout_sec"])))
                max_chars = max(0, 0 if args.get("max_final_chars") is None else int(args["max_final_chars"]))
                tid = self.manager.start_task(
                    cancelled=interrupt,
                    task=str(args.get("task", "")),
                    mode=args.get("mode"),
                    agent_mode=args.get("agent_mode"),
                    provider=args.get("provider"),
                    model=args.get("model"),
                    reasoning_effort=args.get("reasoning_effort"),
                    role=args.get("role"),
                    cwd=args.get("cwd"),
                    add_dirs=args.get("add_dirs"),
                    session_id=args.get("session_id"),
                    label=args.get("label"),
                )
                result = self.manager.wait_tasks(
                    [tid],
                    timeout_sec=timeout_sec,
                    interrupt=interrupt,
                    on_progress=on_progress,
                    progress_interval_sec=self.progress_interval_sec,
                )[0]
                if interrupt and interrupt.is_set():
                    self.manager.cancel_task(tid)
                return self._format_report_for_transport(result, max_chars), result.status == "failed"

            if name == "dsh_spawn":
                tid = self.manager.start_task(
                    task=str(args.get("task", "")),
                    mode=args.get("mode"),
                    agent_mode=args.get("agent_mode"),
                    provider=args.get("provider"),
                    model=args.get("model"),
                    reasoning_effort=args.get("reasoning_effort"),
                    role=args.get("role"),
                    cwd=args.get("cwd"),
                    add_dirs=args.get("add_dirs"),
                    session_id=args.get("session_id"),
                    label=args.get("label"),
                )
                return self._format_report_for_transport(self.manager.get_task(tid)), False

            if name == "dsh_wait":
                task_ids = [str(tid) for tid in (args.get("task_ids") or [])]
                wait_all = False if args.get("wait_all") is None else bool(args["wait_all"])
                timeout_sec = max(
                    MIN_WAIT_SEC, min(900, 900 if args.get("timeout_sec") is None else int(args["timeout_sec"]))
                )
                max_chars = max(0, 0 if args.get("max_final_chars") is None else int(args["max_final_chars"]))
                workers = self.manager.wait_tasks(
                    task_ids,
                    wait_all=wait_all,
                    timeout_sec=float(timeout_sec),
                    interrupt=interrupt,
                    on_progress=on_progress,
                    progress_interval_sec=self.progress_interval_sec,
                )
                blocks = [self._format_report_for_transport(w, max_final_chars=max_chars) for w in workers]
                any_failed = any(w.status == "failed" for w in workers)
                pending = [tid for tid, w in zip(task_ids, workers) if w.status == "running"]
                return "\n\n".join(blocks) + "\n[dsh] pending_task_ids=" + json.dumps(pending), any_failed

            if name == "dsh_approve":
                task_id = str(args.get("task_id", ""))
                request_id = str(args.get("request_id", ""))
                decision = str(args.get("decision", ""))
                wait_flag = True if args.get("wait") is None else bool(args["wait"])
                timeout_sec = max(1, min(900, 900 if args.get("timeout_sec") is None else int(args["timeout_sec"])))
                worker = self.manager.get_worker(task_id)
                worker.respond_approval(request_id, decision)
                if wait_flag:
                    self.manager.wait_tasks(
                        [task_id],
                        timeout_sec=timeout_sec,
                        interrupt=interrupt,
                        on_progress=on_progress,
                        progress_interval_sec=self.progress_interval_sec,
                    )
                result = self.manager.get_task(task_id)
                return self._format_report_for_transport(result), result.status == "failed"

            if name == "dsh_answer":
                task_id = str(args.get("task_id", ""))
                request_id = str(args.get("request_id", ""))
                cancelled = False if args.get("cancelled") is None else bool(args["cancelled"])
                raw_answers = args.get("answers")
                answers = (
                    [
                        {k: v for k, v in item.items() if not (k == "custom" and v is None)}
                        for item in raw_answers
                    ]
                    if isinstance(raw_answers, list)
                    else raw_answers
                )
                wait_flag = True if args.get("wait") is None else bool(args["wait"])
                timeout_sec = max(1, min(900, 900 if args.get("timeout_sec") is None else int(args["timeout_sec"])))
                worker = self.manager.get_worker(task_id)
                worker.respond_question(request_id, answers, cancelled)
                if wait_flag:
                    self.manager.wait_tasks(
                        [task_id],
                        timeout_sec=timeout_sec,
                        interrupt=interrupt,
                        on_progress=on_progress,
                        progress_interval_sec=self.progress_interval_sec,
                    )
                result = self.manager.get_task(task_id)
                return self._format_report_for_transport(result), result.status == "failed"

            if name == "dsh_manage":
                action = str(args.get("action", ""))
                if action == "list":
                    items = self.manager.list_tasks()
                    throttled = self._check_list_poll_cooldown(items)
                    if throttled is not None:
                        return throttled, False
                    return json.dumps(items, ensure_ascii=False, indent=2), False
                if action == "status":
                    tid = str(args.get("task_id", ""))
                    result = self.manager.get_task(tid)
                    throttled = self._check_status_poll_cooldown(tid, result.status)
                    if throttled is not None:
                        return throttled, False
                    return self._format_report_for_transport(result), result.status == "failed"
                if action == "cancel":
                    worker = self.manager.cancel_task(str(args.get("task_id", "")))
                    return worker.format_report(), False
                if action == "cancel_all":
                    count = self.manager.cancel_all()
                    return json.dumps({"cancelled": count}, ensure_ascii=False), False
                if action == "metrics":
                    return json.dumps(self._server_metrics(), ensure_ascii=False, indent=2), False
                if action == "trace":
                    tid = str(args.get("task_id", ""))
                    trace_mode = str(args.get("trace_mode") or "tail")
                    limit = DEFAULT_TRACE_LIMIT if args.get("limit") is None else int(args["limit"])
                    max_chars = DEFAULT_TRACE_MAX_CHARS if args.get("max_chars") is None else int(args["max_chars"])
                    return (
                        self.manager.get_trace(
                            tid,
                            trace_mode=trace_mode,
                            limit=limit,
                            max_chars=max_chars,
                        ),
                        False,
                    )
                if action == "compact":
                    tid = str(args.get("task_id", ""))
                    payload = self.manager.compact_task(tid)
                    return json.dumps(payload, ensure_ascii=False, indent=2), False
                return f"未知 manage action: {action}（支持 {list(MANAGE_ACTIONS)}）", True

            if name == "dsh_changes":
                tid = str(args.get("task_id", ""))
                detail = str(args.get("detail") or "summary")
                path_filter = args.get("path")
                symbol = args.get("symbol")
                max_chars = max(0, 12000 if args.get("max_chars") is None else int(args["max_chars"]))
                text = self.manager.get_changes(
                    tid,
                    detail=detail,
                    path=str(path_filter) if isinstance(path_filter, str) and path_filter else None,
                    symbol=str(symbol) if isinstance(symbol, str) and symbol else None,
                    max_chars=max_chars,
                )
                return text, False

            return f"未知工具: {name}", True
        except Exception as exc:
            return f"工具 {name} 执行错误: {exc}", True

    def execute_tools_call(
        self,
        params: dict[str, Any],
        pool_name: str,
        received_at: float,
        interrupt: threading.Event,
        emit_progress: Callable[[str | int, int, str], None] | None = None,
    ) -> dict[str, Any]:
        started_at = time.monotonic()
        queue_wait_ms = max(0, int((started_at - received_at) * 1000))
        with self._metrics_lock:
            self._active_by_pool[pool_name] = self._active_by_pool.get(pool_name, 0) + 1
            self._total_requests += 1
            if queue_wait_ms > self._max_queue_wait_ms:
                self._max_queue_wait_ms = queue_wait_ms
        try:
            tool_name, args = self.validate_tool_call(params.get("name"), params.get("arguments"))
            meta = params.get("_meta")
            raw_token = meta.get("progressToken") if isinstance(meta, dict) else None
            progress_token = raw_token if isinstance(raw_token, (str, int)) else None
            text, is_error = self.call_tool(
                tool_name,
                args,
                interrupt=interrupt,
                progress_token=progress_token,
                emit_progress=emit_progress,
            )
            finished_at = time.monotonic()
            with self._metrics_lock:
                self._recent_requests.append({
                    "tool": tool_name,
                    "pool": pool_name,
                    "queue_wait_ms": queue_wait_ms,
                    "duration_ms": max(0, int((finished_at - started_at) * 1000)),
                    "is_error": is_error,
                })
            return {
                "content": [{"type": "text", "text": text}],
                "isError": is_error,
            }
        finally:
            with self._metrics_lock:
                self._active_by_pool[pool_name] = max(0, self._active_by_pool.get(pool_name, 1) - 1)

    def shutdown(self) -> None:
        with self._requests_lock:
            for event in self._requests.values():
                event.set()
        self._wait_pool.shutdown(wait=False)
        self._dispatch.shutdown(wait=False)
        self._control.shutdown(wait=False)
        self.manager.shutdown_all()


class McpStdioServer:
    """零依赖 JSON-RPC 2.0 stdio MCP 服务端。"""

    def __init__(
        self,
        manager: DshSubagentManager,
        *,
        poll_cooldown_sec: float = MANAGE_POLL_COOLDOWN_SEC,
        progress_interval_sec: float = PROGRESS_INTERVAL_SEC,
        handler: McpProtocolHandler | None = None,
    ) -> None:
        self.manager = manager
        self.handler = handler or McpProtocolHandler(
            manager,
            poll_cooldown_sec=poll_cooldown_sec,
            progress_interval_sec=progress_interval_sec,
        )
        self._stdout_lock = threading.Lock()

    def _send(self, frame: dict[str, Any]) -> None:
        raw = (json.dumps(frame, ensure_ascii=False) + "\n").encode("utf-8")
        with self._stdout_lock:
            sys.stdout.buffer.write(raw)
            sys.stdout.buffer.flush()

    def _send_result(self, req_id: str | int, result: Any) -> None:
        self._send({"jsonrpc": "2.0", "id": req_id, "result": result})

    def _send_error(self, req_id: str | int, code: int, message: str) -> None:
        self._send({"jsonrpc": "2.0", "id": req_id, "error": {"code": code, "message": message}})

    def _send_progress(self, token: str | int, progress: int, message: str) -> None:
        self._send({
            "jsonrpc": "2.0",
            "method": "notifications/progress",
            "params": {
                "progressToken": token,
                "progress": progress,
                "message": message,
            },
        })

    def _handle_tools_call(
        self,
        req_id: str | int,
        params: dict[str, Any],
        pool_name: str,
        received_at: float,
        interrupt: threading.Event,
    ) -> None:
        try:
            result = self.handler.execute_tools_call(
                params,
                pool_name,
                received_at,
                interrupt,
                emit_progress=self._send_progress,
            )
        except McpParamError as exc:
            self.handler.unregister_request(req_id)
            if not interrupt.is_set():
                self._send_error(req_id, -32602, str(exc))
            return
        self.handler.unregister_request(req_id)
        if interrupt.is_set():
            return
        self._send_result(req_id, result)

    def serve_forever(self) -> int:
        try:
            while True:
                raw_line = sys.stdin.buffer.readline()
                if not raw_line:
                    break
                line = raw_line.decode("utf-8", errors="replace").strip()
                if not line:
                    continue
                try:
                    frame = json.loads(line)
                except json.JSONDecodeError as exc:
                    _log_diag(f"忽略非法 JSON 行: {exc}")
                    continue
                if not isinstance(frame, dict):
                    continue

                req_id = frame.get("id")
                method = frame.get("method")
                if req_id is None:
                    self.handler.handle_notification(frame)
                    continue
                if not isinstance(method, str):
                    self._send_error(req_id, -32600, "Invalid Request: missing method")
                    continue

                params = frame.get("params") if isinstance(frame.get("params"), dict) else {}
                if method == "initialize":
                    self._send_result(req_id, self.handler.handle_initialize(params))
                elif method == "ping":
                    self._send_result(req_id, {})
                elif method == "tools/list":
                    self._send_result(req_id, self.handler.handle_tools_list())
                elif method == "tools/call":
                    try:
                        tool_name, args = self.handler.validate_tool_call(
                            params.get("name"), params.get("arguments")
                        )
                    except McpParamError as exc:
                        self._send_error(req_id, -32602, str(exc))
                        continue
                    interrupt = self.handler.register_request(req_id)
                    if interrupt is None:
                        self._send_error(req_id, -32600, "Duplicate request id")
                        continue
                    pool_name, pool = self.handler.select_pool(tool_name, args)
                    pool.submit(
                        self._handle_tools_call,
                        req_id,
                        params,
                        pool_name,
                        time.monotonic(),
                        interrupt,
                    )
                else:
                    self._send_error(req_id, -32601, f"Method not found: {method}")
        finally:
            self.handler.shutdown()
        return 0


class _McpThreadingHTTPServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, server_address: tuple[str, int], handler_cls: type[BaseHTTPRequestHandler], mcp_http: McpHttpServer) -> None:
        self.mcp_http = mcp_http
        super().__init__(server_address, handler_cls)


class _McpHttpRequestHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server: _McpThreadingHTTPServer  # type: ignore[assignment]

    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
        return

    def _send_json(self, status: int, payload: Any, extra_headers: dict[str, str] | None = None) -> None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Connection", "close")
        if extra_headers:
            for k, v in extra_headers.items():
                self.send_header(k, v)
        self.end_headers()
        self.wfile.write(body)
        self.wfile.flush()

    def _send_empty(self, status: int, extra_headers: dict[str, str] | None = None) -> None:
        self.send_response(status)
        self.send_header("Content-Length", "0")
        self.send_header("Connection", "close")
        if extra_headers:
            for k, v in extra_headers.items():
                self.send_header(k, v)
        self.end_headers()

    def _check_auth(self) -> bool:
        expected = self.server.mcp_http.token
        auth = self.headers.get("Authorization", "")
        prefix = "Bearer "
        if not auth.startswith(prefix):
            return False
        provided = auth[len(prefix):].strip()
        return hmac.compare_digest(provided, expected)

    def _check_origin(self) -> bool:
        # why: 按 MCP Streamable HTTP 规范拒绝非本地回环 Origin，防止浏览器 DNS rebinding 攻击。
        origin = self.headers.get("Origin")
        if origin is None or origin.strip() == "":
            return True
        parsed = urlparse(origin.strip())
        if parsed.scheme not in ("http", "https"):
            return False
        return (parsed.hostname or "").lower() in ("127.0.0.1", "localhost", "::1")

    def _read_chunked_body(self, max_bytes: int) -> bytes:
        # why: 部分 HTTP 客户端/代理（如 Go/Node）发送大请求体时使用 Transfer-Encoding: chunked 且不带 Content-Length。
        chunks: list[bytes] = []
        total = 0
        while True:
            size_line = self.rfile.readline(65536)
            if not size_line:
                raise ValueError("Truncated chunked request body")
            size_token = size_line.split(b";", 1)[0].strip()
            try:
                size = int(size_token, 16)
            except ValueError as exc:
                raise ValueError("Invalid chunk size") from exc
            if size < 0:
                raise ValueError("Negative chunk size")
            if size == 0:
                while True:
                    trailer = self.rfile.readline(65536)
                    if not trailer or trailer in (b"\r\n", b"\n"):
                        break
                break
            total += size
            if total > max_bytes:
                raise OverflowError("Request body too large")
            data = self.rfile.read(size)
            if len(data) != size:
                raise ValueError("Truncated chunk data")
            crlf = self.rfile.read(2)
            if crlf != b"\r\n":
                raise ValueError("Malformed chunk terminator")
            chunks.append(data)
        return b"".join(chunks)

    def _path_only(self) -> str:
        return self.path.split("?", 1)[0]

    def do_GET(self) -> None:  # noqa: N802
        path = self._path_only()
        if path == "/health":
            self._send_json(
                200,
                {
                    "status": "ok",
                    "server": "dsh-subagent",
                    "transport": "http",
                    "pid": os.getpid(),
                    "write_lock": self.server.mcp_http.handler.manager.write_lock_status(),
                },
            )
            return
        if path == "/mcp":
            if not self._check_origin():
                self._send_json(403, {"error": "Forbidden: Origin must be a loopback origin."})
                return
            if not self._check_auth():
                self._send_json(
                    401,
                    {"error": "Unauthorized: valid Authorization: Bearer <token> header required."},
                    {"WWW-Authenticate": "Bearer"},
                )
                return
            self._send_empty(405, {"Allow": "POST, DELETE"})
            return
        self._send_json(404, {"error": f"Not found: {path}"})

    def do_DELETE(self) -> None:  # noqa: N802
        # why: MCP Streamable HTTP 2025-03-26+ 客户端结束会话时可能发送 DELETE /mcp；无状态服务返回 204。
        path = self._path_only()
        if path != "/mcp":
            self._send_json(404, {"error": f"Not found: {path}"})
            return
        if not self._check_origin():
            self._send_json(403, {"error": "Forbidden: Origin must be a loopback origin."})
            return
        if not self._check_auth():
            self._send_json(
                401,
                {"error": "Unauthorized: valid Authorization: Bearer <token> header required."},
                {"WWW-Authenticate": "Bearer"},
            )
            return
        self._send_empty(204)

    def do_POST(self) -> None:  # noqa: N802
        path = self._path_only()
        if path != "/mcp":
            self._send_json(404, {"error": f"Not found: {path}"})
            return
        if not self._check_origin():
            self._send_json(403, {"error": "Forbidden: Origin must be a loopback origin."})
            return
        if not self._check_auth():
            self._send_json(
                401,
                {"error": "Unauthorized: valid Authorization: Bearer <token> header required."},
                {"WWW-Authenticate": "Bearer"},
            )
            return

        max_body_bytes = 16 * 1024 * 1024
        transfer_encoding = self.headers.get("Transfer-Encoding", "").lower()
        if "chunked" in transfer_encoding:
            try:
                raw_body = self._read_chunked_body(max_body_bytes)
            except OverflowError:
                self._send_json(
                    413,
                    {"jsonrpc": "2.0", "id": None, "error": {"code": -32600, "message": "Request body too large"}},
                )
                return
            except ValueError as exc:
                self._send_json(
                    400,
                    {"jsonrpc": "2.0", "id": None, "error": {"code": -32600, "message": f"Invalid chunked body: {exc}"}},
                )
                return
        else:
            content_len_raw = self.headers.get("Content-Length")
            try:
                content_len = int(content_len_raw) if content_len_raw is not None else 0
            except ValueError:
                self._send_json(
                    400,
                    {"jsonrpc": "2.0", "id": None, "error": {"code": -32600, "message": "Invalid Content-Length"}},
                )
                return
            if content_len < 0 or content_len > max_body_bytes:
                self._send_json(
                    413,
                    {"jsonrpc": "2.0", "id": None, "error": {"code": -32600, "message": "Request body too large"}},
                )
                return
            raw_body = self.rfile.read(content_len) if content_len > 0 else b""
        try:
            frame = json.loads(raw_body.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            self._send_json(
                400,
                {"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": f"Parse error: {exc}"}},
            )
            return
        if not isinstance(frame, dict):
            self._send_json(
                400,
                {"jsonrpc": "2.0", "id": None, "error": {"code": -32600, "message": "Invalid Request: expected JSON object"}},
            )
            return

        handler = self.server.mcp_http.handler
        req_id = frame.get("id")
        method = frame.get("method")
        if req_id is None:
            handler.handle_notification(frame)
            self._send_empty(202)
            return
        if not isinstance(method, str):
            self._send_json(
                200,
                {"jsonrpc": "2.0", "id": req_id, "error": {"code": -32600, "message": "Invalid Request: missing method"}},
            )
            return

        params = frame.get("params") if isinstance(frame.get("params"), dict) else {}
        if method == "initialize":
            self._send_json(200, {"jsonrpc": "2.0", "id": req_id, "result": handler.handle_initialize(params)})
            return
        if method == "ping":
            self._send_json(200, {"jsonrpc": "2.0", "id": req_id, "result": {}})
            return
        if method == "tools/list":
            self._send_json(200, {"jsonrpc": "2.0", "id": req_id, "result": handler.handle_tools_list()})
            return
        if method != "tools/call":
            self._send_json(
                200,
                {"jsonrpc": "2.0", "id": req_id, "error": {"code": -32601, "message": f"Method not found: {method}"}},
            )
            return

        try:
            tool_name, args = handler.validate_tool_call(params.get("name"), params.get("arguments"))
        except McpParamError as exc:
            self._send_json(
                200,
                {"jsonrpc": "2.0", "id": req_id, "error": {"code": -32602, "message": str(exc)}},
            )
            return

        accept_header = self.headers.get("Accept", "").lower()
        accept_sse = "text/event-stream" in accept_header
        is_long = handler.is_long_running_call(tool_name, args)
        keepalive_sec = self.server.mcp_http.sse_keepalive_sec
        delay_sec = self.server.mcp_http.sse_delay_sec

        event_q: queue.Queue[tuple[str, Any]] = queue.Queue()
        # why: 对称注册在途请求，使 HTTP 模式下的 notifications/cancelled 能真正取消对应请求。
        interrupt = handler.register_request(req_id)
        if interrupt is None:
            self._send_json(
                200,
                {"jsonrpc": "2.0", "id": req_id, "error": {"code": -32600, "message": "Duplicate request id"}},
            )
            return
        received_at = time.monotonic()
        pool_name, pool = handler.select_pool(tool_name, args)

        def _emit_progress(token: str | int, progress: int, message: str) -> None:
            event_q.put((
                "progress",
                {
                    "jsonrpc": "2.0",
                    "method": "notifications/progress",
                    "params": {
                        "progressToken": token,
                        "progress": progress,
                        "message": message,
                    },
                },
            ))

        def _run_call() -> None:
            try:
                res = handler.execute_tools_call(
                    params,
                    pool_name,
                    received_at,
                    interrupt,
                    emit_progress=_emit_progress if accept_sse else None,
                )
                event_q.put(("done", {"jsonrpc": "2.0", "id": req_id, "result": res}))
            except McpParamError as exc:
                event_q.put(("done", {"jsonrpc": "2.0", "id": req_id, "error": {"code": -32602, "message": str(exc)}}))
            except Exception as exc:
                event_q.put(("done", {"jsonrpc": "2.0", "id": req_id, "error": {"code": -32603, "message": str(exc)}}))
            finally:
                handler.unregister_request(req_id)

        try:
            pool.submit(_run_call)
        except Exception:
            handler.unregister_request(req_id)
            raise

        if not accept_sse:
            while True:
                kind, payload = event_q.get()
                if kind == "done":
                    self._send_json(200, payload)
                    return

        buffered_progress: list[dict[str, Any]] = []
        if not is_long and delay_sec > 0:
            deadline = time.monotonic() + delay_sec
            while True:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    break
                try:
                    kind, payload = event_q.get(timeout=remaining)
                except queue.Empty:
                    break
                if kind == "progress":
                    buffered_progress.append(payload)
                    continue
                self._send_json(200, payload)
                return

        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream; charset=utf-8")
        self.send_header("Cache-Control", "no-cache")
        self.send_header("Connection", "close")
        self.send_header("X-Accel-Buffering", "no")
        self.end_headers()
        try:
            self.wfile.flush()
            for prog in buffered_progress:
                data = json.dumps(prog, ensure_ascii=False)
                self.wfile.write(f"event: message\ndata: {data}\n\n".encode("utf-8"))
                self.wfile.flush()
            while True:
                try:
                    kind, payload = event_q.get(timeout=keepalive_sec)
                except queue.Empty:
                    self.wfile.write(b": keep-alive\n\n")
                    self.wfile.flush()
                    continue
                data = json.dumps(payload, ensure_ascii=False)
                self.wfile.write(f"event: message\ndata: {data}\n\n".encode("utf-8"))
                self.wfile.flush()
                if kind == "done":
                    return
        except OSError:
            interrupt.set()
            handler.manager.notify_waiters()


def _write_endpoint_file(path: Path, payload: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    raw = (json.dumps(payload, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
    flags = os.O_WRONLY | os.O_CREAT | os.O_TRUNC
    fd = os.open(str(path), flags, 0o600)
    try:
        with os.fdopen(fd, "wb") as fp:
            fp.write(raw)
    except Exception:
        raise
    try:
        os.chmod(path, 0o600)
    except OSError:
        pass


class McpHttpServer:
    """零依赖本地 Streamable HTTP + SSE Keep-Alive MCP 服务端。"""

    def __init__(
        self,
        handler: McpProtocolHandler,
        *,
        host: str = DEFAULT_HTTP_HOST,
        port: int = 0,
        token: str | None = None,
        endpoint_file: str | Path | None = None,
        sse_keepalive_sec: float = DEFAULT_SSE_KEEPALIVE_SEC,
        sse_delay_sec: float = DEFAULT_SSE_DELAY_SEC,
    ) -> None:
        self.handler = handler
        self.handler.transport = "http"
        self.host = host
        self.token = token if token else secrets.token_urlsafe(32)
        self.endpoint_file = Path(endpoint_file) if endpoint_file else None
        self.sse_keepalive_sec = max(0.05, float(sse_keepalive_sec))
        self.sse_delay_sec = max(0.0, float(sse_delay_sec))
        self._httpd = _McpThreadingHTTPServer((host, int(port)), _McpHttpRequestHandler, self)
        self._closed = False
        self._wrote_endpoint = False

    @property
    def port(self) -> int:
        return int(self._httpd.server_address[1])

    @property
    def url(self) -> str:
        display_host = f"[{self.host}]" if ":" in self.host and not self.host.startswith("[") else self.host
        return f"http://{display_host}:{self.port}/mcp"

    def write_endpoint_file(self) -> None:
        if self.endpoint_file is None:
            return
        payload = {
            "url": self.url,
            "token": self.token,
            "pid": os.getpid(),
            "transport": "http",
        }
        _write_endpoint_file(self.endpoint_file, payload)
        self._wrote_endpoint = True

    def _remove_endpoint_file(self) -> None:
        if not self._wrote_endpoint or self.endpoint_file is None:
            return
        try:
            data = json.loads(self.endpoint_file.read_text(encoding="utf-8"))
            if isinstance(data, dict) and data.get("pid") == os.getpid():
                self.endpoint_file.unlink(missing_ok=True)
        except OSError:
            pass
        except json.JSONDecodeError:
            pass
        self._wrote_endpoint = False

    def serve_forever(self) -> int:
        self.write_endpoint_file()
        if self.endpoint_file is not None:
            _log_diag(f"HTTP MCP server listening on {self.url} (endpoint file: {self.endpoint_file})")
        else:
            _log_diag(
                f"HTTP MCP server listening on {self.url} "
                + json.dumps({"url": self.url, "token": self.token, "pid": os.getpid(), "transport": "http"})
            )
        try:
            self._httpd.serve_forever()
        except KeyboardInterrupt:
            pass
        finally:
            self.close()
        return 0

    def shutdown(self) -> None:
        if not self._closed:
            self._httpd.shutdown()

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        try:
            self._httpd.server_close()
        except OSError:
            pass
        self._remove_endpoint_file()
        self.handler.shutdown()


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description="DeepSeek Harness (dsh --profile sdk-preset) 原生 MCP 子代理服务端。",
    )
    parser.add_argument("--dsh-bin", default=None, help="显式指定 dsh 可执行文件（多用于测试）。")
    parser.add_argument(
        "--log-dir",
        default=str(DEFAULT_LOG_DIR),
        help="原始事件流与 stderr 日志存放目录。",
    )
    parser.add_argument(
        "--log-max-age-days",
        type=float,
        default=_env_float("DSH_LOG_MAX_AGE_DAYS", DEFAULT_LOG_MAX_AGE_DAYS),
        help="日志最大保留天数（默认 7，可通过 DSH_LOG_MAX_AGE_DAYS 覆盖；0 表示不限制）。",
    )
    parser.add_argument(
        "--log-max-mb",
        type=float,
        default=_env_float("DSH_LOG_MAX_MB", DEFAULT_LOG_MAX_MB),
        help="日志目录最大总容量 MB（默认 200，可通过 DSH_LOG_MAX_MB 覆盖；0 表示不限制）。",
    )
    parser.add_argument(
        "--log-max-files",
        type=int,
        default=_env_int("DSH_LOG_MAX_FILES", DEFAULT_LOG_MAX_FILES),
        help="日志/会话绑定最大保留文件数（默认 200，可通过 DSH_LOG_MAX_FILES 覆盖；0 表示不限制）。",
    )
    parser.add_argument(
        "--repo-root",
        default=str(REPO_ROOT),
        help="工作区根目录（默认自动定位仓库根）。",
    )
    parser.add_argument(
        "--idle-ttl",
        type=float,
        default=600.0,
        help="空闲温会话进程保留秒数（默认 600）。",
    )
    parser.add_argument(
        "--poll-cooldown",
        type=float,
        default=MANAGE_POLL_COOLDOWN_SEC,
        help="运行中任务重复调用 dsh_manage list/status 的冷却秒数（默认 120）。",
    )
    parser.add_argument(
        "--progress-interval",
        type=float,
        default=PROGRESS_INTERVAL_SEC,
        help="dsh_run/dsh_wait 推送 MCP notifications/progress 心跳的间隔秒数（默认 25）。",
    )
    parser.add_argument(
        "--transport",
        choices=["stdio", "http"],
        default="stdio",
        help="传输协议（默认 stdio；可选本地 Streamable HTTP + SSE）。",
    )
    parser.add_argument(
        "--host",
        default=DEFAULT_HTTP_HOST,
        help="HTTP 模式监听地址（默认 127.0.0.1）。",
    )
    parser.add_argument(
        "--port",
        type=int,
        default=0,
        help="HTTP 模式监听端口（默认 0，由操作系统自动分配）。",
    )
    parser.add_argument(
        "--token",
        default=None,
        help="HTTP 模式 Bearer Token；省略时自动通过 secrets 生成安全随机令牌。",
    )
    parser.add_argument(
        "--endpoint-file",
        default=None,
        help="HTTP 模式可选 endpoint JSON 文件路径（写入 url/token/pid/transport）。",
    )
    parser.add_argument(
        "--sse-keepalive-sec",
        type=float,
        default=DEFAULT_SSE_KEEPALIVE_SEC,
        help="HTTP SSE keep-alive 注释心跳间隔秒数（默认 15.0）。",
    )
    parser.add_argument(
        "--sse-delay-sec",
        type=float,
        default=DEFAULT_SSE_DELAY_SEC,
        help="非长耗时工具在客户端接受 SSE 时升级为流式响应前的等待秒数（默认 10.0）。",
    )
    parser.add_argument(
        "--no-companion",
        action="store_true",
        help="禁用单进程多会话 companion 模式，强制使用标准每会话独立 sdk-preset 子进程。",
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    manager = DshSubagentManager(
        repo_root=Path(args.repo_root),
        log_dir=Path(args.log_dir),
        dsh_bin=args.dsh_bin,
        idle_ttl=args.idle_ttl,
        use_companion=not args.no_companion,
        log_max_age_days=args.log_max_age_days,
        log_max_mb=args.log_max_mb,
        log_max_files=args.log_max_files,
    )

    shutdown_lock = threading.Lock()
    shutdown_done = False

    def _shutdown_all() -> None:
        nonlocal shutdown_done
        # why: 幂等保护，确保信号/finally/atexit 多路径退出时仅执行一次清理。
        with shutdown_lock:
            if shutdown_done:
                return
            shutdown_done = True
        manager.shutdown_all()
        _RUNTIME_TEMP.cleanup()

    atexit.register(_shutdown_all)

    handler = McpProtocolHandler(
        manager,
        poll_cooldown_sec=args.poll_cooldown,
        progress_interval_sec=args.progress_interval,
        transport=args.transport,
    )

    active_http: McpHttpServer | None = None

    def _on_signal(_signum: int, _frame: Any) -> None:
        # why: 不在信号处理器内直接争锁执行 _shutdown_all()，避免主线程持锁时自死锁；统一交由 finally/atexit 收尾。
        if active_http is not None:
            threading.Thread(target=active_http.shutdown, daemon=True).start()
            return
        raise SystemExit(0)

    for sig_name in ("SIGINT", "SIGTERM"):
        sig = getattr(signal, sig_name, None)
        if sig is not None:
            try:
                signal.signal(sig, _on_signal)
            except (ValueError, OSError):
                pass

    try:
        if args.transport == "http":
            active_http = McpHttpServer(
                handler,
                host=args.host,
                port=args.port,
                token=args.token,
                endpoint_file=args.endpoint_file,
                sse_keepalive_sec=args.sse_keepalive_sec,
                sse_delay_sec=args.sse_delay_sec,
            )
            return active_http.serve_forever()

        server = McpStdioServer(
            manager,
            poll_cooldown_sec=args.poll_cooldown,
            progress_interval_sec=args.progress_interval,
            handler=handler,
        )
        return server.serve_forever()
    finally:
        _shutdown_all()


if __name__ == "__main__":
    raise SystemExit(main())
