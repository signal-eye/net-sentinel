# -*- coding: utf-8 -*-
"""
网络哨兵 NetSentinel
====================
常驻 Windows 系统托盘，定时检测当前网络能否正常使用 Gemini / 反重力(Antigravity) / Muse。

- 托盘图标颜色：绿色=全部正常，红色=有服务断开，黄色=检测中/部分异常
- 断线 / 恢复时弹出气泡通知 + 声音提醒（可在配置里静音）
- 每次检测结果写入日志（与脚本同目录的 net_sentinel_log.txt）
- 右键托盘菜单：立即检测 / 静音开关 / 退出

用法：
  双击 "网络哨兵.cmd" 启动（无黑窗口常驻托盘）
  python net_sentinel.py --test   # 命令行跑一次检测并打印结果（不启动托盘）
  python net_sentinel.py --help

配置文件（首次运行自动生成，与脚本同目录）：
  net_sentinel_config.json
"""
import os
import sys
import json
import time
import math
import struct
import tempfile
import threading
import urllib.request
import urllib.error
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime

# ---------------- 路径与默认配置 ----------------
# 配置与日志放在脚本所在目录；图标放在系统临时目录（均为可移植路径，无硬编码）
WORKDIR = os.path.dirname(os.path.abspath(__file__))
CONFIG_PATH = os.path.join(WORKDIR, "net_sentinel_config.json")
LOG_PATH = os.path.join(WORKDIR, "net_sentinel_log.txt")
ICON_DIR = os.path.join(tempfile.gettempdir(), "net_sentinel")

DEFAULT_CONFIG = {
    "interval_sec": 45,          # 检测间隔（秒）
    "timeout_sec": 20,           # 单个请求超时（秒）
    "mute": False,               # True=关闭声音
    "checks": {                  # 各项检测开关
        "Gemini": True,
        "反重力": True,
        "Muse": True,
        "地区": True             # 地区判定（google.com 是否跳 .hk）
    }
}

ENDPOINTS = {
    "Gemini": "https://gemini.google.com/app",
    "反重力": "https://generativelanguage.googleapis.com/",
    "Muse": "https://muse.ai/",
}

# ---------------- 配置读写 ----------------
def load_config():
    os.makedirs(WORKDIR, exist_ok=True)
    if not os.path.exists(CONFIG_PATH):
        with open(CONFIG_PATH, "w", encoding="utf-8") as f:
            json.dump(DEFAULT_CONFIG, f, ensure_ascii=False, indent=2)
        return dict(DEFAULT_CONFIG)
    try:
        with open(CONFIG_PATH, "r", encoding="utf-8") as f:
            cfg = json.load(f)
        # 补齐缺失字段
        for k, v in DEFAULT_CONFIG.items():
            if k not in cfg:
                cfg[k] = v
        if "checks" not in cfg:
            cfg["checks"] = dict(DEFAULT_CONFIG["checks"])
        else:
            for k, v in DEFAULT_CONFIG["checks"].items():
                cfg["checks"].setdefault(k, v)
        return cfg
    except Exception:
        return dict(DEFAULT_CONFIG)

def log_line(text):
    try:
        os.makedirs(WORKDIR, exist_ok=True)
        ts = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        with open(LOG_PATH, "a", encoding="utf-8") as f:
            f.write("[%s] %s\n" % (ts, text))
    except Exception:
        pass

# ---------------- 探测逻辑 ----------------
class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None

def _fetch(url, timeout, read_body=False, no_redirect=False):
    """返回 (status, final_url, body_head)。网络层异常返回 (0, '', '')。"""
    try:
        if no_redirect:
            opener = urllib.request.build_opener(NoRedirect)
            resp = opener.open(url, timeout=timeout)
        else:
            resp = urllib.request.urlopen(url, timeout=timeout)
        status = resp.getcode()
        final = resp.geturl()
        body = resp.read(65536).decode("utf-8", "ignore") if read_body else ""
        return status, final, body
    except urllib.error.HTTPError as e:
        # 404/302 也算"网络可达"
        return e.code, getattr(e, "url", url), ""
    except Exception:
        return 0, "", ""

