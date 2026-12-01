# -*- coding: utf-8 -*-
"""
WinMcpGuardian —— Windows-MCP 服务 + frpc 隧道 管家

把家里电脑上的两个后台收进一个带 GUI 的程序托管：
  1. Windows-MCP 服务（uv tool 安装的 windows-mcp，监听 127.0.0.1:8000）
  2. frpc 隧道（打包进 exe 的 frpc.exe，读现成的 frpc.toml 连 TX frps）

设计要点（详见 DESIGN.md）：
  - 真探活：进程活着 != 服务活着，每 30 秒对 8000 发真实 HTTP 请求判活。
  - 有序启动：先服务、等端口真在听、再 frpc、等 start proxy success 才亮绿灯。
  - 防双开/防残留：管家单实例 mutex；启动组件前先清野生 frpc 与占 8000 的旧服务。
  - 防疯转：同一组件 5 分钟内重启满 5 次停手亮红灯。
  - 任何密钥/令牌只读电脑上现成的配置文件，本程序不保存、不生成配置。
"""

import ctypes
import http.client
import json
import os
import queue
import shutil
import socket
import subprocess
import sys
import threading
import time
import traceback
import zipfile
from datetime import datetime

# ---------------------------------------------------------------- 常量

APP_NAME = "WinMcpGuardian"
MCP_HOST = "127.0.0.1"
MCP_PORT = 8000

USERPROFILE = os.environ.get("USERPROFILE", os.path.expanduser("~"))
APPDATA = os.environ.get("APPDATA", os.path.join(USERPROFILE, "AppData", "Roaming"))
LOCALAPPDATA = os.environ.get("LOCALAPPDATA", os.path.join(USERPROFILE, "AppData", "Local"))

APP_DIR = os.path.join(LOCALAPPDATA, APP_NAME)
LOG_DIR = os.path.join(APP_DIR, "logs")
FRPC_RUNTIME_DIR = os.path.join(APP_DIR, "frpc")
FRPC_EXE_RUNTIME = os.path.join(FRPC_RUNTIME_DIR, "frpc.exe")

# MCP 服务现成安装位置（uv tool）与现成配置（只读，绝不修改）
MCP_PYTHON = os.path.join(APPDATA, "uv", "tools", "windows-mcp", "Scripts", "python.exe")
MCP_HOME = os.path.join(USERPROFILE, ".windows-mcp")
FRPC_CONFIG = os.path.join(MCP_HOME, "winmcp-frpc", "frpc.toml")

HEALTH_INTERVAL_SEC = 30
HEALTH_FAIL_LIMIT = 3          # 连失 3 次判死并重启该组件
STORM_WINDOW_SEC = 300         # 5 分钟
STORM_MAX_RESTARTS = 5         # 窗口内最多自动重启 5 次
PORT_WAIT_SEC = 60             # 有序启动等端口上限
FRPC_SUCCESS_WAIT_SEC = 45     # 等 start proxy success 上限

CREATE_NO_WINDOW = 0x08000000 if sys.platform == "win32" else 0


def now_str():
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


# ---------------------------------------------------------------- 日志

class Logger:
    """滚动文件日志 + GUI 队列。单文件上限 1MB，保留 5 份。"""

    def __init__(self, log_queue):
        self.q = log_queue
        self.lock = threading.Lock()
        os.makedirs(LOG_DIR, exist_ok=True)
        self.path = os.path.join(LOG_DIR, "guardian.log")
        self._rotate_if_needed()

    def _rotate_if_needed(self):
        try:
            if os.path.exists(self.path) and os.path.getsize(self.path) > 1024 * 1024:
                for i in range(4, 0, -1):
                    src = "%s.%d" % (self.path, i)
                    dst = "%s.%d" % (self.path, i + 1)
                    if os.path.exists(src):
                        os.replace(src, dst)
                os.replace(self.path, self.path + ".1")
        except OSError:
            pass

    def log(self, msg, also_file=True):
        line = "[%s] %s" % (now_str(), msg)
        try:
            self.q.put_nowait(line)
        except queue.Full:
            pass
        if also_file:
            with self.lock:
                try:
                    self._rotate_if_needed()
                    with open(self.path, "a", encoding="utf-8") as f:
                        f.write(line + "\n")
                except OSError:
                    pass

    def component_log(self, comp, line):
        """子进程输出：进 GUI（带前缀）+ 各自的组件日志文件。"""
        self.log("[%s] %s" % (comp, line))
        with self.lock:
            try:
                p = os.path.join(LOG_DIR, comp + ".log")
                with open(p, "a", encoding="utf-8", errors="replace") as f:
                    f.write("[%s] %s\n" % (now_str(), line))
            except OSError:
                pass


