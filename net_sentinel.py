# -*- coding: utf-8 -*-
"""
网络哨兵 NetSentinel
====================
常驻 Windows 系统托盘，定时检测当前网络能否正常使用 Gemini / 反重力(Antigravity) / Muse。

- 托盘图标颜色：绿色=全部正常，黄色=部分服务异常，红色=全部断开，灰色=初始化/手动检测中
- 断线 / 恢复时弹出气泡通知 + 声音提醒（支持失败快速复测防抖，可在配置或菜单里静音）
- 每次检测结果写入自动轮转日志（net_sentinel_log.txt，单文件上限 1MB）
- 左键双击托盘图标：立即检测
- 右键托盘菜单：立即检测 / 打开配置 / 查看日志 / 重载配置 / 静音提醒 / 开机自启动 / 退出

用法：
  双击 "网络哨兵.cmd" 启动（无黑窗口常驻托盘）
  python net_sentinel.py --test        # 命令行跑一次检测并打印结果（不启动托盘）
  python net_sentinel.py --test --json # 以 JSON 格式输出单次检测结果
  python net_sentinel.py --help        # 查看命令行帮助

配置文件（首次运行自动生成，优先放在脚本同目录；若目录只读则回退至 %APPDATA%\\NetSentinel）：
  net_sentinel_config.json
"""
import os
import sys
import ssl
import copy
import json
import time
import math
import shutil
import socket
import struct
import logging
import argparse
import tempfile
import threading
import urllib.parse
import urllib.error
import urllib.request
from logging.handlers import RotatingFileHandler
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime

# ---------------- 路径与默认配置 ----------------
WORKDIR = os.path.dirname(os.path.abspath(sys.executable if getattr(sys, "frozen", False) else __file__))


def _resolve_data_dir():
    """优先使用程序所在目录；若处于 Program Files 等只读目录，则自动回退到 %APPDATA%\\NetSentinel。"""
    try:
        os.makedirs(WORKDIR, exist_ok=True)
        cfg_candidate = os.path.join(WORKDIR, "net_sentinel_config.json")
        if os.path.exists(cfg_candidate):
            if os.access(cfg_candidate, os.W_OK):
                return WORKDIR
        else:
            with tempfile.NamedTemporaryFile(dir=WORKDIR, prefix=".ns_probe_", delete=True):
                pass
            return WORKDIR
    except OSError:
        pass
    fallback = os.path.join(os.environ.get("APPDATA") or tempfile.gettempdir(), "NetSentinel")
    os.makedirs(fallback, exist_ok=True)
    return fallback


DATA_DIR = _resolve_data_dir()
CONFIG_PATH = os.path.join(DATA_DIR, "net_sentinel_config.json")
LOG_PATH = os.path.join(DATA_DIR, "net_sentinel_log.txt")

DEFAULT_CONFIG = {
    "interval_sec": 45,          # 检测间隔（秒，范围 10~3600）
    "timeout_sec": 15,           # 单个请求超时（秒，范围 3~60）
    "fail_threshold": 2,         # 连续失败多少次才告警（防偶发丢包误报；首次失败后 3 秒自动快速复测）
    "mute": False,               # True=关闭声音提醒
    "proxy": "",                 # 可选代理，如 "http://127.0.0.1:7890"；"direct"=强制直连；留空=跟随系统代理
    "checks": {                  # 各项检测开关
        "Gemini": True,
        "反重力": True,
        "Muse": True,
        "地区": True,
    },
}

BUILTIN_ENDPOINTS = {
    "Gemini": "https://gemini.google.com/app",
    "反重力": "https://generativelanguage.googleapis.com/",
    "Muse": "https://muse.ai/",
}

UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36"
)

_CONFIG_CORRUPT = False
_LOGGER = None
_LOG_LOCK = threading.Lock()


# ---------------- 日志（自动轮转 + 控制字符清洗） ----------------
def _get_logger():
    global _LOGGER
    if _LOGGER is not None:
        return _LOGGER
    with _LOG_LOCK:
        if _LOGGER is not None:
            return _LOGGER
        logger = logging.getLogger("net_sentinel")
        logger.setLevel(logging.INFO)
        logger.propagate = False
        if not logger.handlers:
            os.makedirs(DATA_DIR, exist_ok=True)
            handler = RotatingFileHandler(
                LOG_PATH, maxBytes=1_000_000, backupCount=2, encoding="utf-8"
            )
            handler.setFormatter(
                logging.Formatter("[%(asctime)s] %(message)s", datefmt="%Y-%m-%d %H:%M:%S")
            )
            logger.addHandler(handler)
        _LOGGER = logger
        return _LOGGER


def log_line(text):
    try:
        clean = str(text).replace("\r", " ").replace("\n", " ")
        _get_logger().info(clean)
    except Exception:
        pass


# ---------------- 配置读写与校验 ----------------
def _clamp_int(val, default, lo, hi):
    if isinstance(val, bool):
        return default
    try:
        return max(lo, min(hi, int(val)))
    except (TypeError, ValueError):
        return default


