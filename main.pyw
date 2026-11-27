"""
Token Charge — GLM Coding Plan (Lite) quota in the system tray.
Data: GET https://open.bigmodel.cn/api/monitor/usage/quota/limit (undocumented endpoint,
headers mirror the working open-source client Faith-yin/glm-usage-monitor).
Run: pythonw main.pyw   (or double-click)   Self-check: python main.pyw --selftest
"""

import ctypes
import ctypes.wintypes
import json
import os
import subprocess
import sys
import threading
import time
import webbrowser
import winreg
from datetime import datetime

import requests

# ── constants ───────────────────────────────────────────────
APP_DIR = os.path.dirname(os.path.abspath(__file__))
CONFIG_FILE = os.path.join(APP_DIR, "config.json")
CACHE_FILE = os.path.join(APP_DIR, "quota_cache.json")
API_URL = "https://open.bigmodel.cn/api/monitor/usage/quota/limit"
REFRESH_INTERVAL = 300          # 5 minutes, per user's choice
USAGE_PAGE = "https://www.bigmodel.cn/coding-plan/personal/usage"
AUTOSTART_NAME = "TokenChargeGLM"
THRESHOLDS = (80, 95)           # notify once per window at each threshold
GREEN, ORANGE, RED, GRAY = "#34C759", "#FF9500", "#FF3B30", "#9A9AA0"
# API (2026-11): type=CREDIT_LIMIT, unit 3=5h, 6=weekly; also has
# currentValue/usage/remaining in absolute points
METRICS = (("five", "CREDIT_LIMIT", 3, "5ч"), ("week", "CREDIT_LIMIT", 6, "Неделя"))

_state = {"five": None, "week": None, "error": "загрузка…", "cached": False}
_state_lock = threading.Lock()
_notified = {}                  # (metric, threshold) -> reset_ts of window already announced
_refresh_wake = threading.Event()
_icon = None

# ── pill window (long bar on the taskbar, next to the tray) ─
_PILL_W, _PILL_H = 132, 16
_PILL_CLASS = "TokenChargePill"
_PILL_BG = "#1E1E22"            # embedded mode corner fill (matches pill)
_pill_size = [_PILL_W, _PILL_H]
_pill_hwnd = None
_state_version = 0
_tray_hwnd = None