# ---------------------------------------------------------------- 工具函数

def acquire_single_instance():
    """Windows 命名 mutex 防双开；非 Windows 直接放行（仅开发用）。"""
    if sys.platform != "win32":
        return True
    kernel32 = ctypes.windll.kernel32
    handle = kernel32.CreateMutexW(None, False, "Global\\WinMcpGuardianSingleInstance")
    if not handle:
        return True
    # ERROR_ALREADY_EXISTS = 183
    if kernel32.GetLastError() == 183:
        return False
    return True


def bundled_frpc_source():
    """PyInstaller onefile 运行时 frpc.exe 在 _MEIPASS 下；开发模式下找脚本同目录。"""
    base = getattr(sys, "_MEIPASS", None)
    if base:
        p = os.path.join(base, "frpc.exe")
        if os.path.exists(p):
            return p
    p = os.path.join(os.path.dirname(os.path.abspath(__file__)), "frpc.exe")
    return p if os.path.exists(p) else None


def ensure_frpc_runtime(logger):
    src = bundled_frpc_source()
    if not src:
        logger.log("错误：未找到打包的 frpc.exe，无法管理隧道")
        return None
    os.makedirs(FRPC_RUNTIME_DIR, exist_ok=True)
    try:
        if (not os.path.exists(FRPC_EXE_RUNTIME)) or \
                os.path.getsize(FRPC_EXE_RUNTIME) != os.path.getsize(src):
            shutil.copyfile(src, FRPC_EXE_RUNTIME)
    except OSError as e:
        logger.log("释放 frpc.exe 失败：%s" % e)
        return None
    return FRPC_EXE_RUNTIME


def port_listening(host, port, timeout=1.5):
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except OSError:
        return False


def http_probe_alive(host, port, timeout=4):
    """对 MCP 服务发真实 HTTP 请求：拿到任何 HTTP 响应（含 401）都算活。"""
    try:
        conn = http.client.HTTPConnection(host, port, timeout=timeout)
        conn.request("GET", "/mcp")
        resp = conn.getresponse()
        resp.read(64)
        conn.close()
        return True
    except Exception:
        return False


def pid_listening_on(port):
    """查监听指定 TCP 端口的 PID（netstat -ano 解析），无则 None。"""
    try:
        out = subprocess.run(
            ["netstat", "-ano", "-p", "TCP"],
            capture_output=True, text=True, timeout=15,
            creationflags=CREATE_NO_WINDOW,
        ).stdout
    except Exception:
        return None
    needle = ":%d" % port
    for line in out.splitlines():
        parts = line.split()
        if len(parts) >= 5 and parts[0].upper() == "TCP" \
                and parts[1].endswith(needle) and parts[3].upper() == "LISTENING":
            try:
                return int(parts[4])
            except ValueError:
                return None
    return None


def process_name(pid):
    try:
        out = subprocess.run(
            ["tasklist", "/FI", "PID eq %d" % pid, "/FO", "CSV", "/NH"],
            capture_output=True, text=True, timeout=15,
            creationflags=CREATE_NO_WINDOW,
        ).stdout.strip()
        if out and "," in out:
            return out.split(",")[0].strip('"')
    except Exception:
        pass
    return None


def kill_pid(pid):
    try:
        subprocess.run(["taskkill", "/F", "/PID", str(pid)],
                       capture_output=True, timeout=15,
                       creationflags=CREATE_NO_WINDOW)
        return True
    except Exception:
        return False


def kill_by_name(name):
    try:
        subprocess.run(["taskkill", "/F", "/IM", name],
                       capture_output=True, timeout=15,
                       creationflags=CREATE_NO_WINDOW)
    except Exception:
        pass


# ---------------------------------------------------------------- 组件管理