def _sanitize_config(raw):
    cfg = copy.deepcopy(DEFAULT_CONFIG)
    if not isinstance(raw, dict):
        return cfg

    cfg["interval_sec"] = _clamp_int(raw.get("interval_sec"), DEFAULT_CONFIG["interval_sec"], 10, 3600)
    cfg["timeout_sec"] = _clamp_int(raw.get("timeout_sec"), DEFAULT_CONFIG["timeout_sec"], 3, 60)
    cfg["fail_threshold"] = _clamp_int(raw.get("fail_threshold"), DEFAULT_CONFIG["fail_threshold"], 1, 10)
    cfg["mute"] = bool(raw.get("mute", DEFAULT_CONFIG["mute"]))

    proxy = str(raw.get("proxy", "") or "").strip()
    if proxy and proxy.lower() != "direct":
        scheme = urllib.parse.urlparse(proxy).scheme.lower()
        if scheme not in ("http", "https"):
            log_line("WARN 配置中的 proxy 格式无效（仅支持 http:// 或 https:// 或 direct），已忽略: %s" % proxy)
            proxy = ""
    cfg["proxy"] = proxy

    raw_checks = raw.get("checks")
    if isinstance(raw_checks, dict):
        for k, v in raw_checks.items():
            if isinstance(k, str) and k.strip():
                cfg["checks"][k.strip()] = bool(v)

    # 可选高级字段：自定义或覆盖 HTTPS 检测端点 {"Claude": "https://claude.ai/"}
    raw_eps = raw.get("endpoints")
    if isinstance(raw_eps, dict):
        valid_eps = {}
        for name, url in raw_eps.items():
            if not isinstance(name, str) or not isinstance(url, str):
                continue
            name_clean = name.strip()
            url_clean = url.strip()
            if not name_clean or not url_clean:
                continue
            parsed = urllib.parse.urlparse(url_clean)
            if parsed.scheme.lower() != "https" or not parsed.netloc:
                log_line("WARN 自定义端点仅允许 https:// URL，已忽略 %s: %s" % (name_clean, url_clean))
                continue
            valid_eps[name_clean] = url_clean
            cfg["checks"].setdefault(name_clean, True)
        if valid_eps:
            cfg["endpoints"] = valid_eps

    return cfg


def load_config():
    global _CONFIG_CORRUPT
    if not os.path.exists(CONFIG_PATH):
        cfg = copy.deepcopy(DEFAULT_CONFIG)
        try:
            os.makedirs(DATA_DIR, exist_ok=True)
            with open(CONFIG_PATH, "w", encoding="utf-8") as f:
                json.dump(cfg, f, ensure_ascii=False, indent=2)
            _CONFIG_CORRUPT = False
        except OSError as e:
            log_line("WARN 无法写入默认配置文件: %s" % e)
        return cfg

    try:
        # utf-8-sig 同时兼容标准 UTF-8 与 Windows 记事本带 BOM 的 UTF-8
        with open(CONFIG_PATH, "r", encoding="utf-8-sig") as f:
            raw = json.load(f)
        _CONFIG_CORRUPT = False
        return _sanitize_config(raw)
    except Exception as e:
        _CONFIG_CORRUPT = True
        log_line("ERROR 配置文件解析失败，暂时使用默认配置（原文件已保留）: %s" % e)
        return copy.deepcopy(DEFAULT_CONFIG)


def save_config(cfg):
    global _CONFIG_CORRUPT
    try:
        os.makedirs(DATA_DIR, exist_ok=True)
        if _CONFIG_CORRUPT and os.path.exists(CONFIG_PATH):
            bak_path = CONFIG_PATH + ".bak"
            shutil.copy2(CONFIG_PATH, bak_path)
            log_line("WARN 已将损坏的原配置文件备份至: %s" % bak_path)
        with open(CONFIG_PATH, "w", encoding="utf-8") as f:
            json.dump(cfg, f, ensure_ascii=False, indent=2)
        _CONFIG_CORRUPT = False
    except Exception as e:
        log_line("WARN 保存配置失败: %s" % e)


# ---------------- 探测逻辑 ----------------
class SafeRedirectHandler(urllib.request.HTTPRedirectHandler):
    """允许正常 HTTPS 重定向，拦截 HTTPS -> HTTP 降级或非 HTTP(S) 协议跳转。"""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        target = urllib.parse.urljoin(req.full_url, newurl)
        scheme = urllib.parse.urlparse(target).scheme.lower()
        if scheme != "https":
            raise urllib.error.URLError("Blocked non-HTTPS redirect: %s" % scheme)
        return super().redirect_request(req, fp, code, msg, headers, newurl)