# ── config ──────────────────────────────────────────────────
def load_config():
    try:
        with open(CONFIG_FILE, encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return {}


def save_config(cfg):
    with open(CONFIG_FILE, "w", encoding="utf-8") as f:
        json.dump(cfg, f, indent=2, ensure_ascii=False)


# ── cache (shown when the API is unreachable) ───────────────
def save_cache(state):
    try:
        with open(CACHE_FILE, "w", encoding="utf-8") as f:
            json.dump({"ts": time.time(),
                       "five": state["five"], "week": state["week"]}, f)
    except Exception:
        pass


def load_cache():
    try:
        with open(CACHE_FILE, encoding="utf-8") as f:
            d = json.load(f)
        return d["five"], d["week"]
    except Exception:
        return None, None


# ── parsing / formatting (pure, covered by --selftest) ─────
def parse_limits(limits):
    """limits[] -> {key: {"pct": int, "reset": epoch_ms|None}}"""
    out = {key: None for key, _, _, _ in METRICS}
    for item in limits or []:
        for key, qtype, unit, _ in METRICS:
            if item.get("type") == qtype and item.get("unit") == unit:
                out[key] = {"pct": int(round(item.get("percentage", 0))),
                            "reset": item.get("nextResetTime"),
                            "used": item.get("currentValue"),
                            "total": item.get("usage")}
    return out


def human_reset(reset_ms):
    if not reset_ms:
        return ""
    diff = reset_ms / 1000 - time.time()
    if diff <= 0:
        return "сброшен"
    if diff < 3600:
        return f"{int(diff // 60)} мин"
    if diff < 86400:
        return f"{int(diff // 3600)} ч {int(diff % 3600 // 60)} мин"
    return f"{int(diff // 86400)} д {int(diff % 86400 // 3600)} ч"


def short_reset(reset_ms):
    if not reset_ms:
        return ""
    dt = datetime.fromtimestamp(reset_ms / 1000)
    return dt.strftime("%H:%M") if dt.date() == datetime.now().date() \
        else dt.strftime("%d.%m %H:%M")


def color_for(pct):
    if pct is None:
        return GRAY
    return RED if pct >= 95 else ORANGE if pct >= THRESHOLDS[0] else GREEN


# ── tray icon drawing ───────────────────────────────────────
# 3x5 pixel digits: tray slot is 16x16 px, any larger font turns to mush
_DIGITS_3X5 = {
    "0": "111101101101111", "1": "010110010010111", "2": "111001111100111",
    "3": "111001111001111", "4": "101101111001001", "5": "111100111001111",
    "6": "111100111101111", "7": "111001001010010", "8": "111101111101111",
    "9": "111101111001111", "-": "000000111000000",
}


def make_icon(five_pct, week_pct=None):
    """16x16 tray icon: two progress bars (top: 5h, bottom: weekly),
    5h percent as a crisp 3x5 pixel digit in the middle band."""
    from PIL import Image, ImageDraw
    S = 16
    img = Image.new("RGBA", (S, S), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)

    def bar(y, pct):
        d.rectangle([0, y, S - 1, y + 3], fill=(60, 60, 66, 220))
        if pct:
            w = max(2, round((S - 2) * min(100, pct) / 100))
            d.rectangle([0, y, w - 1, y + 3], fill=color_for(pct))

    bar(0, five_pct)
    bar(12, week_pct)

    text = "--" if five_pct is None else str(min(999, round(five_pct)))
    hexc = color_for(five_pct).lstrip("#")
    rgb = tuple(int(hexc[i:i + 2], 16) for i in (0, 2, 4)) + (255,)
    glyphs = [_DIGITS_3X5[c] for c in text]
    x0 = (S - (4 * len(glyphs) - 1)) // 2
    for gi, g in enumerate(glyphs):
        for i, bit in enumerate(g):
            if bit == "1":
                d.point((x0 + gi * 4 + i % 3, 6 + i // 3), fill=rgb)
    return img


# ── API ─────────────────────────────────────────────────────
def fetch_limits(api_key):
    resp = requests.get(API_URL, timeout=10, headers={
        "Authorization": api_key, "Content-Type": "application/json"})
    resp.raise_for_status()
    data = resp.json()
    limits = (data.get("data") or {}).get("limits") or data.get("limits")
    if data.get("success") is False or not limits:
        msg = data.get("msg") or "нет данных"
        if "身份验证" in str(msg):
            msg = "ключ отклонён (auth failed)"
        raise RuntimeError(str(msg)[:60])
    return limits


def do_refresh():
    global _state
    api_key = load_config().get("api_key", "").strip()
    with _state_lock:
        _state["cached"] = False
    if not api_key:
        with _state_lock:
            _state = {"five": None, "week": None, "error": "нет API-ключа", "cached": False}
        return
    try:
        parsed = parse_limits(fetch_limits(api_key))
    except requests.HTTPError as e:
        with _state_lock:
            _state["error"] = f"HTTP {e.response.status_code}" if e.response is not None else "HTTP"
        return
    except RuntimeError as e:
        with _state_lock:
            _state["error"] = str(e)
        return
    except Exception as e:
        five, week = load_cache()
        with _state_lock:
            if five is not None:
                _state = {"five": five, "week": week, "error": f"кэш ({type(e).__name__})",
                          "cached": True}
            else:
                _state["error"] = type(e).__name__
        return
    with _state_lock:
        _state = {**parsed, "error": "", "cached": False}
    save_cache(parsed)
    try:
        check_notifications()
    except Exception:
        pass


def check_notifications():
    with _state_lock:
        snapshot = {k: dict(_state[k]) if _state[k] else None for k in ("five", "week")}
    names = dict((key, label) for key, _, _, label in METRICS)
    for key, _, _, label in METRICS:
        m = snapshot[key]
        if not m:
            continue
        for th in THRESHOLDS:
            if m["pct"] < th:
                continue
            window = m["reset"]
            if _notified.get((key, th)) == window:
                continue
            _notified[(key, th)] = window
            _icon.notify(f"{label}-лимит израсходован на {m['pct']}%",
                         title="Token Charge")
            break  # one toast per metric per refresh


# ── refresh loop (background thread) ────────────────────────
def refresh_loop():
    global _state_version
    while True:
        do_refresh()
        update_tray()
        _state_version += 1
        _refresh_wake.wait(REFRESH_INTERVAL)
        _refresh_wake.clear()


def update_tray():
    if not _icon:
        return
    try:
        with _state_lock:
            five, week, error = _state["five"], _state["week"], _state["error"]
        five_pct = five["pct"] if five else None
        week_pct = week["pct"] if week else None
        _icon.icon = make_icon(five_pct, week_pct)
        _icon.title = tooltip_text()
        _icon.update_menu()
    except Exception:
        pass  # pystray may not be ready yet — next cycle retries


def tooltip_text():
    with _state_lock:
        five, week, error = _state["five"], _state["week"], _state["error"]
    if five is None and week is None:
        return f"GLM Coding Plan — {error}"[:128]
    parts = []
    for key, _, _, label in METRICS:
        m = five if key == "five" else week
        if m:
            value = f"{m['used']}/{m['total']}" if m.get("used") is not None else f"{m['pct']}%"
            r = short_reset(m["reset"])
            parts.append(f"{label}: {value} ({m['pct']}%)" + (f" · сброс {r}" if r else ""))
    text = "GLM Coding Plan\n" + "\n".join(parts)
    if error:
        text += f"\n[{error}]"
    return text[:128]


# ── autostart (HKCU Run) ────────────────────────────────────
def _run_key():
    return winreg.OpenKey(winreg.HKEY_CURRENT_USER,
                          r"Software\Microsoft\Windows\CurrentVersion\Run",
                          0, winreg.KEY_READ | winreg.KEY_SET_VALUE)


def is_autostart_enabled():
    try:
        with _run_key() as k:
            winreg.QueryValueEx(k, AUTOSTART_NAME)
        return True
    except OSError:
        return False


def set_autostart(enabled):
    exe = sys.executable
    if os.path.basename(exe).lower() == "python.exe":
        exe = os.path.join(os.path.dirname(exe), "pythonw.exe")
    value = f'"{exe}" "{os.path.abspath(__file__)}"'
    with _run_key() as k:
        if enabled:
            winreg.SetValueEx(k, AUTOSTART_NAME, 0, winreg.REG_SZ, value)
        else:
            try:
                winreg.DeleteValue(k, AUTOSTART_NAME)
            except OSError:
                pass


# ── menu actions ────────────────────────────────────────────
def on_refresh(icon, item):
    _refresh_wake.set()


def on_autostart(icon, item):
    set_autostart(not is_autostart_enabled())
    icon.update_menu()


def on_edit_key(icon, item):
    import tkinter as tk
    from tkinter import simpledialog
    root = tk.Tk()
    root.withdraw()
    key = simpledialog.askstring(
        "API-ключ", "API-ключ bigmodel.cn:", initialvalue=load_config().get("api_key", ""),
        parent=root)
    root.destroy()
    if key is not None:
        cfg = load_config()
        cfg["api_key"] = key.strip()
        save_config(cfg)
        _notified.clear()
        _refresh_wake.set()


def on_open_usage(icon, item):
    webbrowser.open(USAGE_PAGE)


def on_quit(icon, item):
    icon.stop()


def menu_label(key):
    def text(item):
        with _state_lock:
            m = _state[key]
        if not m:
            return {"five": "5ч: …", "week": "Неделя: …"}[key]
        value = f"{m['used']}/{m['total']}" if m.get("used") is not None else f"{m['pct']}%"
        r = human_reset(m["reset"])
        name = dict((k, label) for k, _, _, label in METRICS)[key]
        return f"{name}: {value} ({m['pct']}%)" + (f" · сброс через {r}" if r else "")
    return text


def build_menu():
    import pystray
    return pystray.Menu(
        pystray.MenuItem(menu_label("five"), None, enabled=False),
        pystray.MenuItem(menu_label("week"), None, enabled=False),
        pystray.Menu.SEPARATOR,
        pystray.MenuItem("Обновить", on_refresh),
        pystray.MenuItem("Автозапуск с Windows", on_autostart,
                         checked=lambda item: is_autostart_enabled()),
        pystray.MenuItem("Ввести API-ключ…", on_edit_key),
        pystray.MenuItem("Открыть страницу расхода", on_open_usage),
        pystray.Menu.SEPARATOR,
        pystray.MenuItem("Выход", on_quit),
    )


# ── self-check: python main.pyw --selftest ──────────────────
def selftest():
    limits = [
        {"type": "CREDIT_LIMIT", "unit": 6, "percentage": 12.4, "usage": 10000,
         "currentValue": 1240, "nextResetTime": 1_700_000_000_000},
        {"type": "CREDIT_LIMIT", "unit": 3, "percentage": 34.6, "usage": 2000,
         "currentValue": 692, "nextResetTime": None},
        {"type": "TIME_LIMIT", "unit": 5, "percentage": 50},  # MCP — must be ignored
    ]
    p = parse_limits(limits)
    assert p["five"] == {"pct": 35, "reset": None, "used": 692, "total": 2000}, p
    assert p["week"]["pct"] == 12 and p["week"]["total"] == 10000, p
    assert parse_limits([]) == {"five": None, "week": None}
    now = time.time() * 1000
    assert human_reset(now + 90 * 1000) == "1 мин"
    assert human_reset(now + 2 * 3600 * 1000 + 15 * 60 * 1000).startswith("2 ч")
    assert human_reset(now + 3 * 86400 * 1000).startswith("3 д")
    assert human_reset(None) == ""
    assert color_for(None) == GRAY
    assert color_for(10) == GREEN and color_for(80) == ORANGE and color_for(95) == RED
    print("selftest OK")


def make_pill(five, week):
    """Long bar: two progress rows with labels and percents, rendered 2x."""
    from PIL import Image, ImageDraw, ImageFont
    S = 2
    W, H = _pill_size[0] * S, _pill_size[1] * S
    img = Image.new("RGBA", (W, H), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)
    d.rounded_rectangle([0, 0, W - 1, H - 1], radius=H // 2 - 1,
                        fill=(30, 30, 34, 255), outline=(74, 74, 80, 255), width=S)
    try:
        font = ImageFont.truetype("segoeuib.ttf", 24)
    except OSError:
        font = ImageFont.load_default()
    rowh = H // 2
    for i, (label, m) in enumerate((("5ч", five), ("Н", week))):
        cy = i * rowh + rowh // 2
        pct = m["pct"] if m else None
        hexc = color_for(pct).lstrip("#")
        rgb = tuple(int(hexc[j:j + 2], 16) for j in (0, 2, 4))
        d.text((5 * S, cy), label, font=font, fill=(226, 226, 230), anchor="lm")
        bx0, bx1 = 26 * S, W - 34 * S
        d.rounded_rectangle([bx0, cy - 5, bx1, cy + 5], radius=4,
                            fill=(58, 58, 64, 255))
        if pct:
            bw = max(2 * S, int((bx1 - bx0 - 2 * S) * min(100, pct) / 100))
            d.rounded_rectangle([bx0 + S, cy - 3, bx0 + S + bw, cy + 3],
                                radius=3, fill=rgb + (255,))
        d.text((W - 6 * S, cy), f"{pct}%" if m else "--",
               font=font, fill=rgb + (255,), anchor="rm")
    return img.resize(tuple(_pill_size), Image.LANCZOS)


def _log(msg):
    try:
        with open(os.path.join(APP_DIR, "debug_pill.txt"), "a", encoding="utf-8") as f:
            f.write(f"{time.strftime('%H:%M:%S')} {msg}\n")
    except Exception:
        pass


def dock_rect():
    """Pill rect on the taskbar band, flush left of the system tray
    (screen coords, physical px). Also refreshes _pill_size."""
    global _pill_size
    from ctypes import wintypes
    u = ctypes.windll.user32
    tb, nr = wintypes.RECT(), wintypes.RECT()
    tray = u.FindWindowW("Shell_TrayWnd", None)
    th = 48
    if tray and u.GetWindowRect(tray, ctypes.byref(tb)):
        th = tb.bottom - tb.top
    h = min(36, th - 12)
    w = round(_PILL_W * h / _PILL_H)
    _pill_size = [w, h]
    x = tb.right - w - 300
    notify = u.FindWindowExW(tray, None, "TrayNotifyWnd", None)
    if notify and u.GetWindowRect(notify, ctypes.byref(nr)):
        x = nr.left - w - 6
    return x, tb.top + (th - h) // 2, w, h


_WNDPROC = ctypes.WINFUNCTYPE(
    ctypes.c_longlong, ctypes.wintypes.HWND, ctypes.wintypes.UINT,
    ctypes.wintypes.WPARAM, ctypes.wintypes.LPARAM)

# windll defaults truncate LPARAM/WPARAM to signed 32-bit — declare properly
ctypes.windll.user32.DefWindowProcW.argtypes = [
    ctypes.wintypes.HWND, ctypes.wintypes.UINT,
    ctypes.wintypes.WPARAM, ctypes.wintypes.LPARAM]
ctypes.windll.user32.DefWindowProcW.restype = ctypes.c_longlong


class _WNDCLASSW(ctypes.Structure):
    _fields_ = [("style", ctypes.wintypes.UINT),
                ("lpfnWndProc", _WNDPROC),
                ("cbClsExtra", ctypes.c_int), ("cbWndExtra", ctypes.c_int),
                ("hInstance", ctypes.wintypes.HINSTANCE),
                ("hIcon", ctypes.wintypes.HICON),
                ("hCursor", ctypes.wintypes.HANDLE),
                ("hbrBackground", ctypes.wintypes.HANDLE),
                ("lpszMenuName", ctypes.wintypes.LPCWSTR),
                ("lpszClassName", ctypes.wintypes.LPCWSTR)]


class _BMIH(ctypes.Structure):
    _fields_ = [("biSize", ctypes.wintypes.DWORD), ("biWidth", ctypes.wintypes.LONG),
                ("biHeight", ctypes.wintypes.LONG), ("biPlanes", ctypes.wintypes.WORD),
                ("biBitCount", ctypes.wintypes.WORD),
                ("biCompression", ctypes.wintypes.DWORD),
                ("biSizeImage", ctypes.wintypes.DWORD),
                ("biXPelsPerMeter", ctypes.wintypes.LONG),
                ("biYPelsPerMeter", ctypes.wintypes.LONG),
                ("biClrUsed", ctypes.wintypes.DWORD),
                ("biClrImportant", ctypes.wintypes.DWORD)]


class _SIZE(ctypes.Structure):
    _fields_ = [("cx", ctypes.wintypes.LONG), ("cy", ctypes.wintypes.LONG)]


class _BLENDFUNCTION(ctypes.Structure):
    _fields_ = [("BlendOp", ctypes.wintypes.BYTE), ("BlendFlags", ctypes.wintypes.BYTE),
                ("SourceConstantAlpha", ctypes.wintypes.BYTE),
                ("AlphaFormat", ctypes.wintypes.BYTE)]


ctypes.windll.user32.UpdateLayeredWindow.argtypes = [
    ctypes.wintypes.HWND, ctypes.wintypes.HDC,
    ctypes.POINTER(ctypes.wintypes.POINT), ctypes.POINTER(_SIZE),
    ctypes.wintypes.HDC, ctypes.POINTER(ctypes.wintypes.POINT),
    ctypes.wintypes.COLORREF, ctypes.POINTER(_BLENDFUNCTION),
    ctypes.wintypes.DWORD]
ctypes.windll.user32.UpdateLayeredWindow.restype = ctypes.wintypes.BOOL

_ULW_logged = False


def _pill_wndproc(hwnd, msg, wp, lp):
    if msg == 0x0203:                                    # WM_LBUTTONDBLCLK
        on_open_usage(None, None)
        return 0
    return ctypes.windll.user32.DefWindowProcW(hwnd, msg, wp, lp)


def _pill_refresh_image(x, y):
    """Push the pill image as a layered-window surface at (x, y), physical px."""
    global _ULW_logged
    from PIL import Image, ImageChops
    from ctypes import wintypes
    with _state_lock:
        five = dict(_state["five"]) if _state["five"] else None
        week = dict(_state["week"]) if _state["week"] else None
    img = make_pill(five, week)
    w, h = img.size
    a = img.getchannel("A")
    r, g, b = img.split()[:3]
    # UpdateLayeredWindow wants premultiplied BGRA, top-down
    prem = Image.merge("RGBA", (ImageChops.multiply(b, a),
                                ImageChops.multiply(g, a),
                                ImageChops.multiply(r, a), a))
    u = ctypes.windll.user32
    gd = ctypes.windll.gdi32
    hdcScreen = u.GetDC(None)
    hdcmem = gd.CreateCompatibleDC(hdcScreen)
    bmi = _BMIH(ctypes.sizeof(_BMIH), w, -h, 1, 32, 0, 0, 0, 0, 0, 0)
    bits = ctypes.c_void_p()
    hbm = gd.CreateDIBSection(hdcScreen, ctypes.byref(bmi), 0,
                              ctypes.byref(bits), None, 0)
    ctypes.memmove(bits, prem.tobytes(), w * h * 4)
    old = gd.SelectObject(hdcmem, hbm)
    ok = u.UpdateLayeredWindow(
        _pill_hwnd, hdcScreen, ctypes.byref(wintypes.POINT(x, y)),
        ctypes.byref(_SIZE(w, h)), hdcmem, ctypes.byref(wintypes.POINT(0, 0)),
        0, ctypes.byref(_BLENDFUNCTION(0, 0, 255, 1)), 2)      # ULW_ALPHA
    if not _ULW_logged:
        _ULW_logged = True
        _log(f"pill: layered surface at ({x},{y}) {w}x{h} ok={bool(ok)}")
    gd.SelectObject(hdcmem, old)
    gd.DeleteObject(hbm)
    gd.DeleteDC(hdcmem)
    u.ReleaseDC(None, hdcScreen)


def _pill_create(x, y, w, h):
    """Top-level layered overlay: noactivate + toolwindow + topmost."""
    from ctypes import wintypes
    return ctypes.windll.user32.CreateWindowExW(
        0x80000 | 0x8000000 | 0x80 | 0x8,     # layered|noactivate|tool|topmost
        _PILL_CLASS, "", 0x80000000 | 0x10000000,
        x, y, w, h, None, None,
        ctypes.windll.kernel32.GetModuleHandleW(None), None)


def pill_thread():
    """Owns the pill: a top-level layered window pinned over the taskband.
    Embedding as a child of Shell_TrayWnd can't ever be seen: Win11
    composites the taskbar's XAML island above all classic GDI children."""
    global _pill_hwnd
    from ctypes import wintypes
    u = ctypes.windll.user32
    hinst = ctypes.windll.kernel32.GetModuleHandleW(None)
    wndproc = _WNDPROC(_pill_wndproc)
    wc = _WNDCLASSW()
    wc.style = 0x0008                       # CS_DBLCLKS
    wc.lpfnWndProc = wndproc
    wc.hInstance = hinst
    wc.lpszClassName = _PILL_CLASS
    u.RegisterClassW(ctypes.byref(wc))
    x, y, w, h = dock_rect()
    _pill_hwnd = _pill_create(x, y, w, h)
    _log(f"pill: overlay at ({x},{y}) {w}x{h}")
    _pill_refresh_image(x, y)
    version = -1
    m = wintypes.MSG()
    ticks = 0
    cname = ctypes.create_unicode_buffer(64)
    while True:
        try:
            while u.PeekMessageW(ctypes.byref(m), 0, 0, 0, 1):
                u.TranslateMessage(ctypes.byref(m))
                u.DispatchMessageW(ctypes.byref(m))
            time.sleep(0.05)
            ticks += 1
            nx, ny, nw, nh = dock_rect()
            with _state_lock:
                ver = _state_version
            if (nx, ny, nw, nh) != (x, y, w, h) or ver != version:
                if (nx, ny) != (x, y):
                    _log(f"pill: re-dock ({x},{y}) -> ({nx},{ny})")
                x, y, w, h = nx, ny, nw, nh
                version = ver
                _pill_refresh_image(x, y)
            # tray clicks make the taskbar jump above us in the topmost band
            # (SetWindowBand needs UIAccess — the cure is a fresh window)
            if ticks % 40 == 0 and u.IsWindowVisible(_pill_hwnd):
                u.GetClassNameW(u.WindowFromPoint(
                    wintypes.POINT(x + w // 2, y + h // 2)), cname, 64)
                if cname.value == "Shell_TrayWnd":
                    _log("pill: buried by taskbar — recreate")
                    u.DestroyWindow(_pill_hwnd)
                    _pill_hwnd = _pill_create(x, y, w, h)
                    _pill_refresh_image(x, y)
        except Exception as e:
            _log(f"pill loop crash: {e!r}")
            time.sleep(1)


def tray_watch():
    """Explorer restart kills the tray icon and the pill — the only
    cure is a fresh process (it re-adds both)."""
    u = ctypes.windll.user32
    while True:
        time.sleep(5)
        if not u.IsWindow(_tray_hwnd) or not u.IsWindow(_pill_hwnd):
            _log("watch: taskbar or pill lost — relaunch")
            _restart()


def _restart():
    _log("restart: relaunching")
    subprocess.Popen([sys.executable, os.path.abspath(__file__)])
    os._exit(0)


# ── main ────────────────────────────────────────────────────
def _set_dpi_aware():
    try:
        ctypes.windll.shcore.SetProcessDpiAwareness(2)
    except Exception:
        ctypes.windll.user32.SetProcessDPIAware()


def main():
    global _icon, _tray_hwnd
    import pystray

    _set_dpi_aware()
    _tray_hwnd = ctypes.windll.user32.FindWindowW("Shell_TrayWnd", None)
    five, week = load_cache()
    if five is not None:
        with _state_lock:
            _state = {"five": five, "week": week, "error": "кэш", "cached": True}

    _icon = pystray.Icon("TokenCharge", icon=make_icon(None, None),
                         title="GLM Coding Plan", menu=build_menu())
    threading.Thread(target=_icon.run, daemon=True).start()
    threading.Thread(target=refresh_loop, daemon=True).start()
    threading.Thread(target=pill_thread, daemon=True).start()
    threading.Thread(target=tray_watch, daemon=True).start()

    _icon.run()      # pystray loop on the main thread; daemons die with it
    os._exit(0)


if __name__ == "__main__":
    if "--selftest" in sys.argv:
        selftest()
    else:
        main()