class Component:
    """一个受托管的后台进程 + 探活/重启状态机。"""

    def __init__(self, key, display, logger):
        self.key = key                # 'mcp' / 'frpc'
        self.display = display        # 界面显示名
        self.logger = logger
        self.proc = None
        self.state = "stopped"        # stopped / starting / running / failed
        self.fail_count = 0
        self.restart_times = []       # 自动重启时间戳（防疯转）
        self.storm_blocked = False
        self.frpc_proxy_ok = False    # frpc 专用：是否见过 start proxy success
        self.frpc_login_fail_recent = False
        self.lock = threading.Lock()

    # ---------- 进程输出 ----------
    def _reader(self, stream, is_err):
        try:
            for raw in iter(stream.readline, b""):
                try:
                    line = raw.decode("utf-8", errors="replace").rstrip()
                except Exception:
                    continue
                if not line:
                    continue
                self.logger.component_log(self.key, ("ERR " if is_err else "") + line)
                if self.key == "frpc":
                    low = line.lower()
                    if "start proxy success" in low:
                        self.frpc_proxy_ok = True
                        self.frpc_login_fail_recent = False
                    if "login to server failed" in low or "connect to server failed" in low:
                        self.frpc_login_fail_recent = True
        except Exception:
            pass

    def spawn(self, argv, cwd=None):
        self.proc = subprocess.Popen(
            argv, cwd=cwd,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            creationflags=CREATE_NO_WINDOW,
        )
        threading.Thread(target=self._reader, args=(self.proc.stdout, False), daemon=True).start()
        threading.Thread(target=self._reader, args=(self.proc.stderr, True), daemon=True).start()
        return self.proc

    def is_proc_alive(self):
        return self.proc is not None and self.proc.poll() is None

    def stop_proc(self):
        if self.is_proc_alive():
            try:
                self.proc.terminate()
                self.proc.wait(timeout=5)
            except Exception:
                try:
                    self.proc.kill()
                except Exception:
                    pass
        self.proc = None


