# -*- coding: utf-8 -*-
"""运行日志收集与「发给开发者」的诊断包导出。

- 内存环形缓冲（默认 3000 行）：WebUI 随时看最近日志
- 轮转文件（LOG_FILE，1MB × 3）：跨重启可查
- 同时接管 print() 输出（stdout Tee），数据包里有完整启动/运行过程
- 导出 zip：日志 + 脱敏配置 + 环境信息 + 任务摘要，敏感值统一打码
"""

import collections
import io
import json
import logging
import os
import platform
import re
import sys
import threading
import time
import zipfile
from logging.handlers import RotatingFileHandler

MAX_LINES = 3000
_buffer = collections.deque(maxlen=MAX_LINES)
_lock = threading.Lock()
LOG_FILE = None
_configured = False
_stdout_orig = None


class _RingHandler(logging.Handler):
    def emit(self, record):
        try:
            msg = self.format(record)
        except Exception:
            msg = str(record.getMessage())
        with _lock:
            _buffer.append(msg)


class _Tee:
    """把 print() 输出同时写进原 stdout 与日志环形缓冲。"""

    def __init__(self, stream):
        self._stream = stream
        self._pending = ""

    def write(self, data):
        try:
            self._stream.write(data)
        except Exception:
            pass
        try:
            self._pending += str(data)
            while "\n" in self._pending:
                line, self._pending = self._pending.split("\n", 1)
                with _lock:
                    _buffer.append(line)
        except Exception:
            pass
        return len(data)

    def flush(self):
        try:
            self._stream.flush()
        except Exception:
            pass

    def __getattr__(self, name):
        return getattr(self._stream, name)


def setup(log_file=None, level=None):
    """挂上环形缓冲与轮转文件日志；可重复调用。"""
    global LOG_FILE, _configured, _stdout_orig
    if _configured:
        return LOG_FILE
    root = logging.getLogger()
    fmt = logging.Formatter("[%(asctime)s][%(levelname)s] %(message)s", datefmt="%m-%d %H:%M:%S")

    ring = _RingHandler()
    ring.setFormatter(fmt)
    root.addHandler(ring)

    if level is not None:
        root.setLevel(level)

    if log_file:
        try:
            os.makedirs(os.path.dirname(os.path.abspath(log_file)) or ".", exist_ok=True)
            fh = RotatingFileHandler(log_file, maxBytes=1_000_000, backupCount=3, encoding="utf-8")
            fh.setFormatter(fmt)
            root.addHandler(fh)
            LOG_FILE = log_file
        except Exception as e:  # noqa: BLE001
            print(f"运行日志文件不可写，仅保留内存日志: {e}")

    if not isinstance(sys.stdout, _Tee):
        _stdout_orig = sys.stdout
        sys.stdout = _Tee(sys.stdout)

    _configured = True
    return LOG_FILE


def size():
    with _lock:
        return len(_buffer)


def recent(lines=300):
    try:
        n = int(lines)
    except Exception:
        n = 300
    n = max(1, min(n, MAX_LINES))
    with _lock:
        items = list(_buffer)[-n:]
    return "\n".join(items)


# ---------------------------------------------------------------- 脱敏
_SECRET_PATTERNS = [
    (re.compile(r"(?i)\b(bearer)\s+[A-Za-z0-9._\-+/=]+"), r"\1 ***"),
    (re.compile(r"(?i)(cookie|authorization|password|passwd|token|secret|api[_-]?key)\s*([:=])\s*([^\s,;}]+)"),
     r"\1\2***"),
    (re.compile(r"\b(ghp_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{20,}|lpk_[a-z]+_[A-Za-z0-9_-]{8,}|sk-[A-Za-z0-9]{16,})"),
     "***"),
    (re.compile(r"(?i)(__puus|__pus|__kp|__kps|__ktri|_k=|_t=)[A-Za-z0-9%+/=_.-]{8,}"), r"\1***"),
]

_SECRET_KEY_RE = re.compile(
    r"(?i)(cookie|passw|pwd|token|secret|api[_-]?key|authorization|credential|signature)"
)
_SAFE_KEY_EXC = re.compile(r"(?i)^(update|push_config|plugin_flags|version|build_)")