def detect(cfg):
    """返回 (overall_ok: bool, details: dict[名称 -> (ok, 说明)])"""
    timeout = cfg.get("timeout_sec", 20)
    checks = cfg.get("checks", {})
    enabled = [k for k in ("地区", "Gemini", "反重力", "Muse") if checks.get(k, True)]

    # 并发抓取所有端点，断网时总耗时约等于单次超时，而不是各项累加
    spec = {}
    if "地区" in enabled:
        spec["地区"] = ("https://www.google.com/", timeout, False, True)
    if "Gemini" in enabled:
        spec["Gemini"] = (ENDPOINTS["Gemini"], timeout, True, False)
    if "反重力" in enabled:
        spec["反重力"] = (ENDPOINTS["反重力"], timeout, False, False)
    if "Muse" in enabled:
        spec["Muse"] = (ENDPOINTS["Muse"], timeout, False, False)

    fetched = {}
    if spec:
        with ThreadPoolExecutor(max_workers=len(spec)) as ex:
            futs = {name: ex.submit(_fetch, *args) for name, args in spec.items()}
            for name, fut in futs.items():
                try:
                    fetched[name] = fut.result()
                except Exception:
                    fetched[name] = (0, "", "")

    details = {}

    # 1) 地区判定：google.com 是否跳 .hk
    region_ok = True
    if "地区" in enabled:
        st, final, body = fetched.get("地区", (0, "", ""))
        redirected_hk = (300 <= st < 400 and ".hk" in (final or "")) or ("hkredirect" in body.lower())
        region_ok = not redirected_hk and st > 0
        note = "正常(不跳HK)" if region_ok else ("跳转到 %s" % final if redirected_hk else "不可达")
        details["地区"] = (region_ok, note)

    # 2) Gemini
    if "Gemini" in enabled:
        st, final, body = fetched.get("Gemini", (0, "", ""))
        title_ok = "gemini" in body.lower()
        ok = (st == 200 or st == 302) and title_ok and region_ok
        note = "HTTP %d" % st
        if st == 200 and not title_ok:
            note += " (页面内容异常)"
        if not region_ok:
            note += " / 地区异常"
        details["Gemini"] = (ok, note)

    # 3) 反重力（走 Google 基础设施，用 API 端点可达性 + 地区共同判定）
    if "反重力" in enabled:
        st, final, body = fetched.get("反重力", (0, "", ""))
        reachable = st > 0 and st < 600   # 404 表示网络通
        ok = reachable and region_ok
        note = "HTTP %d" % st if st > 0 else "不可达"
        if not region_ok:
            note += " / 地区异常"
        details["反重力"] = (ok, note)

    # 4) Muse
    if "Muse" in enabled:
        st, final, body = fetched.get("Muse", (0, "", ""))
        ok = (st == 200 or st == 302)
        details["Muse"] = (ok, "HTTP %d" % st if st > 0 else "不可达")

    overall = all(ok for ok, _ in details.values()) if details else True
    return overall, details

def format_detail(details):
    return "  ".join("%s:%s" % (k, "OK" if ok else "断") for k, (ok, _) in details.items())