class Guardian:
    def __init__(self, logger, status_cb):
        self.logger = logger
        self.status_cb = status_cb    # 回调：状态变化时刷新界面
        self.mcp = Component("mcp", "MCP 服务", logger)
        self.frpc = Component("frpc", "frp 隧道", logger)
        self._health_stop = threading.Event()
        self._busy = threading.Lock()  # 启停操作串行化

    # ---------- 状态推送 ----------
    def _push(self):
        try:
            self.status_cb(self.mcp.state, self.frpc.state)
        except Exception:
            pass

    def _set_state(self, comp, state):
        comp.state = state
        self._push()

    # ---------- 清理野生进程 ----------
    def cleanup_strays(self):
        """清掉野生 frpc 与占 8000 的旧服务（只杀确认过的目标，绝不 blanket kill）。"""
        kill_by_name("frpc.exe")
        pid = pid_listening_on(MCP_PORT)
        if pid:
            name = (process_name(pid) or "").lower()
            if "python" in name:
                self.logger.log("清理占 8000 的旧服务进程 PID %d（%s）" % (pid, name))
                kill_pid(pid)
            else:
                self.logger.log("警告：8000 被非 python 进程占用（PID %d, %s），未自动杀" % (pid, name))
        for _ in range(20):
            if not port_listening(MCP_HOST, MCP_PORT):
                break
            time.sleep(0.5)

    # ---------- 启动 ----------
    def start_mcp(self):
        comp = self.mcp
        if comp.is_proc_alive():
            return True
        if os.path.exists(MCP_PYTHON):
            argv = [MCP_PYTHON, "-m", "windows_mcp", "serve",
                    "--transport", "streamable-http",
                    "--host", MCP_HOST, "--port", str(MCP_PORT)]
            self.logger.log("启动 MCP 服务（uv tool 现成安装）")
        else:
            uvx = shutil.which("uvx")
            if not uvx:
                self._set_state(comp, "failed")
                self.logger.log("错误：找不到 windows-mcp 的 python（%s），且无 uvx 可用" % MCP_PYTHON)
                return False
            argv = [uvx, "windows-mcp", "serve",
                    "--transport", "streamable-http",
                    "--host", MCP_HOST, "--port", str(MCP_PORT)]
            self.logger.log("启动 MCP 服务（uvx 回退）")
        self._set_state(comp, "starting")
        try:
            comp.spawn(argv, cwd=MCP_HOME if os.path.isdir(MCP_HOME) else None)
        except Exception as e:
            self._set_state(comp, "failed")
            self.logger.log("MCP 服务启动失败：%s" % e)
            return False
        # 等端口真在听
        deadline = time.time() + PORT_WAIT_SEC
        while time.time() < deadline:
            if not comp.is_proc_alive():
                self._set_state(comp, "failed")
                self.logger.log("MCP 服务进程已退出，见 mcp 组件日志")
                return False
            if port_listening(MCP_HOST, MCP_PORT):
                self._set_state(comp, "running")
                comp.fail_count = 0
                self.logger.log("MCP 服务已就绪（8000 在听）")
                return True
            time.sleep(1)
        self._set_state(comp, "failed")
        self.logger.log("MCP 服务启动超时：60 秒内 8000 未监听")
        return False

    def start_frpc(self):
        comp = self.frpc
        if comp.is_proc_alive() and comp.frpc_proxy_ok:
            return True
        if not os.path.exists(FRPC_CONFIG):
            self._set_state(comp, "failed")
            self.logger.log("错误：缺 frpc 配置文件 %s，未启动隧道（不自编配置）" % FRPC_CONFIG)
            return False
        exe = ensure_frpc_runtime(self.logger)
        if not exe:
            self._set_state(comp, "failed")
            return False
        comp.stop_proc()
        comp.frpc_proxy_ok = False
        comp.frpc_login_fail_recent = False
        self._set_state(comp, "starting")
        self.logger.log("启动 frpc 隧道（-c 现成 frpc.toml）")
        try:
            comp.spawn([exe, "-c", FRPC_CONFIG], cwd=FRPC_RUNTIME_DIR)
        except Exception as e:
            self._set_state(comp, "failed")
            self.logger.log("frpc 启动失败：%s" % e)
            return False
        deadline = time.time() + FRPC_SUCCESS_WAIT_SEC
        while time.time() < deadline:
            if not comp.is_proc_alive():
                self._set_state(comp, "failed")
                self.logger.log("frpc 进程已退出，见 frpc 组件日志")
                return False
            if comp.frpc_proxy_ok:
                self._set_state(comp, "running")
                comp.fail_count = 0
                self.logger.log("frp 隧道已就绪（start proxy success）")
                return True
            time.sleep(0.5)
        # 进程活着但没等到 success：不判死，标 starting 交给探活继续看
        self.logger.log("frpc 已启动但暂未见 start proxy success，探活继续观察")
        self._set_state(comp, "starting")
        return True

    # ---------- 停止 ----------
    def stop_frpc(self):
        self.frpc.stop_proc()
        kill_by_name("frpc.exe")
        self.frpc.frpc_proxy_ok = False
        self._set_state(self.frpc, "stopped")
        self.logger.log("frp 隧道已停")

    def stop_mcp(self):
        self.mcp.stop_proc()
        pid = pid_listening_on(MCP_PORT)
        if pid:
            name = (process_name(pid) or "").lower()
            if "python" in name:
                kill_pid(pid)
        self._set_state(self.mcp, "stopped")
        self.logger.log("MCP 服务已停")

    # ---------- 组合操作（有序） ----------
    def start_all(self):
        if not self._busy.acquire(blocking=False):
            self.logger.log("已有启停操作在进行，忽略本次全开")
            return
        try:
            self.cleanup_strays()
            if self.start_mcp():
                self.start_frpc()
            else:
                self.logger.log("MCP 服务没起来，跳过 frpc 启动")
        finally:
            self._busy.release()
            self._push()

    def stop_all(self):
        if not self._busy.acquire(blocking=False):
            self.logger.log("已有启停操作在进行，忽略本次全停")
            return
        try:
            self.stop_frpc()
            self.stop_mcp()
        finally:
            self._busy.release()
            self._push()

    def restart_all(self):
        if not self._busy.acquire(blocking=False):
            self.logger.log("已有启停操作在进行，忽略本次重启")
            return
        try:
            self.logger.log("一键重启：先全杀，再有序拉起")
            self.stop_frpc()
            self.stop_mcp()
            self.cleanup_strays()
            if self.start_mcp():
                self.start_frpc()
        finally:
            self._busy.release()
            self._push()

    # ---------- 单组件重启（探活触发，过防疯转） ----------
    def restart_component(self, comp):
        now = time.time()
        comp.restart_times = [t for t in comp.restart_times if now - t < STORM_WINDOW_SEC]
        if len(comp.restart_times) >= STORM_MAX_RESTARTS:
            if not comp.storm_blocked:
                comp.storm_blocked = True
                self._set_state(comp, "failed")
                self.logger.log("防疯转触发：%s 在 5 分钟内已自动重启 %d 次，停手亮红灯，请人工检查"
                                % (comp.display, STORM_MAX_RESTARTS))
            return
        comp.restart_times.append(now)
        self.logger.log("探活判死，自动重启 %s（第 %d 次）" % (comp.display, len(comp.restart_times)))
        if comp is self.mcp:
            self.stop_mcp()
            self.start_mcp()
        else:
            self.stop_frpc()
            self.start_frpc()
        comp.fail_count = 0

    # ---------- 探活 ----------
    def _health_loop(self):
        while not self._health_stop.wait(HEALTH_INTERVAL_SEC):
            try:
                self._health_once()
            except Exception:
                self.logger.log("探活异常：\n" + traceback.format_exc(limit=3))

    def _health_once(self):
        # MCP：真实 HTTP 探活
        mcp = self.mcp
        if mcp.state in ("running", "starting") and not mcp.storm_blocked:
            alive = http_probe_alive(MCP_HOST, MCP_PORT) and mcp.is_proc_alive()
            if alive:
                mcp.fail_count = 0
                if mcp.state == "starting":
                    self._set_state(mcp, "running")
            else:
                mcp.fail_count += 1
                self.logger.log("MCP 探活失败（连续 %d/%d）" % (mcp.fail_count, HEALTH_FAIL_LIMIT))
                if mcp.fail_count >= HEALTH_FAIL_LIMIT:
                    self.restart_component(mcp)
        # frpc：进程 + proxy 状态
        fr = self.frpc
        if fr.state in ("running", "starting") and not fr.storm_blocked:
            alive = fr.is_proc_alive() and fr.frpc_proxy_ok and not fr.frpc_login_fail_recent
            if alive:
                fr.fail_count = 0
                if fr.state == "starting":
                    self._set_state(fr, "running")
            else:
                fr.fail_count += 1
                self.logger.log("frp 探活失败（连续 %d/%d）" % (fr.fail_count, HEALTH_FAIL_LIMIT))
                if fr.fail_count >= HEALTH_FAIL_LIMIT:
                    self.restart_component(fr)
        self._push()

    def start_health(self):
        threading.Thread(target=self._health_loop, daemon=True).start()

    def shutdown(self):
        self._health_stop.set()