class NoRedirectHandler(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _fetch(url, timeout, read_body=False, no_redirect=False, proxy=""):
    """返回 (status, final_url, body_head, latency_ms, err_reason)。"""
    t0 = time.perf_counter()
    handlers = []
    if proxy:
        if proxy.lower() == "direct":
            handlers.append(urllib.request.ProxyHandler({}))
        else:
            handlers.append(urllib.request.ProxyHandler({"http": proxy, "https": proxy}))
    handlers.append(NoRedirectHandler if no_redirect else SafeRedirectHandler)
    opener = urllib.request.build_opener(*handlers)

    req = urllib.request.Request(
        url,
        headers={
            "User-Agent": UA,
            "Accept": "text/html,application/xhtml+xml,application/json;q=0.9,*/*;q=0.8",
            "Accept-Language": "en-US,en;q=0.9",
            "Cache-Control": "no-cache",
        },
    )
    try:
        with opener.open(req, timeout=timeout) as resp:
            status = resp.getcode() or 0
            final = resp.geturl() or url
            body = resp.read(65536).decode("utf-8", "ignore") if read_body else ""
            ms = int((time.perf_counter() - t0) * 1000)
            return status, final, body, ms, ""
    except urllib.error.HTTPError as e:
        try:
            # 3xx 不跟随重定向时，必须从 Location 响应头提取真实跳转目标（e.url 只是原请求 URL）
            loc = e.headers.get("Location") if e.headers else None
            final = urllib.parse.urljoin(url, loc) if loc else (getattr(e, "url", None) or url)
            body = ""
            if read_body and getattr(e, "fp", None) is not None:
                try:
                    body = e.read(16384).decode("utf-8", "ignore")
                except Exception:
                    body = ""
            ms = int((time.perf_counter() - t0) * 1000)
            return e.code, final, body, ms, ""
        finally:
            try:
                e.close()
            except Exception:
                pass
    except ssl.SSLError:
        return 0, "", "", int((time.perf_counter() - t0) * 1000), "TLS证书异常"
    except (TimeoutError, socket.timeout):
        return 0, "", "", int((time.perf_counter() - t0) * 1000), "超时"
    except urllib.error.URLError as e:
        reason = getattr(e, "reason", None)
        reason_str = str(reason or e)
        if isinstance(reason, ssl.SSLError):
            err = "TLS证书异常"
        elif isinstance(reason, (TimeoutError, socket.timeout)) or "timed out" in reason_str.lower():
            err = "超时"
        elif "Blocked non-HTTPS redirect" in reason_str:
            err = "劫持重定向"
        elif "Tunnel connection failed" in reason_str or "Connection refused" in reason_str:
            err = "代理/连接失败"
        else:
            err = "不可达"
        return 0, "", "", int((time.perf_counter() - t0) * 1000), err
    except Exception:
        return 0, "", "", int((time.perf_counter() - t0) * 1000), "不可达"


def _is_gemini_geo_blocked(st, final, body):
    if st <= 0:
        return False
    final_low = (final or "").lower()
    body_low = (body or "").lower()
    if "/faq" in final_low or "support.google.com/gemini" in final_low or "unsupported" in final_low:
        return True
    geo_markers = (
        "isn't currently supported",
        "not available in your country",
        "gemini isn't available",
        "unsupported country",
    )
    return any(m in body_low for m in geo_markers)


def detect(cfg):
    """返回 (overall_ok: bool, details: dict[名称 -> (ok: bool, note: str)])。"""
    timeout = _clamp_int(cfg.get("timeout_sec"), 15, 3, 60)
    proxy = str(cfg.get("proxy", "") or "").strip()
    checks = cfg.get("checks", {})

    endpoints = dict(BUILTIN_ENDPOINTS)
    custom_eps = cfg.get("endpoints")
    if isinstance(custom_eps, dict):
        endpoints.update(custom_eps)

    ordered_names = ["地区", "Gemini", "反重力", "Muse"]
    for custom_name in endpoints:
        if custom_name not in ordered_names:
            ordered_names.append(custom_name)
    enabled = [k for k in ordered_names if checks.get(k, True)]

    spec = {}
    if "地区" in enabled:
        spec["地区"] = ("https://www.google.com/", timeout, True, True, proxy)
    # Gemini 页面可同时探测连通性与 Google AI 真实地区支持（避免 google.com 不跳 .hk 时漏检香港等不支持区）
    if "Gemini" in enabled or "地区" in enabled:
        spec["Gemini"] = (endpoints["Gemini"], timeout, True, False, proxy)
    if "反重力" in enabled:
        spec["反重力"] = (endpoints["反重力"], timeout, True, False, proxy)
    if "Muse" in enabled:
        spec["Muse"] = (endpoints["Muse"], timeout, False, False, proxy)
    for name in enabled:
        if name not in ("地区", "Gemini", "反重力", "Muse") and name in endpoints:
            spec[name] = (endpoints[name], timeout, False, False, proxy)

    fetched = {}
    if spec:
        with ThreadPoolExecutor(max_workers=len(spec)) as ex:
            futs = {name: ex.submit(_fetch, *args) for name, args in spec.items()}
            for name, fut in futs.items():
                try:
                    fetched[name] = fut.result()
                except Exception:
                    fetched[name] = (0, "", "", 0, "不可达")

    # 综合识别是否存在明确地区受限（区分“明确地区受限”与“分流规则未代理 www.google.com 导致超时”）
    gem_st, gem_final, gem_body, gem_ms, gem_err = fetched.get("Gemini", (0, "", "", 0, ""))
    gemini_geo_blocked = _is_gemini_geo_blocked(gem_st, gem_final, gem_body)

    google_redirect_bad = False
    google_redirect_host = ""
    if "地区" in fetched:
        reg_st, reg_final, reg_body, reg_ms, reg_err = fetched["地区"]
        loc_host = (urllib.parse.urlparse(reg_final).hostname or "").lower()
        if (300 <= reg_st < 400 and (loc_host.endswith(".hk") or loc_host.endswith(".cn"))) or (
            "hkredirect" in reg_body.lower() or "google.com.hk" in reg_body.lower()
        ):
            google_redirect_bad = True
            google_redirect_host = loc_host or reg_final

    explicit_geo_blocked = gemini_geo_blocked or google_redirect_bad
    details = {}

    # 1) 地区判定
    if "地区" in enabled:
        reg_st, reg_final, reg_body, reg_ms, reg_err = fetched.get("地区", (0, "", "", 0, "不可达"))
        if google_redirect_bad:
            details["地区"] = (False, "跳转不支持区 (%s)" % google_redirect_host)
        elif gemini_geo_blocked:
            details["地区"] = (False, "Google AI 地区不支持")
        elif reg_st <= 0:
            details["地区"] = (False, reg_err or "不可达")
        elif 200 <= reg_st < 400:
            details["地区"] = (True, "正常 (%dms)" % reg_ms)
        else:
            details["地区"] = (False, "HTTP %d" % reg_st)

    # 2) Gemini
    if "Gemini" in enabled:
        if gem_st <= 0:
            details["Gemini"] = (False, gem_err or "不可达")
        elif gemini_geo_blocked or google_redirect_bad:
            details["Gemini"] = (False, "地区不支持")
        elif gem_st == 200:
            if "gemini" in gem_body.lower():
                details["Gemini"] = (True, "HTTP 200 (%dms)" % gem_ms)
            else:
                details["Gemini"] = (False, "页面内容异常(疑似劫持)")
        else:
            details["Gemini"] = (False, "HTTP %d" % gem_st)

    # 3) 反重力（验证 Google API 边缘真实响应，排除代理本地 502/504/403 与地区封锁）
    if "反重力" in enabled:
        ag_st, ag_final, ag_body, ag_ms, ag_err = fetched.get("反重力", (0, "", "", 0, "不可达"))
        is_custom_ag = endpoints.get("反重力") != BUILTIN_ENDPOINTS["反重力"]
        if ag_st <= 0:
            details["反重力"] = (False, ag_err or "不可达")
        elif explicit_geo_blocked:
            details["反重力"] = (False, "地区不支持")
        elif ag_st == 200 or ag_st == 404:
            # 404 = 已连到 Google 网关但根路径无内容（正常）。真正的故障由下面的
            # 403（拒绝访问）/5xx（网关异常）和上面的地区封锁拦截，无需再靠 body 判定。
            details["反重力"] = (True, "HTTP %d (%dms)" % (ag_st, ag_ms))
        elif ag_st == 403:
            details["反重力"] = (False, "HTTP 403 (拒绝访问)")
        elif 500 <= ag_st < 600:
            details["反重力"] = (False, "HTTP %d (网关异常)" % ag_st)
        else:
            details["反重力"] = (False, "HTTP %d" % ag_st)

    # 4) Muse 及其他自定义端点
    for name in enabled:
        if name in ("地区", "Gemini", "反重力"):
            continue
        st, final, body, ms, err = fetched.get(name, (0, "", "", 0, "不可达"))
        if st <= 0:
            details[name] = (False, err or "不可达")
            continue
        expected_host = (urllib.parse.urlparse(endpoints[name]).hostname or "").lower()
        final_host = (urllib.parse.urlparse(final).hostname or "").lower()
        # 防止校园网/酒店认证页劫持跳转到无关域名后返回 200
        base_domain = ".".join(expected_host.split(".")[-2:]) if "." in expected_host else expected_host
        if final_host and base_domain and not final_host.endswith(base_domain):
            details[name] = (False, "异常跳转 (%s)" % final_host)
        elif 200 <= st < 400:
            details[name] = (True, "HTTP %d (%dms)" % (st, ms))
        else:
            details[name] = (False, "HTTP %d" % st)

    overall = all(ok for ok, _ in details.values()) if details else True
    return overall, details


def format_detail(details):
    return "  ".join("%s:%s(%s)" % (k, "OK" if ok else "断", note) for k, (ok, note) in details.items())


# ================= Windows 托盘与开机自启（仅 Windows）=================
IS_WIN = (os.name == "nt")
if IS_WIN:
    import winreg
    import ctypes
    from ctypes import wintypes, Structure, byref, c_void_p

    user32 = ctypes.windll.user32
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    shell32 = ctypes.windll.shell32

    LRESULT = ctypes.c_ssize_t
    WPARAM = ctypes.c_size_t
    LPARAM = ctypes.c_ssize_t
    WNDPROC = ctypes.WINFUNCTYPE(LRESULT, c_void_p, wintypes.UINT, WPARAM, LPARAM)

    class GUID(Structure):
        _fields_ = [
            ("Data1", wintypes.DWORD),
            ("Data2", wintypes.WORD),
            ("Data3", wintypes.WORD),
            ("Data4", wintypes.BYTE * 8),
        ]

    class NOTIFYICONDATAW(Structure):
        _fields_ = [
            ("cbSize", wintypes.DWORD),
            ("hWnd", c_void_p),
            ("uID", wintypes.UINT),
            ("uFlags", wintypes.UINT),
            ("uCallbackMessage", wintypes.UINT),
            ("hIcon", c_void_p),
            ("szTip", wintypes.WCHAR * 128),
            ("dwState", wintypes.DWORD),
            ("dwStateMask", wintypes.DWORD),
            ("szInfo", wintypes.WCHAR * 256),
            ("uTimeout", wintypes.UINT),
            ("szInfoTitle", wintypes.WCHAR * 64),
            ("dwInfoFlags", wintypes.UINT),
            ("guidItem", GUID),
            ("hBalloonIcon", c_void_p),
        ]

    class WNDCLASSW(Structure):
        _fields_ = [
            ("style", wintypes.UINT),
            ("lpfnWndProc", WNDPROC),
            ("cbClsExtra", ctypes.c_int),
            ("cbWndExtra", ctypes.c_int),
            ("hInstance", c_void_p),
            ("hIcon", c_void_p),
            ("hCursor", c_void_p),
            ("hbrBackground", c_void_p),
            ("lpszMenuName", wintypes.LPCWSTR),
            ("lpszClassName", wintypes.LPCWSTR),
        ]

    class POINT(Structure):
        _fields_ = [("x", wintypes.LONG), ("y", wintypes.LONG)]

    # Win32 常量
    NIF_MESSAGE, NIF_ICON, NIF_TIP, NIF_INFO = 0x1, 0x2, 0x4, 0x10
    NIM_ADD, NIM_MODIFY, NIM_DELETE = 0, 1, 2
    NIIF_INFO, NIIF_WARNING, NIIF_ERROR = 0x1, 0x2, 0x3
    WM_NULL, WM_DESTROY, WM_COMMAND = 0x0000, 0x0002, 0x0111
    WM_LBUTTONDBLCLK, WM_RBUTTONUP = 0x0203, 0x0205
    WM_APP = 0x8000
    TRAY_MSG = WM_APP + 1

    ID_CHECK = 1
    ID_OPEN_CFG = 2
    ID_OPEN_LOG = 3
    ID_RELOAD_CFG = 4
    ID_MUTE = 5
    ID_AUTOSTART = 6
    ID_EXIT = 7

    MF_STRING, MF_SEPARATOR, MF_CHECKED, MF_UNCHECKED = 0x0, 0x800, 0x8, 0x0
    TPM_RIGHTBUTTON = 0x2
    MB_OK, MB_ICONINFORMATION = 0x0, 0x40
    ERROR_ALREADY_EXISTS = 183

    # 函数签名（64 位指针安全）
    kernel32.GetModuleHandleW.argtypes = [wintypes.LPCWSTR]
    kernel32.GetModuleHandleW.restype = c_void_p
    kernel32.CreateMutexW.argtypes = [c_void_p, wintypes.BOOL, wintypes.LPCWSTR]
    kernel32.CreateMutexW.restype = c_void_p

    user32.CreateIconFromResourceEx.argtypes = [
        ctypes.c_char_p, wintypes.DWORD, wintypes.BOOL,
        wintypes.DWORD, ctypes.c_int, ctypes.c_int, wintypes.UINT,
    ]
    user32.CreateIconFromResourceEx.restype = c_void_p
    user32.LoadIconW.argtypes = [c_void_p, wintypes.LPCWSTR]
    user32.LoadIconW.restype = c_void_p
    user32.DestroyIcon.argtypes = [c_void_p]
    user32.DestroyIcon.restype = wintypes.BOOL
    user32.RegisterWindowMessageW.argtypes = [wintypes.LPCWSTR]
    user32.RegisterWindowMessageW.restype = wintypes.UINT
    user32.RegisterClassW.argtypes = [ctypes.POINTER(WNDCLASSW)]
    user32.RegisterClassW.restype = wintypes.ATOM
    user32.CreateWindowExW.argtypes = [
        wintypes.DWORD, wintypes.LPCWSTR, wintypes.LPCWSTR, wintypes.DWORD,
        ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int,
        c_void_p, c_void_p, c_void_p, c_void_p,
    ]
    user32.CreateWindowExW.restype = c_void_p
    user32.DefWindowProcW.argtypes = [c_void_p, wintypes.UINT, WPARAM, LPARAM]
    user32.DefWindowProcW.restype = LRESULT
    user32.PostMessageW.argtypes = [c_void_p, wintypes.UINT, WPARAM, LPARAM]
    user32.PostMessageW.restype = wintypes.BOOL
    user32.PostQuitMessage.argtypes = [ctypes.c_int]
    user32.PostQuitMessage.restype = None
    user32.GetMessageW.argtypes = [ctypes.POINTER(wintypes.MSG), c_void_p, wintypes.UINT, wintypes.UINT]
    user32.GetMessageW.restype = ctypes.c_int
    user32.TranslateMessage.argtypes = [ctypes.POINTER(wintypes.MSG)]
    user32.DispatchMessageW.argtypes = [ctypes.POINTER(wintypes.MSG)]
    user32.CreatePopupMenu.restype = c_void_p
    user32.AppendMenuW.argtypes = [c_void_p, wintypes.UINT, ctypes.c_size_t, wintypes.LPCWSTR]
    user32.AppendMenuW.restype = wintypes.BOOL
    user32.TrackPopupMenu.argtypes = [
        c_void_p, wintypes.UINT, ctypes.c_int, ctypes.c_int,
        ctypes.c_int, c_void_p, c_void_p,
    ]
    user32.TrackPopupMenu.restype = wintypes.BOOL
    user32.GetCursorPos.argtypes = [ctypes.POINTER(POINT)]
    user32.SetForegroundWindow.argtypes = [c_void_p]
    user32.SetForegroundWindow.restype = wintypes.BOOL
    user32.DestroyMenu.argtypes = [c_void_p]
    user32.DestroyMenu.restype = wintypes.BOOL
    user32.DestroyWindow.argtypes = [c_void_p]
    user32.DestroyWindow.restype = wintypes.BOOL
    user32.MessageBoxW.argtypes = [c_void_p, wintypes.LPCWSTR, wintypes.LPCWSTR, wintypes.UINT]
    user32.MessageBoxW.restype = ctypes.c_int
    shell32.Shell_NotifyIconW.argtypes = [wintypes.UINT, ctypes.POINTER(NOTIFYICONDATAW)]
    shell32.Shell_NotifyIconW.restype = wintypes.BOOL

    RUN_REG_PATH = r"Software\Microsoft\Windows\CurrentVersion\Run"
    RUN_REG_NAME = "NetSentinel"

    def _enable_dpi_awareness():
        try:
            ctypes.windll.shcore.SetProcessDpiAwareness(2)
        except Exception:
            try:
                user32.SetProcessDPIAware()
            except Exception:
                pass

    def _autostart_command():
        if getattr(sys, "frozen", False):
            return '"%s"' % os.path.abspath(sys.executable)
        cmd_launcher = os.path.join(WORKDIR, "网络哨兵.cmd")
        pyw_candidate = os.path.join(os.path.dirname(sys.executable), "pythonw.exe")
        if os.path.exists(pyw_candidate):
            return '"%s" "%s"' % (pyw_candidate, os.path.abspath(__file__))
        if os.path.exists(cmd_launcher):
            return '"%s"' % cmd_launcher
        return '"%s" "%s"' % (os.path.abspath(sys.executable), os.path.abspath(__file__))

    def is_autostart_enabled():
        try:
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_REG_PATH, 0, winreg.KEY_READ) as key:
                val, _ = winreg.QueryValueEx(key, RUN_REG_NAME)
                return bool(val)
        except OSError:
            return False

    def set_autostart(enable):
        try:
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, RUN_REG_PATH, 0, winreg.KEY_SET_VALUE) as key:
                if enable:
                    winreg.SetValueEx(key, RUN_REG_NAME, 0, winreg.REG_SZ, _autostart_command())
                else:
                    try:
                        winreg.DeleteValue(key, RUN_REG_NAME)
                    except FileNotFoundError:
                        pass
            return True
        except OSError as e:
            log_line("WARN 修改开机自启动失败: %s" % e)
            return False

    def make_hicon_mem(rgb):
        """在内存中直接生成 32x32 抗锯齿圆点 HICON，无需写入 %TEMP% 临时文件。"""
        W = H = 32
        r, g, b = rgb
        cx = cy = 15.5
        radius = 13.2
        xor = bytearray()
        and_stride = ((W + 31) // 32) * 4
        and_mask = bytearray(and_stride * H)

        for row_idx, y in enumerate(range(H - 1, -1, -1)):
            for x in range(W):
                dist = math.hypot(x - cx, y - cy)
                cov = max(0.0, min(1.0, radius + 0.6 - dist))
                alpha = int(round(cov * 255))
                if alpha > 0:
                    xor += bytes((b, g, r, alpha))
                else:
                    xor += bytes((0, 0, 0, 0))
                    byte_pos = row_idx * and_stride + (x // 8)
                    and_mask[byte_pos] |= (1 << (7 - (x % 8)))

        dib = (
            struct.pack(
                "<IiiHHIIiiII",
                40, W, H * 2, 1, 32, 0,
                len(xor) + len(and_mask), 0, 0, 0, 0,
            )
            + bytes(xor)
            + bytes(and_mask)
        )
        hicon = user32.CreateIconFromResourceEx(dib, len(dib), True, 0x00030000, 0, 0, 0)
        if not hicon:
            hicon = user32.LoadIconW(None, ctypes.cast(32512, wintypes.LPCWSTR))
        return hicon

    class TrayApp:
        def __init__(self, cfg):
            self.cfg = cfg
            self._cfg_lock = threading.Lock()
            self._nid_lock = threading.Lock()
            self.hwnd = None
            self.hicons = {}
            self.current_color = "gray"
            self.current_tip = "网络哨兵：启动检测中…"
            self.stop_event = threading.Event()
            self.check_now = threading.Event()
            self.manual_trigger = threading.Event()
            self.mute = bool(cfg.get("mute", False))
            self.worker = None
            self._wndproc_ref = None
            self.msg_taskbar_created = 0

            # 每个检测项独立维护失败计数与已确认状态，支持防抖与细粒度通知
            self.fail_streaks = {}
            self.confirmed_states = {}

        def prepare_icons(self):
            palette = {
                "green": (40, 185, 95),
                "yellow": (240, 180, 35),
                "red": (225, 60, 60),
                "gray": (145, 150, 160),
            }
            for name, rgb in palette.items():
                self.hicons[name] = make_hicon_mem(rgb)

        def _build_base_nid(self):
            n = NOTIFYICONDATAW()
            n.cbSize = ctypes.sizeof(NOTIFYICONDATAW)
            n.hWnd = self.hwnd
            n.uID = 1
            return n

        def add_tray_icon(self):
            with self._nid_lock:
                n = self._build_base_nid()
                n.uFlags = NIF_MESSAGE | NIF_ICON | NIF_TIP
                n.uCallbackMessage = TRAY_MSG
                n.hIcon = self.hicons.get(self.current_color, self.hicons["gray"])
                n.szTip = self.current_tip[:127]
                return bool(shell32.Shell_NotifyIconW(NIM_ADD, byref(n)))

        def remove_tray_icon(self):
            with self._nid_lock:
                if not self.hwnd:
                    return
                n = self._build_base_nid()
                shell32.Shell_NotifyIconW(NIM_DELETE, byref(n))

        def set_icon(self, color, tip):
            if self.stop_event.is_set():
                return
            with self._nid_lock:
                self.current_color = color
                self.current_tip = tip[:127]
                n = self._build_base_nid()
                n.uFlags = NIF_ICON | NIF_TIP
                n.hIcon = self.hicons.get(color, self.hicons["gray"])
                n.szTip = self.current_tip
                shell32.Shell_NotifyIconW(NIM_MODIFY, byref(n))

        def balloon(self, title, text, flag):
            if self.stop_event.is_set():
                return
            with self._nid_lock:
                n = self._build_base_nid()
                n.uFlags = NIF_INFO
                n.szInfoTitle = title[:63]
                n.szInfo = text[:255]
                n.dwInfoFlags = flag
                n.uTimeout = 8000
                shell32.Shell_NotifyIconW(NIM_MODIFY, byref(n))

        def beep(self, ok):
            if self.mute:
                return
            try:
                import winsound
                winsound.MessageBeep(winsound.MB_ICONASTERISK if ok else winsound.MB_ICONHAND)
            except Exception:
                pass

        def _open_file(self, path):
            try:
                if not os.path.exists(path):
                    if path == CONFIG_PATH:
                        with self._cfg_lock:
                            save_config(self.cfg)
                    else:
                        log_line("INFO 打开日志文件")
                os.startfile(path)
            except Exception as e:
                self.balloon("打开文件失败", str(e), NIIF_WARNING)

        def reload_config(self):
            new_cfg = load_config()
            if _CONFIG_CORRUPT:
                self.balloon("配置格式错误", "net_sentinel_config.json 语法有误，请检查括号与逗号。", NIIF_WARNING)
                return
            with self._cfg_lock:
                self.cfg = new_cfg
                self.mute = bool(new_cfg.get("mute", False))
                # 清理已被关闭的检测项历史状态
                enabled_checks = new_cfg.get("checks", {})
                for k in list(self.confirmed_states.keys()):
                    if not enabled_checks.get(k, True):
                        self.confirmed_states.pop(k, None)
                        self.fail_streaks.pop(k, None)
            log_line("RELOAD 配置已重新加载，间隔=%ss" % new_cfg.get("interval_sec"))
            self.balloon("配置已重载", "新配置已生效，正在重新检测…", NIIF_INFO)
            self.manual_trigger.set()
            self.check_now.set()

        def wndproc(self, hwnd, msg, wparam, lparam):
            if self.msg_taskbar_created and msg == self.msg_taskbar_created:
                # Explorer 重启后自动恢复托盘图标
                self.add_tray_icon()
                return 0
            if msg == TRAY_MSG:
                ev = lparam & 0xFFFF
                if ev == WM_LBUTTONDBLCLK:
                    self.manual_trigger.set()
                    self.check_now.set()
                elif ev == WM_RBUTTONUP:
                    self.show_menu()
                return 0
            if msg == WM_COMMAND:
                cmd = wparam & 0xFFFF
                if cmd == ID_CHECK:
                    self.manual_trigger.set()
                    self.check_now.set()
                elif cmd == ID_OPEN_CFG:
                    self._open_file(CONFIG_PATH)
                elif cmd == ID_OPEN_LOG:
                    self._open_file(LOG_PATH)
                elif cmd == ID_RELOAD_CFG:
                    self.reload_config()
                elif cmd == ID_MUTE:
                    self.mute = not self.mute
                    with self._cfg_lock:
                        self.cfg["mute"] = self.mute
                        save_config(self.cfg)
                elif cmd == ID_AUTOSTART:
                    cur = is_autostart_enabled()
                    if set_autostart(not cur):
                        state_txt = "已开启开机自启动" if not cur else "已取消开机自启动"
                        log_line("AUTOSTART %s" % state_txt)
                elif cmd == ID_EXIT:
                    self.stop_event.set()
                    self.check_now.set()
                    user32.DestroyWindow(hwnd)
                return 0
            if msg == WM_DESTROY:
                self.remove_tray_icon()
                for hicon in self.hicons.values():
                    if hicon:
                        user32.DestroyIcon(hicon)
                self.hicons.clear()
                # 关键：必须投递 WM_QUIT 使 GetMessageW 退出循环，避免残留后台僵尸进程
                user32.PostQuitMessage(0)
                return 0
            return user32.DefWindowProcW(hwnd, msg, wparam, lparam)

        def show_menu(self):
            hmenu = user32.CreatePopupMenu()
            user32.AppendMenuW(hmenu, MF_STRING, ID_CHECK, "立即检测（双击图标）")
            user32.AppendMenuW(hmenu, MF_SEPARATOR, 0, None)
            user32.AppendMenuW(hmenu, MF_STRING, ID_OPEN_CFG, "打开配置文件")
            user32.AppendMenuW(hmenu, MF_STRING, ID_OPEN_LOG, "查看运行日志")
            user32.AppendMenuW(hmenu, MF_STRING, ID_RELOAD_CFG, "重新加载配置")
            user32.AppendMenuW(hmenu, MF_SEPARATOR, 0, None)
            mute_flag = MF_CHECKED if self.mute else MF_UNCHECKED
            user32.AppendMenuW(hmenu, MF_STRING | mute_flag, ID_MUTE, "静音提醒")
            auto_flag = MF_CHECKED if is_autostart_enabled() else MF_UNCHECKED
            user32.AppendMenuW(hmenu, MF_STRING | auto_flag, ID_AUTOSTART, "开机自启动")
            user32.AppendMenuW(hmenu, MF_SEPARATOR, 0, None)
            user32.AppendMenuW(hmenu, MF_STRING, ID_EXIT, "退出")

            pt = POINT()
            user32.GetCursorPos(byref(pt))
            user32.SetForegroundWindow(self.hwnd)
            user32.TrackPopupMenu(hmenu, TPM_RIGHTBUTTON, pt.x, pt.y, 0, self.hwnd, None)
            user32.PostMessageW(self.hwnd, WM_NULL, 0, 0)
            user32.DestroyMenu(hmenu)

        def _format_tooltip(self, display_states, details, pending_recheck):
            total = len(display_states)
            ok_count = sum(1 for v in display_states.values() if v)
            if total == 0:
                header_state = "未启用检测项"
            elif ok_count == total:
                header_state = "全部正常"
            elif ok_count == 0:
                header_state = "全部断开"
            else:
                header_state = "部分异常"
            if pending_recheck:
                header_state += "(复测确认中)"

            now_str = datetime.now().strftime("%H:%M:%S")
            lines = ["网络哨兵 · %s (%s)" % (header_state, now_str)]
            for name, is_ok in display_states.items():
                raw_ok, note = details.get(name, (is_ok, ""))
                if is_ok and not raw_ok:
                    lines.append("%s: 复测中 (%s)" % (name, note or "波动"))
                elif is_ok:
                    lat = note[note.rfind("(") + 1 : -1] if ("(" in note and note.endswith(")")) else note
                    lines.append("%s: 正常%s" % (name, (" (%s)" % lat) if lat else ""))
                else:
                    lines.append("%s: 断 (%s)" % (name, note or "不可达"))
            tip = "\n".join(line.strip() for line in lines)
            if len(tip) > 127:
                tip = tip[:126] + "…"
            return tip

        def work_loop(self):
            next_check = 0.0
            while not self.stop_event.is_set():
                now = time.time()
                if now >= next_check or self.check_now.is_set():
                    is_manual = self.manual_trigger.is_set()
                    self.manual_trigger.clear()
                    self.check_now.clear()

                    with self._cfg_lock:
                        cfg_snapshot = copy.deepcopy(self.cfg)

                    interval = _clamp_int(cfg_snapshot.get("interval_sec"), 45, 10, 3600)
                    threshold = 1 if is_manual else _clamp_int(cfg_snapshot.get("fail_threshold"), 2, 1, 10)

                    # 仅在首次启动或用户主动点击“立即检测”时切换灰色提示，定时后台轮询不再闪烁遮挡原状态
                    if is_manual or not self.confirmed_states:
                        self.set_icon("gray", "网络哨兵：正在检测中…")

                    raw_overall, details = detect(cfg_snapshot)
                    log_line("CHECK %s | %s" % ("OK" if raw_overall else "FAIL", format_detail(details)))

                    newly_down = []
                    newly_recovered = []
                    pending_recheck = False

                    for name, (ok, note) in details.items():
                        prev = self.confirmed_states.get(name)
                        if ok:
                            self.fail_streaks[name] = 0
                            self.confirmed_states[name] = True
                            if prev is False:
                                newly_recovered.append(name)
                        else:
                            streak = self.fail_streaks.get(name, 0) + 1
                            self.fail_streaks[name] = streak
                            if streak >= threshold:
                                self.confirmed_states[name] = False
                                if prev is not False:
                                    newly_down.append("%s(%s)" % (name, note))
                            else:
                                # 尚未达到告警阈值：先保持原显示状态，3 秒后自动快速复测一次
                                pending_recheck = True
                                if prev is None:
                                    self.confirmed_states[name] = True

                    display_states = {k: self.confirmed_states.get(k, v[0]) for k, v in details.items()}
                    total = len(display_states)
                    ok_count = sum(1 for v in display_states.values() if v)
                    if total == 0 or ok_count == total:
                        color = "green"
                    elif ok_count == 0:
                        color = "red"
                    else:
                        color = "yellow"

                    tip = self._format_tooltip(display_states, details, pending_recheck)
                    self.set_icon(color, tip)

                    if newly_down:
                        log_line("EVENT DOWN | " + ", ".join(newly_down))
                    if newly_recovered:
                        log_line("EVENT RECOVERED | " + ", ".join(newly_recovered))

                    if newly_down and newly_recovered:
                        msg_mix = "不可用：%s\n已恢复：%s" % ("、".join(newly_down), "、".join(newly_recovered))
                        self.balloon("网络状态变更", msg_mix, NIIF_WARNING)
                        self.beep(False)
                    elif newly_down:
                        msg_down = "不可用：%s" % "、".join(newly_down)
                        self.balloon("网络异常", msg_down, NIIF_ERROR)
                        self.beep(False)
                    elif newly_recovered:
                        msg_up = "已恢复可用：%s" % "、".join(newly_recovered)
                        self.balloon("网络已恢复", msg_up, NIIF_INFO)
                        self.beep(True)

                    next_check = time.time() + (3.0 if pending_recheck else interval)
                self.stop_event.wait(0.5)

        def run(self):
            _enable_dpi_awareness()
            self.prepare_icons()
            self.msg_taskbar_created = user32.RegisterWindowMessageW("TaskbarCreated")

            hinst = kernel32.GetModuleHandleW(None)
            wc = WNDCLASSW()
            wc.style = 0
            self._wndproc_ref = WNDPROC(self.wndproc)
            wc.lpfnWndProc = self._wndproc_ref
            wc.hInstance = hinst
            wc.lpszClassName = "NetSentinelWndClass"
            user32.RegisterClassW(byref(wc))
            self.hwnd = user32.CreateWindowExW(
                0, "NetSentinelWndClass", "网络哨兵",
                0, 0, 0, 0, 0, None, None, hinst, None,
            )

            if not self.add_tray_icon():
                log_line("ERROR 托盘图标创建失败")
                return

            self.worker = threading.Thread(target=self.work_loop, daemon=True)
            self.worker.start()
            log_line(
                "START 网络哨兵已启动，间隔=%ss 阈值=%s 静音=%s 数据目录=%s"
                % (self.cfg.get("interval_sec"), self.cfg.get("fail_threshold"), self.mute, DATA_DIR)
            )

            msg = wintypes.MSG()
            while user32.GetMessageW(byref(msg), None, 0, 0) > 0:
                user32.TranslateMessage(byref(msg))
                user32.DispatchMessageW(byref(msg))
            log_line("STOP 网络哨兵已退出")


# ---------------- 命令行入口 ----------------
def run_test(as_json=False):
    cfg = load_config()
    ok, details = detect(cfg)
    if as_json:
        payload = {
            "overall_ok": ok,
            "checked_at": datetime.now().isoformat(timespec="seconds"),
            "config_path": CONFIG_PATH,
            "results": {k: {"ok": v, "note": note} for k, (v, note) in details.items()},
        }
        print(json.dumps(payload, ensure_ascii=False, indent=2))
        return 0 if ok else 1

    print("配置文件:", CONFIG_PATH)
    print("当前配置:", json.dumps(cfg, ensure_ascii=False))
    print("总体结论:", "正常" if ok else "异常")
    for k, (v, note) in details.items():
        print("  %-8s %-4s  %s" % (k, "OK" if v else "断", note))
    return 0 if ok else 1


def build_arg_parser():
    parser = argparse.ArgumentParser(
        prog="net_sentinel.py",
        description="网络哨兵 NetSentinel —— 常驻 Windows 系统托盘，定时检测 Gemini / 反重力 / Muse 网络可用性。",
    )
    parser.add_argument(
        "--test",
        action="store_true",
        help="在命令行执行一次网络检测并打印明细（不启动托盘常驻）",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="配合 --test 使用，以 JSON 格式输出检测结果",
    )
    parser.add_argument(
        "--quiet",
        action="store_true",
        help="若已有实例运行则静默退出，不弹重复启动提示框",
    )
    return parser


def main():
    # pythonw.exe / pyw.exe / PyInstaller --noconsole 下 stdout/stderr 可能为 None，防止 argparse 报错崩溃
    if sys.stdout is None:
        sys.stdout = open(os.devnull, "w", encoding="utf-8")
    if sys.stderr is None:
        sys.stderr = open(os.devnull, "w", encoding="utf-8")

    parser = build_arg_parser()
    args = parser.parse_args()

    if args.test:
        sys.exit(run_test(as_json=args.json))

    if not IS_WIN:
        print("托盘常驻模式仅支持 Windows；在其他系统可使用 --test 运行单次命令行检测。")
        sys.exit(1)

    # 单实例保护（保持 _mutex 引用存活至进程结束）
    _mutex = kernel32.CreateMutexW(None, False, "Local\\SignalEye.NetSentinel.Singleton")
    if ctypes.get_last_error() == ERROR_ALREADY_EXISTS:
        if not args.quiet:
            user32.MessageBoxW(
                None,
                "网络哨兵已在系统托盘中运行。\n\n可在屏幕右下角托盘区（或点 ^ 展开）找到圆点图标：\n• 左键双击：立即检测\n• 右键点击：打开菜单或退出",
                "网络哨兵 NetSentinel",
                MB_OK | MB_ICONINFORMATION,
            )
        sys.exit(0)

    cfg = load_config()
    TrayApp(cfg).run()


if __name__ == "__main__":
    main()
