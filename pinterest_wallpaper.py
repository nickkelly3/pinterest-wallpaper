"""Pinterest Wallpaper: turns your Pinterest home feed into a desktop collage, refreshed daily.

Commands (run with `py pinterest_wallpaper.py <command>`):
    install    One-time setup: private Python env, Pinterest login, first collage, daily task,
               tray icon.
    run        Make a fresh collage now and set it as the wallpaper.
    tray       The tray-icon control panel (starts automatically when you sign in).
    login      Log in to Pinterest again (only needed if the login expires).
    restore    Put your original wallpaper back.
    uninstall  Remove the daily task and tray icon, and restore your original wallpaper.

Everything lives in %USERPROFILE%\\PinterestWallpaper (log.txt is there too).
"""
from __future__ import annotations

import argparse
import base64
import ctypes
import datetime as dt
import json
import logging
import os
import random
import re
import shutil
import subprocess
import sys
import time
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from pathlib import Path

APP_NAME = "PinterestWallpaper"
TASK_NAME = "Pinterest Wallpaper"
TRAY_TASK_NAME = "Pinterest Wallpaper Tray"
# Kept in the user folder rather than AppData: packaged (MSIX) apps get their AppData writes
# redirected into a private sandbox, which the scheduled task would never see.
APP_DIR = Path.home() / APP_NAME
PROFILE_DIR = APP_DIR / "browser-profile"  # separate browser profile that holds only the Pinterest login
PINS_DIR = APP_DIR / "pins"
MANIFEST = PINS_DIR / "manifest.json"  # the latest pins in feed order, with their text scores
WALL_DIR = APP_DIR / "wallpapers"
VENV_DIR = APP_DIR / "venv"
INSTALLED_SCRIPT = APP_DIR / "pinterest_wallpaper.py"
CONFIG_FILE = APP_DIR / "config.json"
LOG_FILE = APP_DIR / "log.txt"

HOME_URL = "https://www.pinterest.com/"
LOGIN_URL = "https://www.pinterest.com/login/"
DEPENDENCIES = [
    "playwright>=1.49", "pillow>=10", "pystray>=0.19",
    # Windows' built-in OCR, used to spot text-heavy pins
    "winrt-runtime", "winrt-Windows.Foundation", "winrt-Windows.Foundation.Collections",
    "winrt-Windows.Globalization", "winrt-Windows.Graphics.Imaging", "winrt-Windows.Media.Ocr",
    "winrt-Windows.Storage", "winrt-Windows.Storage.Streams",
]

BACKGROUND = (18, 18, 18)
KEEP_WALLPAPERS = 7
GUI = sys.stdout is None  # True under pythonw.exe (Task Scheduler, tray): no console to print to

TEXT_LEVELS = {  # setting value -> label in the tray menu
    "all": "Show all",
    "fewer": "Hide long text posts",
    "none": "Hide anything with text",
}
DEFAULT_SETTINGS = {"text_posts": "fewer", "keep_icons_clear": True, "paused": False}

# Pin images look like https://i.pinimg.com/236x/ab/cd/ef/abcdef....jpg. Avatars use sizes like
# 75x75_RS, so requiring a plain "<n>x" size filters them out.
PIN_URL = re.compile(
    r"^https://i\.pinimg\.com/(?:\d+x|originals)/(?P<path>(?:[^/?#]+/)*[^/?#]+\.(?:jpe?g|png|webp|gif))",
    re.I,
)

# One entry per feed card. Ads are recognised by how they link, not only by their label: in
# Dec 2026 Pinterest stopped putting "Sponsored" in the card text, but every ad still links
# straight to the advertiser's site, while ordinary pins link to their own /pin/<id>/ page.
COLLECT_JS = r"""
() => [...document.querySelectorAll('[data-grid-item]')].map(card => {
  const links = [...card.querySelectorAll('a[href]')].map(a => {
    try { return new URL(a.getAttribute('href'), location.href); } catch (e) { return null; }
  }).filter(Boolean);
  const onPinterest = u => /(^|\.)pinterest\.[a-z.]+$/i.test(u.hostname) || u.hostname === 'pin.it';
  const labelled = /\b(promoted|sponsored)\b/i.test(card.innerText || '');
  const outbound = links.some(u => !onPinterest(u));
  const pinPage = links.some(u => onPinterest(u) && /^\/pin\/\d+/.test(u.pathname));
  return {
    srcs: [...card.querySelectorAll('img[src*="i.pinimg.com"]')].map(img => img.currentSrc || img.src),
    ad: labelled || outbound || !pinPage,
  };
})
"""

log = logging.getLogger(APP_NAME)


class LoginRequired(Exception):
    pass


class AlreadyRunning(Exception):
    pass


# ---------------------------------------------------------------- helpers

def setup_logging() -> None:
    APP_DIR.mkdir(parents=True, exist_ok=True)
    if LOG_FILE.exists() and LOG_FILE.stat().st_size > 1_000_000:
        LOG_FILE.replace(LOG_FILE.with_name("log.old.txt"))
    handlers: list[logging.Handler] = [logging.FileHandler(LOG_FILE, encoding="utf-8")]
    if not GUI:
        handlers.append(logging.StreamHandler(sys.stdout))
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s", handlers=handlers)