# ---------------------------------------------------------------- 开机自启

RUN_KEY = r"Software\Microsoft\Windows\CurrentVersion\Run"
RUN_NAME = APP_NAME


def autostart_target():
    if getattr(sys, "frozen", False):
        return '"%s"' % sys.executable
    return '"%s" "%s"' % (sys.executable, os.path.abspath(__file__))


def get_autostart():
    if sys.platform != "win32":
        return False
    try:
        import winreg
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_KEY) as k:
            val, _ = winreg.QueryValueEx(k, RUN_NAME)
            return bool(val)
    except OSError:
        return False


def set_autostart(enable, logger):
    if sys.platform != "win32":
        logger.log("非 Windows，跳过开机自启设置")
        return
    try:
        import winreg
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_KEY, 0, winreg.KEY_SET_VALUE) as k:
            if enable:
                winreg.SetValueEx(k, RUN_NAME, 0, winreg.REG_SZ, autostart_target())
                logger.log("开机自启已开（HKCU Run\\%s）" % RUN_NAME)
            else:
                try:
                    winreg.DeleteValue(k, RUN_NAME)
                except OSError:
                    pass
                logger.log("开机自启已关")
    except OSError as e:
        logger.log("设置开机自启失败：%s" % e)


# ---------------------------------------------------------------- 导出诊断

def export_diagnostics(logger, guardian):
    desktop = os.path.join(USERPROFILE, "Desktop")
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
    zpath = os.path.join(desktop, "WinMcpGuardian-diag-%s.zip" % stamp)
    summary = {
        "time": now_str(),
        "mcp_state": guardian.mcp.state,
        "frpc_state": guardian.frpc.state,
        "mcp_proc_alive": guardian.mcp.is_proc_alive(),
        "frpc_proc_alive": guardian.frpc.is_proc_alive(),
        "port_8000_listening": port_listening(MCP_HOST, MCP_PORT),
        "frpc_config_exists": os.path.exists(FRPC_CONFIG),
        "mcp_python_exists": os.path.exists(MCP_PYTHON),
        "note": "本摘要不含任何密钥/令牌/配置内容",
    }
    try:
        with zipfile.ZipFile(zpath, "w", zipfile.ZIP_DEFLATED) as z:
            z.writestr("status.json", json.dumps(summary, ensure_ascii=False, indent=2))
            if os.path.isdir(LOG_DIR):
                for name in os.listdir(LOG_DIR):
                    p = os.path.join(LOG_DIR, name)
                    if os.path.isfile(p):
                        z.write(p, arcname="logs/" + name)
        logger.log("诊断包已导出：%s" % zpath)
        return zpath
    except OSError as e:
        logger.log("导出诊断失败：%s" % e)
        return None