def scrub(text):
    if not text:
        return text
    out = str(text)
    for pat, rep in _SECRET_PATTERNS:
        out = pat.sub(rep, out)
    return out


def sanitize(obj, key=""):
    """递归打码配置/环境里的敏感项。"""
    if isinstance(obj, dict):
        res = {}
        for k, v in obj.items():
            ks = str(k)
            if _SECRET_KEY_RE.search(ks) and not _SAFE_KEY_EXC.match(ks):
                res[ks] = "***" if v not in (None, "") else v
            else:
                res[ks] = sanitize(v, ks)
        return res
    if isinstance(obj, (list, tuple)):
        return [sanitize(v, key) for v in obj]
    if isinstance(obj, str):
        return scrub(obj)
    return obj


def _tail(path, max_bytes=512 * 1024):
    try:
        with open(path, "rb") as f:
            data = f.read()
        if len(data) > max_bytes:
            data = data[-max_bytes:]
        return data.decode("utf-8", errors="replace")
    except Exception:
        return ""


def build_export(config, version, config_path, extra=None):
    """生成诊断 zip：返回 (bytes, filename)。"""
    ts = time.strftime("%Y%m%d-%H%M%S")
    cfg_dir = os.path.dirname(os.path.abspath(config_path)) if config_path else "."
    var_dir = os.path.dirname(cfg_dir) if os.path.basename(cfg_dir) == "config" else cfg_dir
    cfg = config or {}

    env_safe = {}
    for k, v in os.environ.items():
        if re.search(r"(?i)(token|secret|key|passw|cookie|auth)", k):
            env_safe[k] = "***"
        else:
            env_safe[k] = scrub(v) if len(str(v)) < 300 else str(v)[:300] + "…"

    tasks = []
    for t in cfg.get("tasklist", []) or []:
        try:
            tasks.append({
                "taskname": t.get("taskname"),
                "savepath": t.get("savepath"),
                "shareurl_ban": t.get("shareurl_ban"),
                "enddate": t.get("enddate"),
                "runweek": t.get("runweek"),
                "has_replace": bool(t.get("replace")),
            })
        except Exception:
            pass

    info = {
        "app": "quark-auto-save",
        "version": version,
        "time": time.strftime("%Y-%m-%d %H:%M:%S"),
        "python": sys.version.replace("\n", " "),
        "executable": sys.executable,
        "platform": platform.platform(),
        "machine": platform.machine(),
        "pid": os.getpid(),
        "config_path": config_path,
        "log_file": LOG_FILE or "",
        "env": env_safe,
        "plugins": sorted(list((cfg.get("plugins") or {}).keys())),
        "task_count": len(tasks),
        "tasks": tasks,
        "extra": extra or {},
    }

    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr("README.txt", (
            "quark-auto-save 诊断日志包\n"
            f"版本: {version}\n导出时间: {info['time']}\n\n"
            "文件说明:\n"
            "  info.json       运行环境、任务摘要（敏感值已打码）\n"
            "  config.sanitized.json  配置（cookie/密码/token 已打码）\n"
            "  runtime.log     最近运行日志（含任务子进程输出）\n"
            "  app.log         服务日志尾部（若存在）\n"
            "  install.log     安装日志尾部（若存在）\n\n"
            "这个包可能仍包含任务名称等业务信息，请只发给可信的开发者。\n"
        ))
        z.writestr("info.json", json.dumps(info, ensure_ascii=False, indent=2))
        z.writestr("config.sanitized.json", json.dumps(sanitize(cfg), ensure_ascii=False, indent=2))
        z.writestr("runtime.log", scrub(recent(MAX_LINES)))
        for name in ("app.log", "install.log"):
            text = _tail(os.path.join(var_dir, name))
            if text:
                z.writestr(name, scrub(text))
        if LOG_FILE and os.path.exists(LOG_FILE):
            text = _tail(LOG_FILE)
            if text:
                z.writestr("runtime.file.log", scrub(text))

    name = f"quark-auto-save-logs-{version}-{ts}.zip"
    return buf.getvalue(), name