# ================= Windows 托盘（仅 Windows）=================
IS_WIN = (os.name == "nt")
if IS_WIN:
    import ctypes
    from ctypes import wintypes, Structure, byref, c_void_p

    user32 = ctypes.windll.user32
    kernel32 = ctypes.windll.kernel32
    shell32 = ctypes.windll.shell32
    gdi32 = ctypes.windll.gdi32

    LRESULT = ctypes.c_ssize_t
    WPARAM = ctypes.c_size_t
    LPARAM = ctypes.c_ssize_t
    WNDPROC = ctypes.WINFUNCTYPE(LRESULT, c_void_p, wintypes.UINT, WPARAM, LPARAM)

    class GUID(Structure):
        _fields_ = [("Data1", wintypes.DWORD), ("Data2", wintypes.WORD),
                    ("Data3", wintypes.WORD), ("Data4", wintypes.BYTE * 8)]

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
            ("style", wintypes.UINT), ("lpfnWndProc", WNDPROC),
            ("cbClsExtra", ctypes.c_int), ("cbWndExtra", ctypes.c_int),
            ("hInstance", c_void_p), ("hIcon", c_void_p), ("hCursor", c_void_p),
            ("hbrBackground", c_void_p), ("lpszMenuName", wintypes.LPCWSTR),
            ("lpszClassName", wintypes.LPCWSTR),
        ]

    class POINT(Structure):
        _fields_ = [("x", wintypes.LONG), ("y", wintypes.LONG)]

    # 常量
    NIF_MESSAGE, NIF_ICON, NIF_TIP, NIF_STATE, NIF_INFO = 0x1, 0x2, 0x4, 0x8, 0x10
    NIM_ADD, NIM_MODIFY, NIM_DELETE = 0, 1, 2
    NIIF_INFO, NIIF_WARNING, NIIF_ERROR = 0x1, 0x2, 0x3
    WM_RBUTTONUP, WM_LBUTTONDBLCLK, WM_COMMAND, WM_DESTROY = 0x0205, 0x0203, 0x0111, 0x0002
    WM_APP = 0x8000
    TRAY_MSG = WM_APP + 1
    ID_CHECK, ID_MUTE, ID_EXIT = 1, 2, 3
    IMAGE_ICON, LR_LOADFROMFILE = 1, 0x10
    MF_STRING, MF_SEPARATOR, MF_CHECKED, MF_UNCHECKED = 0x0, 0x800, 0x8, 0x0
    TPM_RIGHTBUTTON = 0x2

    # 函数签名（64 位安全）
    user32.LoadImageW.argtypes = [c_void_p, wintypes.LPCWSTR, wintypes.UINT,
                                  ctypes.c_int, ctypes.c_int, wintypes.UINT]
    user32.LoadImageW.restype = c_void_p
    user32.CreateIconIndirect.argtypes = [c_void_p]
    user32.CreateIconIndirect.restype = c_void_p
    user32.RegisterClassW.argtypes = [ctypes.POINTER(WNDCLASSW)]
    user32.RegisterClassW.restype = wintypes.ATOM
    user32.CreateWindowExW.argtypes = [wintypes.DWORD, wintypes.LPCWSTR, wintypes.LPCWSTR,
        wintypes.DWORD, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int,
        c_void_p, c_void_p, c_void_p, c_void_p]
    user32.CreateWindowExW.restype = c_void_p
    user32.DefWindowProcW.argtypes = [c_void_p, wintypes.UINT, WPARAM, LPARAM]
    user32.DefWindowProcW.restype = LRESULT
    user32.PostMessageW.argtypes = [c_void_p, wintypes.UINT, WPARAM, LPARAM]
    user32.PostMessageW.restype = wintypes.BOOL
    user32.GetMessageW.argtypes = [ctypes.POINTER(wintypes.MSG), c_void_p, wintypes.UINT, wintypes.UINT]
    user32.GetMessageW.restype = ctypes.c_int
    user32.TranslateMessage.argtypes = [ctypes.POINTER(wintypes.MSG)]
    user32.DispatchMessageW.argtypes = [ctypes.POINTER(wintypes.MSG)]
    user32.CreatePopupMenu.restype = c_void_p
    user32.AppendMenuW.argtypes = [c_void_p, wintypes.UINT, ctypes.c_size_t, wintypes.LPCWSTR]
    user32.AppendMenuW.restype = wintypes.BOOL
    user32.TrackPopupMenu.argtypes = [c_void_p, wintypes.UINT, ctypes.c_int, ctypes.c_int,
                                      ctypes.c_int, c_void_p, c_void_p]
    user32.TrackPopupMenu.restype = wintypes.BOOL
    user32.GetCursorPos.argtypes = [ctypes.POINTER(POINT)]
    user32.SetForegroundWindow.argtypes = [c_void_p]
    user32.SetForegroundWindow.restype = wintypes.BOOL
    user32.DestroyMenu.argtypes = [c_void_p]
    user32.DestroyMenu.restype = wintypes.BOOL
    user32.DestroyWindow.argtypes = [c_void_p]
    user32.DestroyWindow.restype = wintypes.BOOL
    shell32.Shell_NotifyIconW.argtypes = [wintypes.UINT, ctypes.POINTER(NOTIFYICONDATAW)]
    shell32.Shell_NotifyIconW.restype = wintypes.BOOL

    def make_ico(path, rgb):
        """生成一个纯色圆点 32x32 的 ICO 图标"""
        W = H = 32
        r, g, b = rgb
        cx = cy = 15.5
        radius = 13.5
        xor = bytearray()
        for y in range(H - 1, -1, -1):
            for x in range(W):
                if math.hypot(x - cx, y - cy) <= radius:
                    xor += bytes((b, g, r, 255))
                else:
                    xor += bytes((0, 0, 0, 0))
        and_mask = bytes(((W + 31) // 32) * 4 * H)
        dib = struct.pack("<IiiHHIIiiII", 40, W, H * 2, 1, 32, 0,
                          len(xor) + len(and_mask), 0, 0, 0, 0) + bytes(xor) + and_mask
        with open(path, "wb") as f:
            f.write(struct.pack("<HHH", 0, 1, 1))
            f.write(struct.pack("<BBBBHHII", W, H, 0, 0, 1, 32, len(dib), 22))
            f.write(dib)

    class TrayApp:
        def __init__(self, cfg):
            self.cfg = cfg
            self.hwnd = None
            self.nid = NOTIFYICONDATAW()
            self.hicons = {}
            self.stop_event = threading.Event()
            self.check_now = threading.Event()
            self.mute = bool(cfg.get("mute", False))
            self.last_ok = None
            self.worker = None
            self._wndproc_ref = None  # 保持回调引用

        def prepare_icons(self):
            os.makedirs(ICON_DIR, exist_ok=True)
            colors = {"green": (40, 180, 90), "red": (220, 60, 60), "yellow": (240, 185, 40)}
            for name, rgb in colors.items():
                p = os.path.join(ICON_DIR, "sentinel_%s.ico" % name)
                make_ico(p, rgb)
                self.hicons[name] = user32.LoadImageW(0, p, IMAGE_ICON, 0, 0, LR_LOADFROMFILE)

        def wndproc(self, hwnd, msg, wparam, lparam):
            if msg == TRAY_MSG:
                ev = lparam & 0xFFFF
                if ev == WM_RBUTTONUP or ev == WM_LBUTTONDBLCLK:
                    self.show_menu()
                return 0
            if msg == WM_COMMAND:
                cmd = wparam & 0xFFFF
                if cmd == ID_CHECK:
                    self.check_now.set()
                elif cmd == ID_MUTE:
                    self.mute = not self.mute
                    self.save_mute()
                elif cmd == ID_EXIT:
                    self.stop_event.set()
                    user32.PostMessageW(self.hwnd, WM_DESTROY, 0, 0)
                return 0
            if msg == WM_DESTROY:
                shell32.Shell_NotifyIconW(NIM_DELETE, byref(self.nid))
                user32.DestroyWindow(self.hwnd)
                return 0
            return user32.DefWindowProcW(hwnd, msg, wparam, lparam)

        def show_menu(self):
            hmenu = user32.CreatePopupMenu()
            user32.AppendMenuW(hmenu, MF_STRING, ID_CHECK, "立即检测")
            user32.AppendMenuW(hmenu, MF_SEPARATOR, 0, None)
            flag = MF_CHECKED if self.mute else MF_UNCHECKED
            user32.AppendMenuW(hmenu, MF_STRING | flag, ID_MUTE, "静音提醒")
            user32.AppendMenuW(hmenu, MF_STRING, ID_EXIT, "退出")
            pt = POINT()
            user32.GetCursorPos(byref(pt))
            user32.SetForegroundWindow(self.hwnd)
            user32.TrackPopupMenu(hmenu, TPM_RIGHTBUTTON, pt.x, pt.y, 0, self.hwnd, None)
            user32.DestroyMenu(hmenu)

        def save_mute(self):
            try:
                self.cfg["mute"] = self.mute
                with open(CONFIG_PATH, "w", encoding="utf-8") as f:
                    json.dump(self.cfg, f, ensure_ascii=False, indent=2)
            except Exception:
                pass

        def set_icon(self, state, tip):
            self.nid.uFlags = NIF_ICON | NIF_TIP
            self.nid.hIcon = self.hicons.get(state, self.hicons.get("yellow"))
            self.nid.szTip = tip[:127]
            shell32.Shell_NotifyIconW(NIM_MODIFY, byref(self.nid))

        def balloon(self, title, text, flag):
            self.nid.uFlags = NIF_INFO
            self.nid.szInfoTitle = title[:63]
            self.nid.szInfo = text[:255]
            self.nid.dwInfoFlags = flag
            self.nid.uTimeout = 8000
            shell32.Shell_NotifyIconW(NIM_MODIFY, byref(self.nid))

        def beep(self, ok):
            if self.mute:
                return
            try:
                import winsound
                winsound.MessageBeep(winsound.MB_ICONASTERISK if ok else winsound.MB_ICONHAND)
            except Exception:
                pass

        def work_loop(self):
            interval = max(10, int(self.cfg.get("interval_sec", 45)))
            next_check = 0.0
            while not self.stop_event.is_set():
                now = time.time()
                if now >= next_check or self.check_now.is_set():
                    self.check_now.clear()
                    self.set_icon("yellow", "网络哨兵：检测中…")
                    ok, details = detect(self.cfg)
                    line = "CHECK overall=%s | %s" % ("OK" if ok else "FAIL", format_detail(details))
                    log_line(line)
                    tip = "网络哨兵  %s\n%s\n%02d:%02d:%02d 双击/右键菜单" % (
                        ("全部正常" if ok else "有服务断开"),
                        "  ".join("%s:%s" % (k, "正常" if v[0] else "断") for k, v in details.items()),
                        *datetime.now().timetuple()[3:6])
                    self.set_icon("green" if ok else "red", tip)
                    if self.last_ok is not None and ok != self.last_ok:
                        if ok:
                            self.balloon("网络已恢复", "Gemini / 反重力 / Muse 现已可用。", NIIF_INFO)
                            log_line("EVENT RECOVERED")
                        else:
                            bad = [k for k, v in details.items() if not v[0]]
                            self.balloon("网络断开", "以下服务不可用：%s" % "、".join(bad), NIIF_ERROR)
                            log_line("EVENT DOWN | " + ",".join(bad))
                        self.beep(ok)
                    self.last_ok = ok
                    next_check = time.time() + interval
                self.stop_event.wait(0.5)

        def run(self):
            self.prepare_icons()
            hinst = kernel32.GetModuleHandleW(None)
            wc = WNDCLASSW()
            wc.style = 0
            self._wndproc_ref = WNDPROC(self.wndproc)
            wc.lpfnWndProc = self._wndproc_ref
            wc.hInstance = hinst
            wc.lpszClassName = "NetSentinelWndClass"
            user32.RegisterClassW(byref(wc))
            self.hwnd = user32.CreateWindowExW(0, "NetSentinelWndClass", "网络哨兵",
                0, 0, 0, 0, 0, None, None, hinst, None)

            n = self.nid
            n.cbSize = ctypes.sizeof(NOTIFYICONDATAW)
            n.hWnd = self.hwnd
            n.uID = 1
            n.uFlags = NIF_MESSAGE | NIF_ICON | NIF_TIP
            n.uCallbackMessage = TRAY_MSG
            n.hIcon = self.hicons["yellow"]
            n.szTip = "网络哨兵：启动中…"
            if not shell32.Shell_NotifyIconW(NIM_ADD, byref(n)):
                log_line("ERROR 托盘图标创建失败")
                return

            self.worker = threading.Thread(target=self.work_loop, daemon=True)
            self.worker.start()
            log_line("START 网络哨兵已启动，间隔=%ss 静音=%s" % (
                self.cfg.get("interval_sec"), self.mute))

            msg = wintypes.MSG()
            while user32.GetMessageW(byref(msg), None, 0, 0) > 0:
                user32.TranslateMessage(byref(msg))
                user32.DispatchMessageW(byref(msg))
            log_line("STOP 网络哨兵已退出")

# ---------------- 入口 ----------------
def run_test():
    cfg = load_config()
    print("配置:", json.dumps(cfg, ensure_ascii=False))
    ok, details = detect(cfg)
    print("总体:", "正常" if ok else "异常")
    for k, (v, note) in details.items():
        print("  %-8s %-4s  %s" % (k, "OK" if v else "断", note))

def main():
    if "--test" in sys.argv:
        run_test()
        return
    if not IS_WIN:
        print("仅支持 Windows")
        return
    # 单实例保护
    if IS_WIN:
        import ctypes
        mutex = ctypes.windll.kernel32.CreateMutexW(None, False, "NetSentinelSingleton")
        if ctypes.windll.kernel32.GetLastError() == 183:  # ERROR_ALREADY_EXISTS
            sys.exit(0)
    cfg = load_config()
    TrayApp(cfg).run()

if __name__ == "__main__":
    main()
