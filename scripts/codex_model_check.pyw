"""Codex 模型检查。通知及用量功能使用本机的 Codex App Server。
模型检测移植自 https://github.com/YueDongSun/codex_state_monitor
采用单次请求，等待读取完成事件，禁用重定向，不刷新登录，不开启轮询。
仅返回模型标识、推理档位及状态信息，不保留请求头或原始响应。
"""

import argparse
import json
import os
import queue
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from collections import Counter
from contextlib import contextmanager
from pathlib import Path

MODEL = "gpt-6.3-astra"
EFFORT = "xhigh"
PROMPT = "只回复 OK"
WINDOWS_APPS = (
    Path(os.environ.get("ProgramW6432") or os.environ.get("ProgramFiles", r"C:\Program Files"))
    / "WindowsApps"
)


def executable():
    # 只用已安装的 Windows Store 包，不在当前文件夹或下载目录中寻找程序。
    choices = []
    found = shutil.which("codex.exe")
    if found:
        choices.append(Path(found))
    if os.name == "nt":
        try:
            ps = Path(os.environ["SystemRoot"]) / "System32/WindowsPowerShell/v1.0/powershell.exe"
            cmd = (
                "[Console]::OutputEncoding=[Text.Encoding]::UTF8; "
                "Get-Process -Name ChatGPT -ErrorAction SilentlyContinue | "
                "Select-Object -First 1 -ExpandProperty Path; "
                "Get-AppxPackage -Name OpenAI.Codex -ErrorAction SilentlyContinue | "
                "Select-Object -ExpandProperty InstallLocation"
            )
            r = subprocess.run(
                [str(ps), "-NoProfile", "-NonInteractive", "-Command", cmd],
                stdout=subprocess.PIPE,
                stderr=subprocess.DEVNULL,
                creationflags=subprocess.CREATE_NO_WINDOW,
                timeout=8,
            )
            for line in r.stdout.decode("utf-8-sig", "replace").splitlines():
                if not line.strip():
                    continue
                p = Path(line.strip())
                choices.append(
                    (p.parent if p.suffix.lower() == ".exe" else p / "app") / "resources/codex.exe"
                )
        except (OSError, subprocess.SubprocessError):
            pass
    for p in choices:
        if (
            len(p.parents) >= 4
            and p.parent.name.lower() == "resources"
            and p.parent.parent.name.lower() == "app"
            and p.parents[2].name.lower().startswith("openai.codex_")
            and p.parents[2].name.lower().endswith("__2p2nqsd0c76g0")
            and p.parents[3] == WINDOWS_APPS
            and p.is_file()
        ):
            return p
    raise CheckError("找不到本机官方 Codex。请先打开 ChatGPT 桌面端再试。")


class CheckError(Exception):
    pass


def safe_model(value):
    return model_id(value) or "未提供"


class Signals:
    def __init__(self, emit):
        self.emit = emit
        self.tid = None
        self.turn = None
        self.done = None
        self.counts = Counter()
        self.ok = False
        self.warnings = set()

    def notice(self, method, params):
        if not self.tid or params.get("threadId") not in (None, self.tid):
            return
        if self.turn and params.get("turnId") not in (None, self.turn):
            return
        if method == "model/rerouted":
            self.counts["reroute"] += 1
            a, b = [safe_model(params.get(k)) for k in ("fromModel", "toModel")]
            self.emit("换模通知", a + " → " + b)
        elif method == "model/verification":
            self.counts["verify"] += 1
            self.emit("补充验证", "收到通知，请查看官方客户端提示")
        elif method == "model/safetyBuffering/updated":
            self.counts["buffer"] += 1
        elif method == "warning":
            msg = str(params.get("message", "")).lower()
            if any(
                t in msg
                for t in (
                    "account was flagged",
                    "account has been flagged",
                    "account is flagged",
                    "account has been restricted",
                    "account is restricted",
                    "账号已被标记",
                    "账户已被标记",
                )
            ):
                self.warnings.add("账号相关警告")
            elif "falling back to http" in msg or "websocket" in msg:
                self.warnings.add("连接提示")
            else:
                self.warnings.add("其他客户端警告")
        elif method == "error":
            self.counts["retry" if params.get("willRetry") else "errors"] += 1
        elif method == "item/completed":
            item = params.get("item") or {}
            if item.get("type") == "agentMessage":
                self.ok = item.get("text", "").strip() == "OK"
        elif method == "turn/completed":
            turn = params.get("turn") or {}
            if not self.turn or turn.get("id") == self.turn:
                self.done = turn.get("status") or "unknown"

    def finish(self):
        completed = self.done == "completed"
        if completed:
            self.emit("测试回复", "收到 OK" if self.ok else "已完成，未核对到单独的 OK")
        if self.warnings:
            self.emit("客户端提示", "、".join(sorted(self.warnings)))
        if self.counts["retry"]:
            self.emit("重试通知", str(self.counts["retry"]) + " 次，单独统计")
        if self.counts["buffer"]:
            self.emit("临时审核", "收到等待审核通知，不能据此推断账号受限")
        if not completed:
            raise CheckError("这次请求未完成。无法据此判断账号状态。")
        if not self.counts["reroute"]:
            self.emit("换模通知", "本次未收到")
        if not self.counts["verify"]:
            self.emit("补充验证", "本次未收到")
        if self.counts["reroute"] or self.counts["verify"] or "账号相关警告" in self.warnings:
            return "本次收到相关通知，请核对具体类型"
        return "本次未收到换模或补充验证通知"