# ---------------------------------------------------------------- GUI

STATE_COLORS = {
    "running": "#2ecc71",   # 绿
    "starting": "#f1c40f",  # 黄
    "stopped": "#95a5a6",   # 灰
    "failed": "#e74c3c",    # 红
}
STATE_TEXT = {
    "running": "运行中",
    "starting": "启动中",
    "stopped": "已停止",
    "failed": "异常",
}


class GuardianApp:
    def __init__(self):
        import tkinter as tk
        from tkinter import scrolledtext

        self.tk = tk
        self.log_queue = queue.Queue(maxsize=2000)
        self.logger = Logger(self.log_queue)
        self.root = tk.Tk()
        self.root.title("WinMCP 管家")
        self.root.geometry("640x440")
        self.root.minsize(520, 360)

        self.guardian = Guardian(self.logger, self._on_status)

        # 状态灯区
        frame = tk.Frame(self.root)
        frame.pack(fill="x", padx=12, pady=10)
        self.mcp_dot = tk.Label(frame, text="●", fg=STATE_COLORS["stopped"], font=("Segoe UI", 16))
        self.mcp_dot.grid(row=0, column=0, sticky="w")
        tk.Label(frame, text="MCP 服务", font=("Segoe UI", 11, "bold")).grid(row=0, column=1, sticky="w", padx=4)
        self.mcp_state_lbl = tk.Label(frame, text="已停止", font=("Segoe UI", 10))
        self.mcp_state_lbl.grid(row=0, column=2, sticky="w", padx=4)

        self.frpc_dot = tk.Label(frame, text="●", fg=STATE_COLORS["stopped"], font=("Segoe UI", 16))
        self.frpc_dot.grid(row=1, column=0, sticky="w")
        tk.Label(frame, text="frp 隧道", font=("Segoe UI", 11, "bold")).grid(row=1, column=1, sticky="w", padx=4)
        self.frpc_state_lbl = tk.Label(frame, text="已停止", font=("Segoe UI", 10))
        self.frpc_state_lbl.grid(row=1, column=2, sticky="w", padx=4)

        # 按钮区
        btns = tk.Frame(self.root)
        btns.pack(fill="x", padx=12, pady=2)
        tk.Button(btns, text="一键重启", width=12, command=self._do_restart_all).pack(side="left", padx=4)
        tk.Button(btns, text="一键全停", width=12, command=self._do_stop_all).pack(side="left", padx=4)
        tk.Button(btns, text="一键全开", width=12, command=self._do_start_all).pack(side="left", padx=4)
        tk.Button(btns, text="导出诊断", width=12, command=self._do_export).pack(side="left", padx=4)
        self.autostart_var = tk.BooleanVar(value=get_autostart())
        tk.Checkbutton(btns, text="开机自启", variable=self.autostart_var,
                       command=self._on_autostart_toggle).pack(side="left", padx=10)

        # 日志区
        self.log_text = scrolledtext.ScrolledText(self.root, font=("Consolas", 9), state="disabled")
        self.log_text.pack(fill="both", expand=True, padx=12, pady=10)

        self.root.protocol("WM_DELETE_WINDOW", self._hide_to_tray)
        self.tray = None
        self._setup_tray()

        self.root.after(150, self._drain_log_queue)
        self.logger.log("WinMCP 管家启动")
        if not os.path.exists(FRPC_CONFIG):
            self.logger.log("提示：未找到 frpc.toml（%s），隧道将无法启动" % FRPC_CONFIG)
        if not os.path.exists(MCP_PYTHON):
            self.logger.log("提示：未找到 uv tool 的 windows-mcp python，将回退 uvx")

        # 启动即把两个后台拉齐，然后开始探活
        threading.Thread(target=self.guardian.start_all, daemon=True).start()
        self.guardian.start_health()

    # ---------- 状态回调（子线程 → GUI 线程用 after 转发） ----------
    def _on_status(self, mcp_state, frpc_state):
        try:
            self.root.after(0, self._apply_status, mcp_state, frpc_state)
        except Exception:
            pass

    def _apply_status(self, mcp_state, frpc_state):
        self.mcp_dot.config(fg=STATE_COLORS.get(mcp_state, "#000"))
        self.mcp_state_lbl.config(text=STATE_TEXT.get(mcp_state, mcp_state))
        self.frpc_dot.config(fg=STATE_COLORS.get(frpc_state, "#000"))
        self.frpc_state_lbl.config(text=STATE_TEXT.get(frpc_state, frpc_state))

    # ---------- 日志队列 ----------
    def _drain_log_queue(self):
        lines = []
        try:
            while True:
                lines.append(self.log_queue.get_nowait())
        except queue.Empty:
            pass
        if lines:
            self.log_text.config(state="normal")
            self.log_text.insert("end", "\n".join(lines) + "\n")
            self.log_text.see("end")
            # 只保留最近 ~2000 行
            total = int(self.log_text.index("end-1c").split(".")[0])
            if total > 2000:
                self.log_text.delete("1.0", "%d.0" % (total - 2000))
            self.log_text.config(state="disabled")
        self.root.after(150, self._drain_log_queue)

    # ---------- 按钮 ----------
    def _do_restart_all(self):
        threading.Thread(target=self.guardian.restart_all, daemon=True).start()

    def _do_stop_all(self):
        threading.Thread(target=self.guardian.stop_all, daemon=True).start()

    def _do_start_all(self):
        threading.Thread(target=self.guardian.start_all, daemon=True).start()

    def _do_export(self):
        threading.Thread(target=export_diagnostics, args=(self.logger, self.guardian), daemon=True).start()

    def _on_autostart_toggle(self):
        set_autostart(bool(self.autostart_var.get()), self.logger)

    # ---------- 托盘 ----------
    def _make_tray_image(self):
        from PIL import Image, ImageDraw
        img = Image.new("RGB", (64, 64), (30, 30, 30))
        d = ImageDraw.Draw(img)
        d.ellipse((10, 10, 54, 54), fill=(46, 204, 113))
        d.ellipse((24, 24, 40, 40), fill=(255, 255, 255))
        return img

    def _setup_tray(self):
        try:
            import pystray
            menu = pystray.Menu(
                pystray.MenuItem("打开窗口", self._tray_show, default=True),
                pystray.MenuItem("一键重启", self._tray_restart),
                pystray.MenuItem("退出", self._tray_quit),
            )
            self.tray = pystray.Icon(APP_NAME, self._make_tray_image(), "WinMCP 管家", menu)
            threading.Thread(target=self.tray.run, daemon=True).start()
        except Exception as e:
            self.logger.log("托盘初始化失败（关窗口将直接最小化）：%s" % e)
            self.tray = None

    def _hide_to_tray(self):
        self.root.withdraw()
        if not self.tray:
            self.root.iconify()

    def _tray_show(self, icon=None, item=None):
        self.root.after(0, self._show_window)

    def _show_window(self):
        self.root.deiconify()
        self.root.lift()

    def _tray_restart(self, icon=None, item=None):
        self._do_restart_all()

    def _tray_quit(self, icon=None, item=None):
        self.root.after(0, self._quit)

    def _quit(self):
        self.logger.log("WinMCP 管家退出（后台进程一并停止）")
        self.guardian.shutdown()
        try:
            self.guardian.stop_all()
        except Exception:
            pass
        if self.tray:
            try:
                self.tray.stop()
            except Exception:
                pass
        self.root.destroy()

    def run(self):
        self.root.mainloop()


def main():
    if not acquire_single_instance():
        # 已有一个管家在跑：直接退出，避免双开打架
        try:
            import tkinter as tk
            r = tk.Tk()
            r.withdraw()
            from tkinter import messagebox
            messagebox.showinfo("WinMCP 管家", "管家已经在运行了（看右下角托盘）。")
            r.destroy()
        except Exception:
            pass
        return
    os.makedirs(APP_DIR, exist_ok=True)
    app = GuardianApp()
    app.run()


if __name__ == "__main__":
    main()
