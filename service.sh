#!/bin/bash
set -eu
cd "$(dirname "$0")"

case "${1:-}" in
    start|stop|restart|status) ;;
    *) echo "用法: $0 {start|stop|restart|status}" >&2; exit 2 ;;
esac

if [[ ! -x .venv/bin/python ]]; then
    echo "缺少 .venv/bin/python，请先执行 uv sync" >&2
    exit 1
fi

# 使用 Python 标准库管理进程和文件锁，兼容 macOS 和 Linux。
exec .venv/bin/python - "$1" <<'PY'
from contextlib import closing
import fcntl
import http.client
import json
import os
from pathlib import Path
import signal
import socket
import subprocess
import sys
import time

logs = Path("logs")
logs.mkdir(exist_ok=True)
pid_file = logs / "service.pid"
log_file = logs / "service.log"
main = Path.cwd() / "main.py"
lock = (logs / "service.lock").open("a")
try:
    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
except BlockingIOError:
    sys.exit("其他启停操作正在进行")


def running(pid):
    result = subprocess.run(
        ["ps", "-ww", "-p", str(pid), "-o", "command="],
        capture_output=True, text=True,
    )
    if result.stderr:
        sys.exit(f"无法核对进程: {result.stderr.strip()}")
    return result.stdout.rstrip().endswith(f" -u {main}")


def healthy():
    try:
        with closing(http.client.HTTPConnection(host, port, timeout=1)) as conn:
            conn.request("GET", "/health")
            response = conn.getresponse()
            return response.status == 200 and json.load(response) == {"status": "ok"}
    except (OSError, ValueError, http.client.HTTPException):
        return False


def stop(pid):
    for sig, timeout in [(signal.SIGTERM, 30), (signal.SIGKILL, 5)]:
        if not running(pid):
            break
        if sig == signal.SIGKILL:
            print("等待 30 秒超时，强制停止", flush=True)
        try:
            os.kill(pid, sig)
        except ProcessLookupError:
            break
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline and running(pid):
            time.sleep(0.2)
    if running(pid):
        sys.exit(f"停止失败，PID {pid}")
    pid_file.unlink(missing_ok=True)
    print(f"已停止，PID {pid}")


action = sys.argv[1]
pid = None
if pid_file.exists():
    value = pid_file.read_text().strip()
    if not value.isdecimal() or not 1 < int(value) <= 2147483647:
        sys.exit(f"无效 PID，请检查 {pid_file}")
    if running(int(value)):
        pid = int(value)
    else:
        pid_file.unlink()

if action in ("stop", "restart"):
    if pid:
        stop(pid)
        pid = None
    elif action == "stop":
        print("未运行")
    if action == "stop":
        sys.exit(0)

if action == "status" and not pid:
    sys.exit("未运行")

from dotenv import load_dotenv

load_dotenv(".env")
host = os.getenv("WEBHOOK_HOST", "0.0.0.0")
host = {"0.0.0.0": "127.0.0.1", "::": "::1"}.get(host, host)
port = int(os.getenv("WEBHOOK_PORT", "8000"))
if not pid:
    try:
        with socket.create_connection((host, port), timeout=1):
            sys.exit(f"{host}:{port} 已被占用，取消启动")
    except ConnectionRefusedError:
        pass
    except OSError as error:
        sys.exit(f"无法检查 {host}:{port}: {error}")

    with log_file.open("ab") as output:
        process = subprocess.Popen(
            [sys.executable, "-u", str(main)], start_new_session=True,
            stdin=subprocess.DEVNULL, stdout=output, stderr=subprocess.STDOUT,
        )
    pid = process.pid
    pid_file.write_text(f"{pid}\n")
    deadline = time.monotonic() + 15
    while True:
        if process.poll() is not None:
            pid_file.unlink()
            sys.exit(f"启动失败，请检查 {log_file}")
        ready = healthy()
        if ready or time.monotonic() >= deadline:
            break
        time.sleep(0.3)

else:
    ready = healthy()

if not ready:
    sys.exit(f"进程 PID {pid} 存在，HTTP 健康检查失败，请检查 {log_file}")
print(f"运行中，PID {pid}，HTTP /health 正常")
PY