@contextmanager
def server(directory):
    cmd = [str(executable()), "app-server", "--listen", "stdio://"]
    proc = subprocess.Popen(
        cmd,
        cwd=directory,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    incoming = queue.Queue()

    def read():
        try:
            for line in proc.stdout:
                try:
                    m = json.loads(line)
                    if isinstance(m, dict):
                        incoming.put(m)
                except (UnicodeError, ValueError):
                    continue
        finally:
            incoming.put(None)

    threading.Thread(target=read, daemon=True).start()

    def send(m):
        proc.stdin.write((json.dumps(m, ensure_ascii=False) + "\n").encode("utf-8"))
        proc.stdin.flush()

    def wait(ident, events, seconds):
        end = time.monotonic() + seconds
        while True:
            try:
                packet = incoming.get(timeout=max(0.0, end - time.monotonic()))
            except queue.Empty:
                raise CheckError("等待超时，未能完成检查。超时本身不能说明换模。")
            if packet is None:
                raise CheckError("本地 Codex 已断开，检查不完整。")
            if "method" in packet:
                if "id" in packet:
                    send(
                        {
                            "id": packet["id"],
                            "error": {
                                "code": -32601,
                                "message": "Unsupported by diagnostic client",
                            },
                        }
                    )
                else:
                    events.notice(packet["method"], packet.get("params") or {})
            elif ident is not None and packet.get("id") == ident:
                if packet.get("error"):
                    return None
                return packet.get("result") or {}
            if ident is None and events.done:
                return {}

    try:
        yield send, wait
    finally:
        try:
            proc.stdin.close()
        except OSError:
            pass
        try:
            proc.wait(timeout=3)
        except subprocess.TimeoutExpired:
            proc.terminate()
            proc.wait(timeout=4)


def check(live, emit, model=MODEL, effort=EFFORT):
    events = Signals(emit)
    with (
        tempfile.TemporaryDirectory(prefix="codex-notice-", ignore_cleanup_errors=True) as folder,
        server(folder) as (send, wait),
    ):

        def call(i, method, params, timeout=35):
            send({"id": i, "method": method, "params": params})
            return wait(i, events, timeout)

        if (
            call(1, "initialize", {"clientInfo": {"name": "codex_notice_check", "version": "1.0"}})
            is None
        ):
            raise CheckError("本机 Codex 不支持本次连接。")
        send({"method": "initialized", "params": {}})
        acct = call(2, "account/read", {"refreshToken": False})
        if ((acct or {}).get("account") or {}).get("type") != "chatgpt":
            raise CheckError("请先在官方 Codex 使用 ChatGPT 账号登录。")
        emit("登录方式", "ChatGPT 账号")
        quota = call(3, "account/rateLimits/read", None)
        allowed = (quota or {}).get("ordinaryUsageAllowed")
        emit("常规用量", {True: "允许使用", False: "当前不可用"}.get(allowed, "未提供"))
        limits = (
            ((quota or {}).get("rateLimitsByLimitId") or {}).get("codex")
            or (quota or {}).get("rateLimits")
            or {}
        )
        for key in ("primary", "secondary"):
            slot = limits.get(key) or {}
            if isinstance(slot.get("usedPercent"), (float, int)):
                name = {10080: "每周额度", 300: "五小时额度"}.get(
                    slot.get("windowDurationMins"), "用量窗口"
                )
                emit(name, "已用 " + str(slot["usedPercent"]) + "%")
        setup = call(4, "account/securitySetup/read", None)
        emit(
            "安全设置提醒",
            (
                "未能查询"
                if setup is None
                else ("有设置建议，请看官方客户端" if setup.get("notice") else "未返回设置提醒")
            ),
        )
        if not live:
            return "已查账号用量和设置提醒，未发送测试消息"
        if allowed is not True:
            raise CheckError("未确认常规用量可用，未发送测试消息。")
        start = call(
            5,
            "thread/start",
            {
                "cwd": folder,
                "ephemeral": True,
                "sandbox": "read-only",
                "model": model,
                "modelProvider": "openai",
                "approvalPolicy": "never",
                "developerInstructions": "This is a connection check. Do not use any tools. Respond with only OK.",
            },
        )
        if not start or start.get("model") != model or start.get("modelProvider") != "openai":
            raise CheckError("无法确认所选的官方模型，未发送测试消息。")
        events.tid = start["thread"]["id"]
        emit("请求模型", model + "  ·  " + EFFORT_LABELS[effort])
        emit("测试消息", "只回复 OK   ·   正在等待通知")
        ans = call(
            6,
            "turn/start",
            {
                "threadId": events.tid,
                "input": [{"type": "text", "text": PROMPT}],
                "model": model,
                "effort": effort,
            },
        )
        if ans is None:
            raise CheckError("测试未能启动，请检查客户端的模型可用性。")
        events.turn = ans["turn"]["id"]
        if not events.done:
            wait(None, events, 220)
        return events.finish()


# Codex State Monitor integration (MIT licence at end of file).
# Adapted from YueDongSun/codex_state_monitor, codex_state_monitor/probe.py.
# The request is sent once and the same response is read through its final event.
# The UI cannot supply a server, login path, prompt or raw headers.
ENDPOINT = "https://chatgpt.com/backend-api/codex/responses"
EFFORT_LABELS = {
    "none": "None",
    "minimal": "Minimal",
    "low": "Low",
    "medium": "Medium",
    "high": "High",
    "xhigh": "Extra High",
    "max": "Max",
    "ultra": "Ultra",
    "persistent": "Persistent",
}
MISSING = "未返回"


def codex_home():
    return Path(os.environ.get("CODEX_HOME") or Path.home() / ".codex")


def model_id(value):
    if isinstance(value, str) and re.fullmatch(
        r"(?:gpt-|o[0-9]|codex-)[A-Za-z0-9._-]{1,64}", value
    ):
        return value
    return ""


def pick_settings():
    """Load only the user defaults and visible local model options, never a conversation."""
    catalog = {}
    home = codex_home()
    try:
        cache = json.loads((home / "models_cache.json").read_bytes())
        for m in cache["models"]:
            name = model_id(m.get("slug"))
            if not name or m.get("visibility") != "list":
                continue
            levels = [
                s["effort"]
                for s in m.get("supported_reasoning_levels", [])
                if s.get("effort") in EFFORT_LABELS
            ]
            if levels:
                d = m.get("default_reasoning_level")
                catalog[name] = (levels, d if d in levels else levels[0])
    except (OSError, TypeError, ValueError, KeyError, AttributeError):
        pass
    cfg = {}
    try:
        import tomllib

        doc = tomllib.loads((home / "config.toml").read_text(encoding="utf-8-sig"))
        cfg.update(doc)
        profile = doc.get("profiles", {}).get(doc.get("profile"), {})
        if isinstance(profile, dict):
            cfg.update(profile)
    except (ImportError, ValueError, OSError, TypeError, AttributeError):
        pass
    chosen = model_id(cfg.get("model"))
    model = chosen or (MODEL if MODEL in catalog or not catalog else next(iter(catalog)))
    effort = cfg.get("model_reasoning_effort")
    if model not in catalog:
        catalog[model] = (["low", "medium", "high", "xhigh"], EFFORT)
    levels, default = catalog[model]
    if not isinstance(effort, str) or effort not in EFFORT_LABELS:
        effort = default
    if effort not in levels:
        levels.append(effort)
    origin = "本机默认" if chosen and cfg.get("model_reasoning_effort") == effort else "预设值"
    return catalog, model, effort, origin


def extract_event(obj):
    if not isinstance(obj, dict):
        return ("", "")
    reasoning = obj.get("reasoning")
    e = reasoning.get("effort") if isinstance(reasoning, dict) else None
    return model_id(obj.get("model")), e if isinstance(e, str) and e in EFFORT_LABELS else ""


def capture_stream(lines, result):
    """Consume SSE frames (including split data fields), discarding text and identifiers."""
    pending, count = [], 0

    def process():
        if not pending:
            return False
        payload = b"\n".join(pending)
        pending.clear()
        if payload.strip() == b"[DONE]":
            return True
        try:
            obj = json.loads(payload)
        except (ValueError, UnicodeError):
            return False
        if not isinstance(obj, dict):
            return False
        event = obj.get("type")
        if event in ("response.created", "response.completed"):
            fields = extract_event(obj.get("response") or obj)
            result["start" if event == "response.created" else "end"] = fields
            return event == "response.completed"
        if event in ("response.failed", "response.incomplete", "error", "response.cancelled"):
            result["problem"] = "服务端报告请求未完成，无法确认最终结果。"
            return True
        return False

    for line in lines:
        count += len(line) + 1
        if count > 512 * 1024:
            result["problem"] = "响应超过读取上限，无法核对完整结果。"
            return
        if not line:
            if process():
                return
        elif line.startswith(b"data:"):
            pending.append(line[5:].lstrip())
    process()
    if not result.get("problem") and "end" not in result:
        result["problem"] = "没有收到完成事件，可能是连接中断。"


def explain_http(code):
    if code in (401, 403):
        return "请求未获授权。请确认桌面端已登录，且所选模型可用。"
    if code == 429:
        return "请求频率或用量受限。请查看用量，稍后再试。"
    if code in (400, 404, 422):
        return "请求未被接受。请检查可用模型、推理档位或接口版本。"
    if 300 <= code < 400:
        return "服务要求重定向，已停止发送。"
    return "服务暂时无法响应，请稍后再试。"


def tls_kind(exc):
    """Detect a disconnect before HTTPS has sent a request, without logging exceptions."""
    import ssl
    import traceback

    current = exc
    for _ in range(8):
        if isinstance(current, ssl.SSLCertVerificationError):
            return "certificate"
        if isinstance(current, ssl.SSLEOFError) and current.__traceback__:
            if any(
                f.f_code.co_name == "do_handshake" and f.f_globals.get("__name__") == "ssl"
                for f, _ in traceback.walk_tb(current.__traceback__)
            ):
                return "pre_send_eof"
        current = current.__context__
        if current is None:
            break
    return "other"


def probe_model(model, effort):
    """One fixed, minimal Codex State Monitor diagnostic, with no token refresh or writes."""
    import uuid

    result = {}
    if not model_id(model) or effort not in EFFORT_LABELS:
        return {"problem": "模型名或推理档位无效。"}
    try:
        import requests
    except ImportError:
        return {"problem": "当前 Python 缺少 requests 组件，未发送测试。"}
    try:
        with (codex_home() / "auth.json").open(encoding="utf-8-sig") as f:
            tokens = json.load(f)["tokens"]
        bearer_token, account_id = tokens["access_token"], tokens["account_id"]
        if not all(
            isinstance(value, str) and value.strip() for value in (bearer_token, account_id)
        ):
            raise ValueError()
    except (ValueError, KeyError, TypeError, OSError):
        return {"problem": "本机没有可读取的 Codex 登录信息。请先用 ChatGPT 登录。"}
    headers = {
        "authorization": f"Bearer {bearer_token}",
        "chatgpt-account-id": account_id,
        "openai-beta": "responses=experimental",
        "originator": "codex_cli_rs",
        "session_id": str(uuid.uuid4()),
        "accept": "text/event-stream",
        "content-type": "application/json",
        "user-agent": "codex_cli_rs/0.155.1 (Windows 11; x86_64) windows",
    }
    body = {
        "model": model,
        "instructions": "You are a helpful assistant.",
        "input": [
            {
                "type": "message",
                "role": "user",
                "content": [{"type": "input_text", "text": "Reply with exactly: OK"}],
            }
        ],
        "tools": [],
        "tool_choice": "auto",
        "parallel_tool_calls": False,
        "reasoning": {"effort": effort, "summary": "auto"},
        "store": False,
        "stream": True,
        "include": [],
        "prompt_cache_key": str(uuid.uuid4()),
    }
    try:
        with requests.Session() as session:
            # Keep the Windows proxy settings, but don't take auth from netrc.
            session.trust_env = False
            session.proxies = requests.utils.get_environ_proxies(ENDPOINT)
            # A retry is allowed only for an EOF inside the initial TLS handshake.
            # Never resubmit after sending the HTTPS request, even on a read timeout.
            for attempt in range(2):
                try:
                    remote = session.post(
                        ENDPOINT,
                        headers=headers,
                        json=body,
                        stream=True,
                        allow_redirects=False,
                        verify=True,
                        timeout=(13, 45),
                    )
                    break
                except requests.exceptions.SSLError as exc:
                    if attempt or tls_kind(exc) != "pre_send_eof":
                        raise
                    result["reconnected"] = True
                    time.sleep(1.0)
            with remote as response:
                result["http"] = response.status_code
                if response.status_code != 200:
                    result["problem"] = explain_http(response.status_code)
                else:
                    capture_stream(response.iter_lines(chunk_size=1024), result)
    except requests.exceptions.SSLError as exc:
        result["problem"] = {
            "certificate": "无法验证服务器证书，已停止检测。",
            "pre_send_eof": "TLS 握手时连接被关闭，未发出模型请求。请检查网络或代理。",
            "other": "安全连接异常，无法核对结果。请检查网络或代理。",
        }[tls_kind(exc)]
    except requests.exceptions.ProxyError:
        result["problem"] = "代理连接失败。请检查本机代理是否可用。"
    except requests.exceptions.Timeout:
        result["problem"] = "连接或读取超时，无法判断是否换模。"
    except (requests.RequestException, OSError, ValueError):
        result["problem"] = "请求失败或连接中断，无法确认最终结果。"
    return result


def single_probe(model, effort):
    # Isolated child with a hard wall-clock limit. Never pass credentials in arguments.
    binary = Path(sys.executable)
    if binary.name.lower() == "pythonw.exe":
        binary = binary.with_name("python.exe")
    try:
        child = subprocess.run(
            [
                str(binary),
                "-I",
                "-B",
                "-X",
                "utf8",
                str(Path(__file__).resolve()),
                "--probe-worker",
                model,
                effort,
            ],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            timeout=80,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        if child.returncode == 0:
            data = json.loads(child.stdout)
            if isinstance(data, dict):
                return data
    except subprocess.TimeoutExpired:
        return {"problem": "检测超时，无法确认最终结果。"}
    except (ValueError, OSError):
        pass
    return {"problem": "检测未完成，请检查 Python 和 requests 是否可用。"}


def comparison(model, effort, result):
    """Reserve a match for two completed, explicitly matching pairs of fields."""
    first = result.get("start") or ("", "")
    last = result.get("end") or ("", "")
    if result.get("problem") or result.get("http") != 200 or "end" not in result:
        return "warn", "本次检测未完成", result.get("problem") or "没有足够的返回信息。"
    differences = []
    if any(v and v != model for v in (first[0], last[0])):
        differences.append("模型标识")
    if any(v and v != effort for v in (first[1], last[1])):
        differences.append("推理档位")
    if differences:
        return (
            "diff",
            "、".join(differences) + "有差异",
            "请核对下表。别名或版本后缀也会导致标识不同。",
        )
    if not all([*first, *last]):
        return "warn", "返回信息不完整", "部分字段未返回，仅展示本次可核对的内容。"
    return "match", "模型与推理档位一致", "开始和完成时的返回值均与这次请求相同。"


def window():
    import tkinter as tk
    from tkinter import messagebox, ttk

    root = tk.Tk()
    root.title("Codex 模型检查")
    bg, ink, muted, green, line = "#F3F6F8", "#122D3B", "#506473", "#006A60", "#DEE6EB"
    white = "#FFFFFF"
    font = "Microsoft YaHei UI"
    root.configure(bg=bg)
    root.option_add("*Font", (font, 10))
    root.option_add("*TCombobox*Listbox.font", (font, 10))
    root.minsize(690, 595)
    scale = max(1.0, root.winfo_fpixels("1i") / 96)
    style = ttk.Style(root)
    style.theme_use("clam")
    style.configure(
        "TCombobox",
        bordercolor="#CBD7DE",
        lightcolor=white,
        darkcolor=white,
        arrowcolor=muted,
        arrowsize=14,
        padding=(9, 7),
        relief="flat",
    )
    style.map(
        "TCombobox",
        fieldbackground=[("readonly", white)],
        foreground=[("readonly", ink)],
        selectbackground=[("readonly", white)],
        selectforeground=[("readonly", ink)],
        bordercolor=[("focus", green)],
    )
    style.configure(
        "Thin.Horizontal.TProgressbar",
        troughcolor=line,
        background=green,
        borderwidth=0,
        thickness=3,
        lightcolor=green,
        darkcolor=green,
    )

    def frame(parent, color=None, **kw):
        return tk.Frame(parent, bg=color or parent.cget("bg"), **kw)

    def title(parent, text, size=10, color=ink, bold=False, **kw):
        return tk.Label(
            parent,
            text=text,
            bg=parent.cget("bg"),
            fg=color,
            justify="left",
            font=(font, size, "bold" if bold else "normal"),
            anchor="w",
            padx=0,
            pady=0,
            **kw,
        )

    def btn(parent, text, action, primary=False):
        base = green if primary else "#E4EDF1"
        hover = "#00564F" if primary else "#D7E4EB"
        b = tk.Button(
            parent,
            text=text,
            command=action,
            relief="flat",
            borderwidth=0,
            bg=base,
            activebackground=hover,
            fg=white if primary else ink,
            activeforeground=white if primary else ink,
            disabledforeground="#95A9AC",
            cursor="hand2",
            font=(font, 10, "bold" if primary else "normal"),
            padx=19 if primary else 13,
            pady=9 if primary else 7,
        )
        b.bind("<Enter>", lambda e: b.configure(bg=hover))
        b.bind("<Leave>", lambda e: b.configure(bg=base))
        return b

    def panel(parent):
        return frame(parent, white, highlightthickness=1, highlightbackground=line)

    shell = frame(root, padx=24, pady=19)
    shell.pack(fill="both", expand=True)
    header = frame(shell)
    header.pack(fill="x", pady=(0, 15))
    title(header, "Codex 模型检查", 17, ink, True).pack(side="left")
    notices = btn(header, "检查换模通知", lambda: begin("notice"))
    notices.pack(side="right")
    usage = btn(header, "用量与设置", lambda: begin("usage"))
    usage.pack(side="right", padx=9)

    box = panel(shell)
    box.pack(fill="x")
    form = frame(box, padx=18, pady=14)
    form.pack(fill="x")
    form.grid_columnconfigure(0, weight=3)
    form.grid_columnconfigure(1, weight=1)
    catalog, default_model, default_effort, origin = pick_settings()
    title(form, "请求模型", 9, muted).grid(row=0, column=0, sticky="w", pady=(0, 5))
    title(form, "推理档位", 9, muted).grid(row=0, column=1, sticky="w", pady=(0, 5))
    models = ttk.Combobox(form, state="readonly", font=(font, 10), width=26, values=tuple(catalog))
    models.set(default_model)
    models.grid(row=1, column=0, sticky="ew", padx=(0, 15))
    levels = ttk.Combobox(form, state="readonly", font=(font, 10), width=13)
    levels.grid(row=1, column=1, sticky="ew", padx=(0, 15))
    detect = btn(form, "一键检测模型", lambda: begin("model"), True)
    detect.grid(row=1, column=2, sticky="nsew")
    hint = title(form, "", 9, muted)
    hint.grid(row=2, column=0, columnspan=3, sticky="w", pady=(10, 0))

    def picked():
        return models.get(), next(e for e, v in EFFORT_LABELS.items() if v == levels.get())

    def configure_efforts(initial=None):
        model = models.get()
        choices, default = catalog[model]
        levels.configure(values=[EFFORT_LABELS[e] for e in choices])
        levels.set(
            EFFORT_LABELS[initial or (default_effort if model == default_model else default)]
        )

    configure_efforts(default_effort)
    track = frame(shell, height=4)
    track.pack(fill="x", pady=(6, 6))
    progress = ttk.Progressbar(track, mode="indeterminate", style="Thin.Horizontal.TProgressbar")

    card = panel(shell)
    card.pack(fill="both", expand=True)
    top = frame(card, padx=18, pady=14)
    top.pack(fill="x")
    badge = title(top, "", 9, green, True)
    badge.configure(padx=10, pady=4)
    badge.pack(side="left", anchor="n", padx=(0, 12), pady=(1, 0))
    heading = frame(top)
    heading.pack(side="left", fill="x", expand=True)
    headline = title(heading, "", 12, ink, True)
    headline.pack(fill="x")
    subtitle = title(heading, "", 9, muted)
    subtitle.pack(fill="x", pady=(4, 0))
    heading.bind("<Configure>", lambda e: subtitle.configure(wraplength=max(240, e.width - 5)))
    content = frame(card, padx=18)
    content.pack(fill="both", expand=True)
    table = frame(content)
    table.pack(fill="x", expand=False)
    table.grid_columnconfigure(0, weight=1, minsize=135)
    table.grid_columnconfigure(1, weight=3, minsize=225)
    table.grid_columnconfigure(2, weight=1, minsize=134)
    cells = []
    for r, caption in enumerate(["阶段", "请求", "服务端 · 开始", "服务端 · 完成"]):
        labels = []
        for col, value in enumerate(
            [caption, "模型标识" if not r else "—", "推理档位" if not r else "—"]
        ):
            el = title(
                table, value, 9 if r == 0 or col == 0 else 10, muted if not r or col == 0 else ink
            )
            el.configure(bg=("#EFF4F7" if r == 0 else white), padx=12, pady=7 if r == 0 else 10)
            if r and col:
                el.configure(font=("Consolas", 11, "bold" if r == 3 else "normal"))
            el.grid(row=r * 2, column=col, sticky="nsew")
            labels.append(el)
        frame(table, line, height=1).grid(row=r * 2 + 1, column=0, columnspan=3, sticky="ew")
        cells.append(labels)
    for c in (1, 2):
        cells[0][c].bind(
            "<Configure>",
            lambda event, i=c: [
                row[i].configure(wraplength=max(105, event.width - 24)) for row in cells[1:]
            ],
        )
    details = frame(content)
    log = tk.Text(
        details,
        width=55,
        height=8,
        relief="flat",
        wrap="char",
        font=(font, 10),
        state="disabled",
        fg=ink,
        bg="#F6F9FA",
        padx=12,
        pady=9,
        spacing3=5,
    )
    scroll = ttk.Scrollbar(details, command=log.yview)
    log.configure(yscrollcommand=scroll.set)
    scroll.pack(fill="y", side="right")
    log.pack(fill="both", expand=True)
    log.tag_configure("key", foreground=green, font=(font, 10, "bold"))
    bottom = frame(card, padx=18, pady=11)
    bottom.pack(fill="x", side="bottom")
    meta = title(bottom, "", 9, muted)
    meta.pack(side="left")
    report_text = ""

    def copy_report():
        if not report_text:
            return
        root.clipboard_clear()
        root.clipboard_append(report_text)
        copy_btn.configure(text="已复制")
        root.after(1700, lambda: copy_btn.configure(text="复制结果"))

    copy_btn = btn(bottom, "复制结果", copy_report)
    copy_btn.pack(side="right")
    back = btn(bottom, "返回模型对比", lambda: show_last())
    foot = frame(shell)
    foot.pack(fill="x", pady=(12, 0))
    title(
        foot, "Codex State Monitor  ·  仅核对本次请求的服务端标识，无法查看后台账号标记。", 9, muted
    ).pack(anchor="w")
    title(
        foot, "使用本机 Codex 登录信息，直接请求 ChatGPT。工具不保存凭据或检测结果。", 9, muted
    ).pack(anchor="w", pady=(3, 0))

    palettes = {
        "ready": ("待检测", "#EAF1F7", "#405F72"),
        "running": ("检测中", "#E5F1FF", "#1F588D"),
        "match": ("一致", "#DBF4E9", "#006850"),
        "warn": ("待核实", "#FFF0CC", "#8C5405"),
        "diff": ("有差异", "#FFE6DF", "#9E3824"),
        "done": ("已完成", "#DFF3EE", green),
    }

    def announce(kind, head, note):
        label, background, fg = palettes[kind]
        badge.configure(text=label, bg=background, fg=fg)
        headline.configure(text=head)
        subtitle.configure(text=note)

    def draw(model, effort, result):
        details.pack_forget()
        back.pack_forget()
        table.pack(fill="x")
        rows = [(model, effort)]
        for stage in ("start", "end"):
            rows.append(result.get(stage) or (("", "") if stage in result else ("—", "—")))
        for i, values in enumerate(rows, 1):
            for j, value in enumerate(values, 1):
                diff = i > 1 and value not in ("", "—", rows[0][j - 1])
                cells[i][j].configure(
                    text=value or MISSING,
                    fg=("#A63825" if diff else muted if value in ("", "—") else ink),
                    bg=("#FFF1EC" if diff else white),
                )
        return rows

    active = False
    last = None
    q = queue.Queue()
    actions = (detect, usage, notices)

    def show_last():
        nonlocal report_text
        model, effort = picked()
        source = origin if (model, effort) == (default_model, default_effort) else "本次选择"
        hint.configure(
            text=source
            + "   ·   每次只发一条「回复 OK」的测试消息，使用少量额度，不更改 Codex 设置。"
        )
        if last and last[:2] == (model, effort):
            _, _, result, text = last
            rows = draw(model, effort, result)
            state, head, note = comparison(model, effort, result)
            announce(state, head, note)
            meta.configure(text=text)
            report_text = "\n".join(
                ["Codex State Monitor", text, head, note]
                + [
                    f"{name}    {pair[0] or MISSING}    {pair[1] or MISSING}"
                    for name, pair in zip(("请求", "response.created", "response.completed"), rows)
                ]
            )
        else:
            draw(model, effort, {})
            announce(
                "ready",
                "点击「一键检测模型」开始",
                "将对照同一条请求开始与完成时返回的模型和推理档位。",
            )
            meta.configure(text="尚未发送测试请求")
            report_text = ""
        copy_btn.configure(state="normal" if report_text else "disabled")

    def setting_changed(e):
        if e.widget is models:
            configure_efforts()
        show_last()

    models.bind("<<ComboboxSelected>>", setting_changed)
    levels.bind("<<ComboboxSelected>>", setting_changed)

    def begin(mode):
        nonlocal active, report_text, last
        if active:
            return
        m, e = picked()
        if mode == "notice" and not messagebox.askokcancel(
            "检查换模通知",
            "将通过官方 Codex 新建临时会话，另发一条「只回复 OK」。\n"
            + m
            + "  ·  "
            + EFFORT_LABELS[e]
            + "\n这项检查会使用少量额度。",
            parent=root,
        ):
            return
        active = True
        report_text = ""
        for action in (*actions, copy_btn):
            action.configure(state="disabled")
        for box in (models, levels):
            box.configure(state="disabled")
        t = time.monotonic()
        stamp = time.strftime("%Y-%m-%d  %H:%M:%S")
        meta.configure(text=stamp)
        back.pack_forget()
        copy_btn.configure(text="复制结果")
        progress.place(x=0, y=0, relwidth=1, relheight=1)
        progress.start(11)
        if mode == "model":
            last = None
            draw(m, e, {})
            announce("running", "正在核对服务端返回值", "只发送一次请求，正在等待完成事件…")
        else:
            table.pack_forget()
            details.pack(fill="both", expand=True)
            log.configure(state="normal")
            log.delete("1.0", "end")
            log.configure(state="disabled")
            announce(
                "running",
                "正在连接官方 Codex",
                "查询用量和安全设置提醒…" if mode == "usage" else "正在准备临时会话…",
            )
        entries = []

        def run():
            try:
                if mode == "model":
                    data = single_probe(m, e)
                    q.put(("model", data))
                else:
                    text = check(mode == "notice", lambda k, v: q.put(("row", (k, v))), m, e)
                    q.put(("done", text))
            except Exception as exc:
                explanation = (
                    str(exc)
                    if isinstance(exc, CheckError)
                    else "检查未完成，请确认网络和客户端状态。"
                )
                q.put(
                    ("model", {"problem": explanation})
                    if mode == "model"
                    else ("warn", explanation)
                )

        def tick():
            nonlocal active, last, report_text
            while True:
                try:
                    kind, v = q.get_nowait()
                except queue.Empty:
                    meta.configure(text=stamp + "   ·   %.0f 秒" % (time.monotonic() - t))
                    root.after(125, tick)
                    return
                if kind == "row":
                    key, val = v
                    entries.append(key + "    " + val)
                    log.configure(state="normal")
                    log.insert("end", key + "    ", "key")
                    log.insert("end", val + "\n")
                    log.see("end")
                    log.configure(state="disabled")
                    if key == "测试消息":
                        announce("running", "正在等待通知", "本次只检查临时会话中收到的官方通知。")
                    continue
                elapsed = stamp + "   ·   %.1f 秒" % (time.monotonic() - t)
                if kind == "model":
                    if v.get("http"):
                        elapsed += "   ·   HTTP " + str(v["http"])
                    if v.get("reconnected"):
                        elapsed += "   ·   重试连接 1 次"
                    last = (m, e, v, elapsed)
                    show_last()
                else:
                    announce(kind, "用量与设置" if mode == "usage" else "换模通知检查", v)
                    back.pack(side="right", padx=(0, 10))
                    meta.configure(text=elapsed)
                    report_text = "\n".join([elapsed, v] + entries)
                    copy_btn.configure(state="normal")
                for button in actions:
                    button.configure(state="normal")
                for box in (models, levels):
                    box.configure(state="readonly")
                progress.stop()
                progress.place_forget()
                active = False
                return

        threading.Thread(target=run, daemon=True).start()
        root.after(125, tick)

    def close():
        if active:
            messagebox.showinfo("正在检查", "请稍等，当前检查结束后即可关闭。", parent=root)
        else:
            root.destroy()

    root.protocol("WM_DELETE_WINDOW", close)
    show_last()
    root.update_idletasks()
    width = max(root.winfo_reqwidth(), int(740 * scale))
    height = max(root.winfo_reqheight(), int(585 * scale))
    root.geometry(
        f"{min(width, root.winfo_screenwidth() - 20)}x{min(height, root.winfo_screenheight() - 66)}"
    )
    return root


def cli(argv):
    """The CLI and the Windows UI use the same request and comparison functions."""
    parser = argparse.ArgumentParser(
        description="核对一次独立请求的模型标识和推理档位。无参数打开窗口。"
    )
    parser.add_argument(
        "--console", action="store_true", help="只查用量与安全设置，或结合其他选项运行"
    )
    modes = parser.add_mutually_exclusive_group()
    modes.add_argument("--local", action="store_true", help="只读模型与推理档位默认值，不联网")
    modes.add_argument("--model", action="store_true", help="发送一次模型检测请求")
    modes.add_argument("--once", action="store_true", help="通过临时会话检查换模与补充验证通知")
    parser.add_argument("--target", metavar="MODEL", help="仅对本次测试指定模型")
    parser.add_argument("--effort", choices=tuple(EFFORT_LABELS), help="仅对本次测试指定推理档位")
    args = parser.parse_args(argv)
    if (args.target or args.effort) and not (args.once or args.model):
        parser.error("--target 和 --effort 仅适用于 --model 或 --once。")
    if not argv:
        window().mainloop()
        return 0
    catalog, default, chosen_effort, source = pick_settings()
    model = args.target or default
    if model not in catalog:
        parser.error("模型不在本机可选列表中。用 --local 查看可选值。")
    levels, recommended = catalog[model]
    effort = args.effort or (chosen_effort if model == default else recommended)
    if effort not in levels:
        parser.error("该模型不支持选定的档位。用 --local 查看可选值。")
    if args.local:
        data = {
            "model": model,
            "effort": effort,
            "source": source,
            "options": {k: v[0] for k, v in catalog.items()},
        }
        print(json.dumps(data, ensure_ascii=False))
        return 0
    if args.model:
        result = single_probe(model, effort)
        state, title, detail = comparison(model, effort, result)
        print(
            json.dumps(
                {
                    "model": model,
                    "effort": effort,
                    "returned": result,
                    "summary": [state, title, detail],
                },
                ensure_ascii=False,
            )
        )
        return {"match": 0, "diff": 1, "warn": 2}[state]
    try:
        text = check(args.once, lambda k, v: print(k, v, flush=True), model, effort)
    except CheckError as exc:
        print(str(exc))
        return 2
    except Exception:
        print("检查未完成，请核对客户端版本和连接。")
        return 2
    print(text)
    return 0


if __name__ == "__main__":
    if len(sys.argv) == 4 and sys.argv[1] == "--probe-worker":
        try:
            payload = probe_model(sys.argv[2], sys.argv[3])
        except Exception:
            payload = {"problem": "未能读取本次响应。请检查网络和客户端版本。"}
        print(json.dumps(payload, ensure_ascii=True))
    else:
        sys.exit(cli(sys.argv[1:]))


# Source of adapted probe: https://github.com/YueDongSun/codex_state_monitor
# MIT License
#
# Copyright (c) 2026 YueDongSun
#
# Permission is hereby granted, free of charge, to any person obtaining a copy
# of this software and associated documentation files (the "Software"), to deal
# in the Software without restriction, including without limitation the rights
# to use, copy, modify, merge, publish, distribute, sublicense, and/or sell
# copies of the Software, and to permit persons to whom the Software is
# furnished to do so, subject to the following conditions:
#
# The above copyright notice and this permission notice shall be included in all
# copies or substantial portions of the Software.
#
# THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR
# IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY,
# FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE
# AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER
# LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM,
# OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN THE
# SOFTWARE.