def load_config() -> dict:
    try:
        return json.loads(CONFIG_FILE.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def save_config(cfg: dict) -> None:
    CONFIG_FILE.write_text(json.dumps(cfg, indent=2), encoding="utf-8")


def get_settings(cfg: dict | None = None) -> dict:
    """User settings (changed from the tray menu), with defaults filled in."""
    cfg = load_config() if cfg is None else cfg
    return {**DEFAULT_SETTINGS, **cfg.get("settings", {})}


def change_setting(key: str, value) -> None:
    cfg = load_config()
    cfg.setdefault("settings", {})[key] = value
    save_config(cfg)


def message_box(text: str, ok_cancel: bool = False) -> bool:
    flags = 0x40 | 0x10000 | 0x40000 | (0x1 if ok_cancel else 0)  # info icon, foreground, topmost
    return ctypes.windll.user32.MessageBoxW(None, text, TASK_NAME, flags) == 1  # IDOK


@contextmanager
def single_instance():
    import msvcrt

    f = open(APP_DIR / "run.lock", "a+")
    f.seek(0)
    try:
        msvcrt.locking(f.fileno(), msvcrt.LK_NBLCK, 1)
    except OSError:
        f.close()
        raise AlreadyRunning()
    try:
        yield
    finally:
        try:
            f.seek(0)
            msvcrt.locking(f.fileno(), msvcrt.LK_UNLCK, 1)
        except OSError:
            pass
        f.close()


def screen_size() -> tuple[int, int]:
    try:
        ctypes.windll.shcore.SetProcessDpiAwareness(2)  # report real pixels, not scaled ones
    except Exception:
        try:
            ctypes.windll.user32.SetProcessDPIAware()
        except Exception:
            pass
    user32 = ctypes.windll.user32
    return user32.GetSystemMetrics(0), user32.GetSystemMetrics(1)


def desktop_icon_rects() -> list[tuple[int, int, int, int]]:
    """Screen rectangles (icon + label) of the desktop icons; [] if they're hidden or unreadable.

    The icons are items in a list view owned by explorer.exe. LVM_GETITEMRECT writes its answer
    into a RECT that has to live in explorer's memory, so we reserve a zero-filled block there
    (zero = LVIR_BOUNDS, "icon and label"), let explorer fill one RECT per icon, and read it back.
    Call screen_size() first so the coordinates are real pixels.
    """
    from ctypes import wintypes

    user32 = ctypes.WinDLL("user32")  # private instances: argtypes below don't leak elsewhere
    kernel32 = ctypes.WinDLL("kernel32")
    user32.FindWindowW.restype = wintypes.HWND
    user32.FindWindowExW.restype = wintypes.HWND
    user32.FindWindowExW.argtypes = [wintypes.HWND, wintypes.HWND, wintypes.LPCWSTR, wintypes.LPCWSTR]
    user32.SendMessageW.restype = ctypes.c_ssize_t
    user32.SendMessageW.argtypes = [wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
    kernel32.OpenProcess.restype = wintypes.HANDLE
    kernel32.VirtualAllocEx.restype = ctypes.c_void_p
    kernel32.VirtualAllocEx.argtypes = [wintypes.HANDLE, ctypes.c_void_p, ctypes.c_size_t, wintypes.DWORD,
                                        wintypes.DWORD]
    kernel32.VirtualFreeEx.argtypes = [wintypes.HANDLE, ctypes.c_void_p, ctypes.c_size_t, wintypes.DWORD]
    kernel32.ReadProcessMemory.argtypes = [wintypes.HANDLE, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_size_t,
                                           ctypes.c_void_p]
    kernel32.CloseHandle.argtypes = [wintypes.HANDLE]

    # The icons sit in SHELLDLL_DefView, under Progman or (after some wallpaper changes) a WorkerW.
    defview = user32.FindWindowExW(user32.FindWindowW("Progman", None), None, "SHELLDLL_DefView", None)
    worker = None
    while not defview:
        worker = user32.FindWindowExW(None, worker, "WorkerW", None)
        if not worker:
            return []
        defview = user32.FindWindowExW(worker, None, "SHELLDLL_DefView", None)
    view = user32.FindWindowExW(defview, None, "SysListView32", None)
    if not view or not user32.IsWindowVisible(view):  # "Show desktop icons" is off
        return []
    count = user32.SendMessageW(view, 0x1004, 0, 0)  # LVM_GETITEMCOUNT
    if count <= 0:
        return []

    pid = wintypes.DWORD()
    user32.GetWindowThreadProcessId(view, ctypes.byref(pid))
    process = kernel32.OpenProcess(0x0008 | 0x0010, False, pid.value)  # VM_OPERATION | VM_READ
    if not process:
        return []
    rects = (wintypes.RECT * count)()
    try:
        remote = kernel32.VirtualAllocEx(process, None, ctypes.sizeof(rects), 0x3000, 0x04)  # commit, RW
        if not remote:
            return []
        try:
            for i in range(count):
                user32.SendMessageW(view, 0x100E, i, remote + i * ctypes.sizeof(wintypes.RECT))  # LVM_GETITEMRECT
            if not kernel32.ReadProcessMemory(process, remote, rects, ctypes.sizeof(rects), None):
                return []
        finally:
            kernel32.VirtualFreeEx(process, remote, 0, 0x8000)  # MEM_RELEASE
    finally:
        kernel32.CloseHandle(process)

    origin = wintypes.POINT(0, 0)
    user32.ClientToScreen(view, ctypes.byref(origin))
    return [(r.left + origin.x, r.top + origin.y, r.right + origin.x, r.bottom + origin.y)
            for r in rects if r.right > r.left]


# ---------------------------------------------------------------- browser

BROWSERS = [  # (exe name, folder under Program Files), in order of preference
    ("chrome.exe", Path("Google") / "Chrome" / "Application"),
    ("msedge.exe", Path("Microsoft") / "Edge" / "Application"),
]


def find_browser() -> Path:
    """Google Chrome if installed, otherwise Microsoft Edge."""
    import winreg

    for exe, folder in BROWSERS:
        for hive in (winreg.HKEY_CURRENT_USER, winreg.HKEY_LOCAL_MACHINE):
            for key in (rf"SOFTWARE\Microsoft\Windows\CurrentVersion\App Paths\{exe}",
                        rf"SOFTWARE\WOW6432Node\Microsoft\Windows\CurrentVersion\App Paths\{exe}"):
                try:
                    with winreg.OpenKey(hive, key) as k:
                        path = Path(winreg.QueryValue(k, None).strip('"'))
                    if path.is_file():
                        return path
                except OSError:
                    pass
        for base in (os.environ.get("ProgramFiles"), os.environ.get("ProgramFiles(x86)"),
                     os.environ.get("LOCALAPPDATA")):
            if base and (p := Path(base) / folder / exe).is_file():
                return p
    raise RuntimeError("Neither Google Chrome nor Microsoft Edge was found; one is needed to read your feed.")


def browser_name(exe: Path) -> str:
    return "Microsoft Edge" if exe.name.lower() == "msedge.exe" else "Google Chrome"


def browser_major_version(exe: Path) -> str:
    versions = [d.name for d in exe.parent.iterdir() if re.fullmatch(r"\d+(?:\.\d+){3}", d.name)]
    if not versions:
        return "140"
    return max(versions, key=lambda v: tuple(map(int, v.split(".")))).split(".")[0]


def open_browser(p):
    """Headless Chrome/Edge using the app's own profile (where the Pinterest login is stored)."""
    exe = find_browser()
    major = browser_major_version(exe)
    user_agent = (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) "
        f"Chrome/{major}.0.0.0 Safari/537.36"
    )
    if exe.name.lower() == "msedge.exe":
        user_agent += f" Edg/{major}.0.0.0"
    return p.chromium.launch_persistent_context(
        str(PROFILE_DIR),
        executable_path=str(exe),
        headless=True,
        viewport={"width": 1600, "height": 1000},
        user_agent=user_agent,
        args=["--disable-blink-features=AutomationControlled", "--no-first-run"],
        ignore_default_args=["--enable-automation"],
    )


def is_logged_in(ctx) -> bool:
    return any(
        c["name"] == "_auth" and c["value"] == "1" and "pinterest" in c["domain"]
        for c in ctx.cookies()
    )


def goto_home(page) -> None:
    for attempt in range(3):
        try:
            page.goto(HOME_URL, wait_until="domcontentloaded", timeout=60_000)
            page.wait_for_timeout(2500)
            return
        except Exception as e:  # network hiccup right after wake/logon
            if attempt == 2:
                raise
            log.warning("Loading Pinterest failed (%s); retrying.", e)
            time.sleep(15 * (attempt + 1))


def profile_in_use() -> bool:
    lock = PROFILE_DIR / "lockfile"  # Chrome/Edge hold this open exclusively while running
    if not lock.exists():
        return False
    try:
        with open(lock, "a"):
            return False
    except PermissionError:
        return True


def check_login() -> bool:
    from playwright.sync_api import sync_playwright

    with sync_playwright() as p:
        ctx = open_browser(p)
        try:
            page = ctx.pages[0] if ctx.pages else ctx.new_page()
            goto_home(page)
            return is_logged_in(ctx)
        finally:
            ctx.close()


def do_login() -> bool:
    """Open a normal (not automated) browser window so any login method works, incl. Google/Apple."""
    exe = find_browser()
    PROFILE_DIR.mkdir(parents=True, exist_ok=True)
    while profile_in_use():
        time.sleep(1)
    if not GUI:
        print(f"\nA {browser_name(exe)} window is opening on Pinterest's login page.")
        print("Log in there, and once you can see your home feed, CLOSE that window to continue.\n")
    proc = subprocess.Popen([
        str(exe), f"--user-data-dir={PROFILE_DIR}", "--no-first-run",
        "--no-default-browser-check", "--new-window", LOGIN_URL,
    ])
    proc.wait()
    while profile_in_use():
        time.sleep(1)
    ok = check_login()
    log.info("Pinterest login %s.", "confirmed" if ok else "NOT detected")
    if GUI and not ok:
        message_box("Pinterest login wasn't detected, so the wallpaper wasn't updated.")
    return ok


def fetch_feed(target: int) -> list[str]:
    """Return image paths (the part after the size folder) of pins on the home feed, in feed order."""
    from playwright.sync_api import sync_playwright

    pins: dict[str, None] = {}
    ads = set()
    with sync_playwright() as p:
        ctx = open_browser(p)
        try:
            page = ctx.pages[0] if ctx.pages else ctx.new_page()
            goto_home(page)
            if not is_logged_in(ctx):
                raise LoginRequired()
            page.wait_for_selector('[data-grid-item] img[src*="i.pinimg.com"]', timeout=45_000)
            idle = 0
            for _ in range(80):
                before = len(pins)
                for card in page.evaluate(COLLECT_JS):
                    # first real pin image only: carousels hold several slides of one pin,
                    # and small avatar images don't match PIN_URL
                    m = next((m for m in map(PIN_URL.match, card["srcs"]) if m), None)
                    if not m:
                        continue
                    if card["ad"]:
                        ads.add(m["path"])
                    elif m["path"] not in ads:
                        pins.setdefault(m["path"], None)
                if len(pins) >= target:
                    break
                idle = idle + 1 if len(pins) == before else 0
                if idle >= 6:
                    break
                page.evaluate("window.scrollBy(0, window.innerHeight * 0.85)")
                page.wait_for_timeout(1300)
        finally:
            ctx.close()
    log.info("Collected %d pins from the home feed (skipped %d ads).", len(pins), len(ads))
    if not ads and len(pins) >= 40:
        # Home feeds normally carry 10-40% ads, so none at all means Pinterest changed its page
        log.warning("No ads were detected. Pinterest may have changed how it marks ads, "
                    "so some may get into the collage; COLLECT_JS needs a look.")
    return list(pins)[:target]


# ---------------------------------------------------------------- images

def download_pins(paths: list[str]) -> list[Path]:
    shutil.rmtree(PINS_DIR, ignore_errors=True)
    PINS_DIR.mkdir(parents=True, exist_ok=True)

    def get(job: tuple[int, str]) -> Path | None:
        i, path = job
        dest = PINS_DIR / f"{i:03d}_{Path(path).name}"
        for size in ("736x", "564x", "474x", "236x"):
            req = urllib.request.Request(
                f"https://i.pinimg.com/{size}/{path}",
                headers={"User-Agent": "Mozilla/5.0", "Referer": HOME_URL},
            )
            try:
                with urllib.request.urlopen(req, timeout=30) as r:
                    dest.write_bytes(r.read())
                return dest
            except Exception:
                continue
        log.warning("Could not download %s", path)
        return None

    with ThreadPoolExecutor(max_workers=8) as pool:
        results = list(pool.map(get, enumerate(paths)))
    return [r for r in results if r]


def text_scores(files: list[Path]) -> dict[str, tuple[int, float]]:
    """{file name: (word count, share of the image covered by words)} via Windows' built-in OCR.

    Returns {} if OCR isn't available, in which case nothing gets filtered out.
    """
    try:
        import asyncio

        from winrt.windows.graphics.imaging import BitmapDecoder
        from winrt.windows.media.ocr import OcrEngine
        from winrt.windows.storage import FileAccessMode, StorageFile
    except ImportError:
        log.warning("Windows OCR packages aren't installed; text posts won't be filtered.")
        return {}

    async def score_all() -> dict[str, tuple[int, float]]:
        engine = OcrEngine.try_create_from_user_profile_languages()
        if engine is None:
            log.warning("No OCR language is installed in Windows; text posts won't be filtered.")
            return {}
        scores = {}
        for f in files:
            try:
                stream = await (await StorageFile.get_file_from_path_async(str(f))).open_async(FileAccessMode.READ)
                bitmap = await (await BitmapDecoder.create_async(stream)).get_software_bitmap_async()
                result = await engine.recognize_async(bitmap)
                words = [w for line in result.lines for w in line.words]
                area = sum(w.bounding_rect.width * w.bounding_rect.height for w in words)
                scores[f.name] = (len(words), area / (bitmap.pixel_width * bitmap.pixel_height))
            except Exception as e:  # unusual image format etc.: just don't score it
                log.debug("OCR skipped %s: %s", f.name, e)
        return scores

    return asyncio.run(score_all())


def too_much_text(words: int, coverage: float, level: str) -> bool:
    # Measured on a real feed: text posts (essays, tweets, Tumblr screenshots, book quotes) have
    # 20+ words covering 10-30% of the image; memes and captioned photos have 2-11 words; art and
    # comics can have 20+ tiny words but under 2% coverage; photos are usually 0-1 (logos, noise).
    long_read = words >= 20 and coverage >= 0.05
    if level == "fewer":
        return long_read
    if level == "none":
        return long_read or (words >= 5 and coverage >= 0.02) or (words >= 2 and coverage >= 0.15)
    return False


def load_manifest() -> list[dict] | None:
    try:
        pins = json.loads(MANIFEST.read_text(encoding="utf-8"))["pins"]
    except (OSError, ValueError, KeyError):
        return None
    pins = [p for p in pins if (PINS_DIR / p["file"]).is_file()]
    return pins or None


def rounded_mask(size: tuple[int, int], radius: int):
    from PIL import Image, ImageDraw

    s = 3  # draw large then shrink, for smooth corners
    big = Image.new("L", (size[0] * s, size[1] * s), 0)
    ImageDraw.Draw(big).rounded_rectangle((0, 0, big.width - 1, big.height - 1), radius * s, fill=255)
    return big.resize(size, Image.LANCZOS)


def build_collage(files: list[Path], width: int, height: int, columns: int | None = None,
                  keep_clear: list[tuple[int, int, int, int]] = ()):
    """Pinterest-style masonry: each pin goes into the shortest column; columns start staggered.

    No pin is placed over a `keep_clear` rectangle (the desktop icons), so those stay on the
    plain dark background and remain easy to read.
    """
    from PIL import Image, ImageOps

    cols = columns or max(3, round(width / (height / 4.2)))
    gutter = max(4, round(height / 110))
    radius = max(6, round(height / 60))
    col_w = (width - gutter * (cols + 1)) // cols
    left = (width - (col_w * cols + gutter * (cols - 1))) // 2

    tiles = []
    for f in files:
        try:
            with Image.open(f) as im:
                im = ImageOps.exif_transpose(im)
                if im.mode in ("RGBA", "LA", "P", "PA"):
                    im = im.convert("RGBA")
                    flat = Image.new("RGB", im.size, (255, 255, 255))
                    flat.paste(im, mask=im.getchannel("A"))
                    im = flat
                else:
                    im = im.convert("RGB")
                h = max(1, round(im.height * col_w / im.width))
                im = im.resize((col_w, h), Image.LANCZOS)
                if h > col_w * 2.2:  # very tall infographics: keep the top part
                    im = im.crop((0, 0, col_w, int(col_w * 2.2)))
                tiles.append(im)
        except Exception as e:
            log.warning("Skipping unreadable image %s: %s", f.name, e)
    if not tiles:
        raise RuntimeError("None of the downloaded pin images could be read.")

    rng = random.Random(dt.date.today().toordinal())
    canvas = Image.new("RGB", (width, height), BACKGROUND)
    tops = [gutter - rng.randint(0, col_w // 2) for _ in range(cols)]
    pad = gutter * 2
    clear = [(x0 - pad, y0 - pad, x1 + pad, y1 + pad) for x0, y0, x1, y1 in keep_clear]
    masks: dict[tuple[int, int], Image.Image] = {}
    placed = 0
    while min(tops) < height:
        c = tops.index(min(tops))
        tile = tiles[placed % len(tiles)]
        x, y = left + c * (col_w + gutter), tops[c]
        bumped = True
        while bumped:  # slide the pin down past any icon it would cover
            bumped = False
            for x0, y0, x1, y1 in clear:
                if x < x1 and x0 < x + col_w and y < y1 and y0 < y + tile.height:
                    y, bumped = y1 + gutter, True
        if tile.size not in masks:
            masks[tile.size] = rounded_mask(tile.size, radius)
        canvas.paste(tile, (x, y), masks[tile.size])
        tops[c] = y + tile.height + gutter
        placed += 1
    return canvas, min(placed, len(tiles))


# ---------------------------------------------------------------- wallpaper

def set_wallpaper(path: Path, style: str = "10", tile: str = "0") -> None:
    import winreg

    with winreg.OpenKey(winreg.HKEY_CURRENT_USER, r"Control Panel\Desktop", 0, winreg.KEY_SET_VALUE) as k:
        winreg.SetValueEx(k, "WallpaperStyle", 0, winreg.REG_SZ, style)  # 10 = Fill
        winreg.SetValueEx(k, "TileWallpaper", 0, winreg.REG_SZ, tile)
    # SPI_SETDESKWALLPAPER, SPIF_UPDATEINIFILE | SPIF_SENDCHANGE
    if not ctypes.windll.user32.SystemParametersInfoW(0x0014, 0, str(path), 0x01 | 0x02):
        raise ctypes.WinError()


def backup_original(cfg: dict) -> None:
    """Remember the wallpaper you had before this app, once, so `restore` can bring it back."""
    if cfg.get("original"):
        return
    import winreg

    buf = ctypes.create_unicode_buffer(1024)
    ctypes.windll.user32.SystemParametersInfoW(0x0073, len(buf), buf, 0)  # SPI_GETDESKWALLPAPER
    current = buf.value
    values = {}
    with winreg.OpenKey(winreg.HKEY_CURRENT_USER, r"Control Panel\Desktop") as k:
        for name in ("WallpaperStyle", "TileWallpaper"):
            try:
                values[name] = winreg.QueryValueEx(k, name)[0]
            except OSError:
                values[name] = None
    copy = None
    candidates = [Path(current)] if current else []
    candidates.append(Path(os.environ["APPDATA"]) / "Microsoft" / "Windows" / "Themes" / "TranscodedWallpaper")
    for c in candidates:
        if c.is_file() and WALL_DIR not in c.parents:
            copy = APP_DIR / f"original-wallpaper{c.suffix or '.jpg'}"
            shutil.copy2(c, copy)
            break
    cfg["original"] = {
        "path": current,
        "copy": str(copy) if copy else None,
        "style": values["WallpaperStyle"],
        "tile": values["TileWallpaper"],
    }
    save_config(cfg)


def prune_wallpapers(current: Path) -> None:
    old = sorted(WALL_DIR.glob("wallpaper-*.jpg"), reverse=True)[KEEP_WALLPAPERS:]
    for f in old:
        if f != current:
            f.unlink(missing_ok=True)


# ---------------------------------------------------------------- commands

def offer_login(args, cfg: dict, today: str) -> bool:
    """Not logged in: offer the login window. Returns True once the user has logged in."""
    log.info("Not logged in to Pinterest.")
    if GUI:
        if args.if_needed:  # scheduled run: don't nag more than once a day
            if cfg.get("login_prompted") == today:
                return False
            cfg["login_prompted"] = today
            save_config(cfg)
        if not message_box(
            "You're not logged in to Pinterest (the login may have expired), "
            "so a new wallpaper can't be made.\n\n"
            "Click OK to open a window and log in. Close the window when you're done.",
            ok_cancel=True,
        ):
            return False
    return do_login()


def collect_pins(args, cfg: dict, today: str, level: str) -> list[dict] | None:
    """Fetch the feed, download the pins and score their text. None if the user isn't logged in."""
    target = args.pins + (20 if level == "none" else 0)  # strict filtering drops more pins
    try:
        paths = fetch_feed(target)
    except LoginRequired:
        if not offer_login(args, cfg, today):
            return None
        paths = fetch_feed(target)
    if not paths:
        raise RuntimeError("No pins were found on your Pinterest home feed.")
    files = download_pins(paths)
    scores = text_scores(files)
    pins = []
    for f in files:
        words, coverage = scores.get(f.name, (0, 0.0))
        pins.append({"file": f.name, "words": words, "coverage": round(coverage, 4)})
    MANIFEST.write_text(json.dumps({"fetched": dt.datetime.now().isoformat(timespec="seconds"),
                                    "pins": pins}, indent=1), encoding="utf-8")
    return pins


def cmd_run(args) -> int:
    cfg = load_config()
    settings = get_settings(cfg)
    today = dt.date.today().isoformat()
    if args.if_needed and settings["paused"]:
        log.info("Daily updates are paused; nothing to do.")
        return 0
    if args.if_needed and cfg.get("last_update") == today:
        log.info("Already updated today; nothing to do.")
        return 0
    level = args.text or settings["text_posts"]
    with single_instance():
        # --reuse rebuilds from the pins already downloaded (instant; used after a setting changes)
        pins = load_manifest() if args.reuse else None
        if pins is None:
            pins = collect_pins(args, cfg, today, level)
            if pins is None:
                return 2
        files = [PINS_DIR / p["file"] for p in pins if not too_much_text(p["words"], p["coverage"], level)]
        log.info("Left out %d of %d pins for text (setting: %s).", len(pins) - len(files), len(pins), level)
        if not files:
            files = [PINS_DIR / p["file"] for p in pins]

        width, height = screen_size()
        icons = []
        if settings["keep_icons_clear"] and not args.cover_icons:
            try:
                icons = desktop_icon_rects()
            except Exception as e:
                log.warning("Couldn't read desktop icon positions (%s); pins may cover them.", e)
        collage, used = build_collage(files, width, height, args.columns, keep_clear=icons)
        WALL_DIR.mkdir(parents=True, exist_ok=True)
        out = WALL_DIR / f"wallpaper-{dt.datetime.now():%Y-%m-%d_%H%M%S}.jpg"
        collage.save(out, quality=95)
        log.info("Built a %dx%d collage from %d pins, keeping %d desktop icons clear: %s",
                 width, height, used, len(icons), out)

        if args.no_set:
            return 0
        cfg = load_config()
        backup_original(cfg)
        set_wallpaper(out)
        prune_wallpapers(out)
        cfg["last_update"] = today
        cfg.pop("login_prompted", None)
        save_config(cfg)
        log.info("Wallpaper updated.")
    return 0


def cmd_login(args) -> int:
    with single_instance():
        return 0 if do_login() else 2


def tray_image():
    """A small masonry-grid icon, drawn large and scaled down so the edges stay smooth."""
    from PIL import Image, ImageDraw

    img = Image.new("RGBA", (256, 256), (0, 0, 0, 0))
    draw = ImageDraw.Draw(img)
    draw.rounded_rectangle((0, 0, 255, 255), 52, fill=(28, 28, 28, 255))
    colors = [(255, 107, 91), (242, 193, 78), (78, 205, 196), (179, 157, 219)]
    columns = [[(30, 128), (142, 226)], [(30, 84), (98, 170), (184, 226)], [(30, 152), (166, 226)]]
    n = 0
    for c, tiles in enumerate(columns):
        x = 30 + c * 68
        for top, bottom in tiles:
            draw.rounded_rectangle((x, top, x + 60, bottom), 14, fill=colors[n % len(colors)])
            n += 1
    return img.resize((64, 64), Image.LANCZOS)


def cmd_tray(args) -> int:
    """Tray-icon control panel. Click the icon to refresh; right-click for settings."""
    import threading

    import pystray

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.CreateMutexW.restype = ctypes.c_void_p
    mutex = kernel32.CreateMutexW(None, False, "Local\\PinterestWallpaperTray")  # noqa: F841 (held until exit)
    if ctypes.get_last_error() == 183:  # ERROR_ALREADY_EXISTS
        log.info("The tray icon is already running.")
        return 0

    pythonw = Path(sys.executable).with_name("pythonw.exe")
    script = str(Path(__file__).resolve())
    busy = threading.Lock()

    def launch(*command: str, done: str | None = None) -> None:
        """Run one of this script's commands in the background (one at a time) and report problems."""
        if not busy.acquire(blocking=False):
            return

        def work() -> None:
            try:
                icon.title = f"{TASK_NAME}: working..."
                code = subprocess.run([str(pythonw), script, *command],
                                      creationflags=subprocess.CREATE_NO_WINDOW).returncode
                if code == 1:
                    icon.notify("Something went wrong. Details are in log.txt.", TASK_NAME)
                elif code == 3:
                    icon.notify("A wallpaper update is already running.", TASK_NAME)
                elif code == 0 and done:
                    icon.notify(done, TASK_NAME)
            finally:
                icon.title = TASK_NAME
                busy.release()

        threading.Thread(target=work, daemon=True).start()

    def text_item(level: str, label: str):
        def is_chosen(item) -> bool:
            return get_settings()["text_posts"] == level

        def choose() -> None:
            change_setting("text_posts", level)
            icon.update_menu()
            launch("run", "--reuse")

        return pystray.MenuItem(label, choose, checked=is_chosen, radio=True)

    def toggle_item(label: str, key: str, rebuild: bool):
        def is_on(item) -> bool:
            return bool(get_settings()[key])

        def flip() -> None:
            change_setting(key, not get_settings()[key])
            icon.update_menu()
            if rebuild:
                launch("run", "--reuse")

        return pystray.MenuItem(label, flip, checked=is_on)

    menu = pystray.Menu(
        pystray.MenuItem("Refresh now", lambda: launch("run"), default=True),
        pystray.Menu.SEPARATOR,
        pystray.MenuItem("Text posts", pystray.Menu(*(text_item(k, v) for k, v in TEXT_LEVELS.items()))),
        toggle_item("Keep desktop icons clear", "keep_icons_clear", rebuild=True),
        toggle_item("Pause daily updates", "paused", rebuild=False),
        pystray.Menu.SEPARATOR,
        pystray.MenuItem("Open wallpapers folder", lambda: os.startfile(WALL_DIR)),
        pystray.MenuItem("Log in to Pinterest", lambda: launch("login", done="You're logged in to Pinterest.")),
        pystray.MenuItem("Restore original wallpaper", lambda: launch("restore")),
        pystray.MenuItem("Quit tray icon", lambda: icon.stop()),
    )
    icon = pystray.Icon(APP_NAME, tray_image(), TASK_NAME, menu)
    log.info("Tray icon started.")
    icon.run()
    return 0


def cmd_restore(args) -> int:
    orig = load_config().get("original")
    if not orig:
        log.info("This app hasn't changed your wallpaper, so there's nothing to restore.")
        return 0
    path = orig.get("path")
    if not path or not Path(path).is_file():
        path = orig.get("copy")
    if not path or not Path(path).is_file():
        log.error("The original wallpaper file is gone; pick a new one in Settings > Personalization.")
        return 1
    set_wallpaper(Path(path), orig.get("style") or "10", orig.get("tile") or "0")
    log.info("Restored your original wallpaper: %s", path)
    return 0


def powershell(script: str) -> None:
    script = "$ProgressPreference = 'SilentlyContinue'\n" + script
    encoded = base64.b64encode(script.encode("utf-16-le")).decode()
    subprocess.run(["powershell.exe", "-NoProfile", "-NonInteractive", "-EncodedCommand", encoded], check=True)


def ps_quote(value) -> str:
    return "'" + str(value).replace("'", "''") + "'"


def register_tasks(at: str) -> None:
    """Two scheduled tasks: the daily update, and the tray icon at sign-in (started right away).

    Task Scheduler is used for the tray too (rather than the Startup folder or the Run registry
    key) because it also works when this is installed from inside a packaged (MSIX) app.
    """
    pythonw = VENV_DIR / "Scripts" / "pythonw.exe"
    daily_arg = f'"{INSTALLED_SCRIPT}" run --if-needed'
    tray_arg = f'"{INSTALLED_SCRIPT}" tray'
    powershell(f"""
$ErrorActionPreference = 'Stop'
$user = [System.Security.Principal.WindowsIdentity]::GetCurrent().Name
$principal = New-ScheduledTaskPrincipal -UserId $user -LogonType Interactive -RunLevel Limited

$action = New-ScheduledTaskAction -Execute {ps_quote(pythonw)} -Argument {ps_quote(daily_arg)} -WorkingDirectory {ps_quote(APP_DIR)}
$daily = New-ScheduledTaskTrigger -Daily -At {ps_quote(at)}
$logon = New-ScheduledTaskTrigger -AtLogOn -User $user
$logon.Delay = 'PT2M'
$settings = New-ScheduledTaskSettingsSet -StartWhenAvailable -RunOnlyIfNetworkAvailable -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -ExecutionTimeLimit (New-TimeSpan -Minutes 20) -MultipleInstances IgnoreNew
Register-ScheduledTask -TaskName {ps_quote(TASK_NAME)} -Description 'Sets the desktop wallpaper to a collage of your Pinterest home feed, once a day.' -Action $action -Trigger @($daily, $logon) -Settings $settings -Principal $principal -Force | Out-Null

$trayAction = New-ScheduledTaskAction -Execute {ps_quote(pythonw)} -Argument {ps_quote(tray_arg)} -WorkingDirectory {ps_quote(APP_DIR)}
$trayLogon = New-ScheduledTaskTrigger -AtLogOn -User $user
$traySettings = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -ExecutionTimeLimit (New-TimeSpan -Seconds 0) -MultipleInstances IgnoreNew
Register-ScheduledTask -TaskName {ps_quote(TRAY_TASK_NAME)} -Description 'Tray icon for Pinterest Wallpaper: refresh and settings.' -Action $trayAction -Trigger $trayLogon -Settings $traySettings -Principal $principal -Force | Out-Null
Start-ScheduledTask -TaskName {ps_quote(TRAY_TASK_NAME)}
""")


SHORTCUTS = {  # file name -> (command, runs without a console window)
    "Update wallpaper now.cmd": ("run", False),
    "Show tray icon.cmd": ("tray", True),
    "Log in to Pinterest.cmd": ("login", False),
    "Restore original wallpaper.cmd": ("restore", False),
    "Uninstall.cmd": ("uninstall", False),
}


def write_shortcuts() -> None:
    """Double-clickable .cmd files in the app folder, so nobody has to type commands."""
    for name, (command, windowless) in SHORTCUTS.items():
        if windowless:
            body = f'start "" "%~dp0venv\\Scripts\\pythonw.exe" "%~dp0pinterest_wallpaper.py" {command}\n'
        else:
            body = f'"%~dp0venv\\Scripts\\python.exe" "%~dp0pinterest_wallpaper.py" {command}\npause\n'
        # text mode on Windows turns \n into \r\n
        (APP_DIR / name).write_text("@echo off\n" + body, encoding="ascii")


def cmd_install(args) -> int:
    APP_DIR.mkdir(parents=True, exist_ok=True)
    py = VENV_DIR / "Scripts" / "python.exe"
    if not py.exists():
        print("Creating a private Python environment...")
        subprocess.run([sys.executable, "-m", "venv", str(VENV_DIR)], check=True)
    print("Installing Playwright, Pillow, pystray and Windows OCR (first time takes a minute)...")
    subprocess.run(
        [str(py), "-m", "pip", "install", "--disable-pip-version-check", "--quiet", "--upgrade", *DEPENDENCIES],
        check=True,
    )
    src = Path(__file__).resolve()
    if src != INSTALLED_SCRIPT.resolve():
        shutil.copy2(src, INSTALLED_SCRIPT)
    write_shortcuts()

    print("Making today's collage...")
    result = subprocess.run([str(py), str(INSTALLED_SCRIPT), "run", "--if-needed"])
    if result.returncode != 0:
        print("The first collage didn't work (see log above); the daily task was NOT installed.")
        return result.returncode

    register_tasks(args.time)
    print(f"\nDone. Your wallpaper will refresh every day at {args.time} (or soon after you sign in).")
    print("Click the tray icon (bottom-right, maybe under the ^ arrow) to refresh; right-click it for settings.")
    print(f"Files and log: {APP_DIR}")
    return 0


def cmd_uninstall(args) -> int:
    powershell("\n".join(
        f"Stop-ScheduledTask -TaskName {ps_quote(name)} -ErrorAction SilentlyContinue\n"
        f"Unregister-ScheduledTask -TaskName {ps_quote(name)} -Confirm:$false -ErrorAction SilentlyContinue"
        for name in (TRAY_TASK_NAME, TASK_NAME)
    ))
    log.info("Removed the daily task and the tray icon.")
    if not args.keep_wallpaper:
        cmd_restore(args)
    log.info("Your files are still in %s; delete that folder to remove everything.", APP_DIR)
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description="Desktop wallpaper collage from your Pinterest home feed.")
    sub = parser.add_subparsers(dest="command")

    run = sub.add_parser("run", help="make a new collage and set it as the wallpaper")
    run.add_argument("--if-needed", action="store_true", help="skip if already updated today")
    run.add_argument("--pins", type=int, default=60, help="how many pins to collect (default 60)")
    run.add_argument("--columns", type=int, help="number of columns (default: based on screen shape)")
    run.add_argument("--no-set", action="store_true", help="build the collage but don't change the wallpaper")
    run.add_argument("--cover-icons", action="store_true",
                     help="fill the whole screen, even behind desktop icons (default: keep them clear)")
    run.add_argument("--text", choices=list(TEXT_LEVELS),
                     help="text posts: all, fewer (hide long ones) or none (default: your tray setting)")
    run.add_argument("--reuse", action="store_true",
                     help="rebuild from the pins already downloaded instead of fetching the feed")

    sub.add_parser("tray", help="show the tray-icon control panel")
    sub.add_parser("login", help="log in to Pinterest")
    sub.add_parser("restore", help="put your original wallpaper back")
    inst = sub.add_parser("install", help="set everything up and schedule a daily update")
    inst.add_argument("--time", default="08:00", help="daily update time, HH:MM (default 08:00)")
    uninst = sub.add_parser("uninstall", help="remove the daily task and tray icon, and restore your wallpaper")
    uninst.add_argument("--keep-wallpaper", action="store_true", help="leave the current collage in place")

    args = parser.parse_args()
    if args.command is None:
        args = parser.parse_args(["run"])

    setup_logging()
    commands = {
        "run": cmd_run, "tray": cmd_tray, "login": cmd_login, "restore": cmd_restore,
        "install": cmd_install, "uninstall": cmd_uninstall,
    }
    try:
        return commands[args.command](args)
    except AlreadyRunning:
        log.info("Another wallpaper update is already running.")
        return 3
    except Exception:
        log.exception("%s failed", args.command)
        return 1


if __name__ == "__main__":
    sys.exit(main())
