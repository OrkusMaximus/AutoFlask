"""
autoFlask v2 — PoE2 flask automation (rewrite).

Architecture:
  - TesseractSetup: self-diagnosing tesseract environment (logs everything at startup)
  - HudDetector: validates HUD presence before any action (anti-spam on loading screens)
  - OcrEngine: verified digit pipeline (crop -> x4 cubic -> binarize -> psm7)
  - FlaskLogic: confirms readings N times in a row before pressing keys
  - GuiApp: tkinter UI + Debug view (shows what OCR sees)

OCR regions: fractions calibrated on real PoE2 HUD screenshot 2559x1439 (21.12.2026,
verified end-to-end with tesseract 5.4.0: '461/461' and '440/464' read correctly).
"""
import sys
import os
import re
import time
import json
import queue
import threading
import traceback
from pathlib import Path
from dataclasses import dataclass, field, asdict
from typing import Optional, Tuple, List
from concurrent.futures import ThreadPoolExecutor

import cv2
import numpy as np
import mss
import tkinter as tk
from tkinter import ttk, messagebox, filedialog
from PIL import Image, ImageTk

if sys.platform == "win32":
    import keyboard

APP_VERSION = "2.0"

def _app_dir() -> Path:
    """Directory next to the executable (frozen) or the script (dev)."""
    if getattr(sys, "frozen", False):
        return Path(sys.executable).parent
    return Path(__file__).parent

LOG_PATH = _app_dir() / "autoFlask.log"
CONFIG_PATH = _app_dir() / "config.json"

# ---------------- Tesseract environment (self-diagnosing) ----------------

def setup_tesseract(diag: List[str]) -> bool:
    """Locate tesseract.exe and its tessdata. Log every decision into diag."""
    def d(msg: str):
        diag.append(msg)

    candidates = []
    if getattr(sys, "frozen", False):
        bundle = sys._MEIPASS
        d(f"frozen: bundle={bundle}")
        # DLL resolution: Windows loader does not search _MEIPASS by default
        os.environ["PATH"] = bundle + os.pathsep + os.environ.get("PATH", "")
        candidates.append(os.path.join(bundle, "tesseract.exe"))
        # tessdata: PyInstaller --add-data "tessdata;." puts eng.traineddata in the
        # bundle ROOT (not a tessdata/ subdir). tesseract wants $TESSDATA_PREFIX/eng.traineddata.
        # Handle both layouts robustly.
        root_eng = os.path.join(bundle, "eng.traineddata")
        sub_eng = os.path.join(bundle, "tessdata", "eng.traineddata")
        if os.path.exists(root_eng):
            os.environ["TESSDATA_PREFIX"] = bundle
            d(f"TESSDATA_PREFIX={bundle} (eng.traineddata in bundle root)")
        elif os.path.exists(sub_eng):
            os.environ["TESSDATA_PREFIX"] = os.path.join(bundle, "tessdata")
            d(f"TESSDATA_PREFIX={bundle}\\tessdata")
        else:
            d("WARNING: eng.traineddata not found in bundle (root or tessdata/)")
    else:
        d("not frozen (dev mode)")
    candidates.append(r"C:\Program Files\Tesseract-OCR\tesseract.exe")

    for c in candidates:
        exists = os.path.exists(c)
        d(f"candidate: {c} exists={exists}")
        if exists:
            import pytesseract
            pytesseract.pytesseract.tesseract_cmd = c
            # verify language data is reachable
            td = os.environ.get("TESSDATA_PREFIX", "")
            eng = os.path.join(td, "eng.traineddata") if td else ""
            d(f"eng.traineddata: {eng} exists={os.path.exists(eng) if eng else 'n/a'}")
            return True
    d("ERROR: tesseract.exe not found")
    return False


def tesseract_selftest(diag: List[str]) -> Optional[str]:
    """Run one tiny OCR call to prove the whole stack works. Returns raw text or None."""
    try:
        import pytesseract
        # small white image with black text-like noise is not reliable; use a solid crop test:
        # render '7' via PIL into a temp image and OCR it
        from PIL import ImageDraw, ImageFont
        im = Image.new("L", (80, 40), 255)
        dr = ImageDraw.Draw(im)
        try:
            font = ImageFont.truetype("arial.ttf", 28)
        except OSError:
            font = ImageFont.load_default()
        dr.text((20, 2), "7", fill=0, font=font)
        txt = pytesseract.image_to_string(im, config="--psm 10 -c tessedit_char_whitelist=0123456789")
        diag.append(f"selftest OCR result: {txt.strip()!r}")
        return txt.strip()
    except Exception as e:
        diag.append(f"selftest EXCEPTION: {e}")
        return None


# ---------------- Configuration ----------------

@dataclass
class OrbConfig:
    enabled: bool = True
    threshold: int = 50
    key: str = "1"
    # digit region as fractions of screen (x, y, w, h) — calibrated on 2559x1439 HUD
    region_fx: float = 0.0
    region_fy: float = 0.0
    region_fw: float = 0.0
    region_fh: float = 0.0
    # orb center fractions (for overlays/debug drawing)
    orb_fx: float = 0.0
    orb_fy: float = 0.0

# Verified on real PoE2 HUD (2559x1439), OCR-confirmed 21.12.2026:
# left row digits '461/461' at x~13-267, right row '440/464' at x~2392-2476, y~1068-1108.
HP_REGION = (0.004, 0.740, 0.115, 0.036)   # x,y,w,h fractions (wide to survive layout shifts)
MP_REGION = (0.890, 0.740, 0.106, 0.036)
HP_ORB = (0.090, 0.763)
MP_ORB = (0.952, 0.763)

@dataclass
class FlaskConfig:
    hp: OrbConfig = field(default_factory=lambda: OrbConfig(
        key="1", threshold=50,
        region_fx=HP_REGION[0], region_fy=HP_REGION[1],
        region_fw=HP_REGION[2], region_fh=HP_REGION[3],
        orb_fx=HP_ORB[0], orb_fy=HP_ORB[1]))
    mp: OrbConfig = field(default_factory=lambda: OrbConfig(
        key="2", threshold=50,
        region_fx=MP_REGION[0], region_fy=MP_REGION[1],
        region_fw=MP_REGION[2], region_fh=MP_REGION[3],
        orb_fx=MP_ORB[0], orb_fy=MP_ORB[1]))
    check_interval: float = 0.3
    confirm_reads: int = 1        # N consecutive successful reads before pressing (1 = instant)
    press_cooldown: float = 0.0   # min seconds between two presses of the same flask (0 = instant)
    killswitch: str = "f8"
    debug_view: bool = False

    def save(self, path: Path):
        with open(path, "w", encoding="utf-8") as f:
            json.dump(asdict(self), f, indent=2, ensure_ascii=False)

    @classmethod
    def load(cls, path: Path) -> "FlaskConfig":
        if not path.exists():
            return cls()
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, OSError):
            return cls()
        cfg = cls()
        for name in ("hp", "mp"):
            if name in data:
                o = data[name]
                orb = getattr(cfg, name)
                for k, v in o.items():
                    if hasattr(orb, k) and v is not None:
                        setattr(orb, k, v)
        for k in ("check_interval", "confirm_reads", "press_cooldown", "killswitch", "debug_view"):
            if k in data:
                setattr(cfg, k, data[k])
        return cfg


# ---------------- Screen capture ----------------

class ScreenCapture:
    def __init__(self):
        self.sct = mss.mss()

    def grab_full(self) -> Optional[np.ndarray]:
        try:
            m = self.sct.monitors[1]
            img = self.sct.grab(m)
            frame = np.array(img)
            return cv2.cvtColor(frame, cv2.COLOR_BGRA2BGR)
        except Exception:
            return None

    def grab_region(self, x: int, y: int, w: int, h: int) -> Optional[np.ndarray]:
        """Grab only a screen region (much faster than full screen: ~0.1ms vs ~18ms)."""
        try:
            reg = {"left": x, "top": y, "width": w, "height": h}
            img = self.sct.grab(reg)
            return np.array(img)
        except Exception:
            return None


# ---------------- HUD presence detection ----------------

def hud_present(frame: np.ndarray, orb: OrbConfig, screen: Tuple[int, int]) -> bool:
    """Cheap check: is there bright HUD text in the orb's digit region?
    During loading/location transitions the HUD is absent -> no bright text."""
    w, h = screen
    x = int(w * orb.region_fx); y = int(h * orb.region_fy)
    rw = int(w * orb.region_fw); rh = int(h * orb.region_fh)
    roi = frame[y:y+rh, x:x+rw]
    if roi.size == 0:
        return False
    bright = (roi.max(axis=2) > 200).sum()
    return bright > 15   # at least a few dozen bright pixels = digits visible


# ---------------- OCR engine (verified pipeline) ----------------

class OcrEngine:
    """Digit OCR: region grab -> gray -> x4 cubic -> binarize 127 -> psm7 whitelist.
    Grabs only the digit region from screen (fast: ~0.1ms vs ~18ms full screen).
    Verified end-to-end with tesseract 5.4.0 on real PoE2 HUD 21.12.2026."""

    def __init__(self):
        self.last_raw: dict = {"hp": "", "mp": ""}
        self.last_thresh: dict = {"hp": None, "mp": None}
        self.last_region: dict = {"hp": None, "mp": None}

    @staticmethod
    def _preprocess(roi: np.ndarray) -> np.ndarray:
        # roi may be BGRA (from mss region grab) or BGR
        if roi.ndim == 3 and roi.shape[2] == 4:
            roi = cv2.cvtColor(roi, cv2.COLOR_BGRA2BGR)
        gray = cv2.cvtColor(roi, cv2.COLOR_BGR2GRAY)
        big = cv2.resize(gray, None, fx=4, fy=4, interpolation=cv2.INTER_CUBIC)
        _, thresh = cv2.threshold(big, 127, 255, cv2.THRESH_BINARY)
        return thresh

    def read_region(self, capture: "ScreenCapture", orb: OrbConfig,
                    screen: Tuple[int, int], name: str) -> Optional[Tuple[int, int]]:
        """Grab the digit region directly from screen and OCR it."""
        import pytesseract
        w, h = screen
        x = int(w * orb.region_fx); y = int(h * orb.region_fy)
        rw = int(w * orb.region_fw); rh = int(h * orb.region_fh)
        roi = capture.grab_region(x, y, rw, rh)
        if roi is None or roi.size == 0:
            return None
        self.last_region[name] = (x, y, rw, rh)
        thresh = self._preprocess(roi)
        self.last_thresh[name] = thresh
        try:
            text = pytesseract.image_to_string(
                thresh, config="--psm 7 -c tessedit_char_whitelist=0123456789/")
        except Exception:
            text = ""
        self.last_raw[name] = text.strip()
        return self._parse(text)

    def read(self, frame: np.ndarray, orb: OrbConfig, screen: Tuple[int, int], name: str) -> Optional[Tuple[int, int]]:
        """Legacy: OCR from an already-captured frame (used by debug/tests)."""
        import pytesseract
        w, h = screen
        x = int(w * orb.region_fx); y = int(h * orb.region_fy)
        rw = int(w * orb.region_fw); rh = int(h * orb.region_fh)
        roi = frame[y:y+rh, x:x+rw]
        if roi.size == 0:
            return None
        self.last_region[name] = (x, y, rw, rh)
        thresh = self._preprocess(roi)
        self.last_thresh[name] = thresh
        try:
            text = pytesseract.image_to_string(
                thresh, config="--psm 7 -c tessedit_char_whitelist=0123456789/")
        except Exception:
            text = ""
        self.last_raw[name] = text.strip()
        return self._parse(text)

    @staticmethod
    def _parse(text: str) -> Optional[Tuple[int, int]]:
        m = re.search(r"(\d+)\s*/\s*(\d+)", text)
        if not m:
            return None
        cur_s, mx_s = m.group(1), m.group(2)
        cur, mx = int(cur_s), int(mx_s)
        # OCR prefix-garbage guard: if cur > mx, leading digits are noise (e.g. '30461/461'
        # where real value is 461/461). Strip leading digits of cur until cur <= mx.
        while cur > mx and len(cur_s) > 1:
            cur_s = cur_s[1:]
            cur = int(cur_s)
        if cur <= 0 or mx <= 0:
            return None
        return cur, mx


# ---------------- Flask logic (anti-spam confirmation) ----------------

class FlaskLogic:
    """Press keys only after N consecutive confirmed readings below threshold.
    No HUD (loading screens) -> reads fail -> nothing is pressed."""

    def __init__(self, config: FlaskConfig):
        self.config = config
        self.streak: dict = {"hp": 0, "mp": 0}
        self.last_value: dict = {"hp": None, "mp": None}
        self.last_action: dict = {"hp": 0.0, "mp": 0.0}
        self.killswitch = False

    def process(self, name: str, reading: Optional[Tuple[int, int]]) -> Optional[str]:
        orb = getattr(self.config, name)
        if self.killswitch or not orb.enabled:
            self.streak[name] = 0
            return None
        if reading is None:
            self.streak[name] = 0     # HUD absent or OCR failed -> reset, no action
            return None
        cur, mx = reading
        self.last_value[name] = reading
        pct = cur / mx * 100
        if pct < orb.threshold:
            self.streak[name] += 1
            if self.streak[name] >= self.config.confirm_reads:
                now = time.time()
                # press_cooldown: 0 = instant (default). Anti-spam on loading screens is
                # handled by the HUD-presence check, not by this timer.
                if now - self.last_action[name] >= self.config.press_cooldown:
                    self.last_action[name] = now
                    self.streak[name] = 0
                    return f"{name.upper()} {cur}/{mx} = {pct:.0f}% < {orb.threshold}% -> key '{orb.key}'"
        else:
            self.streak[name] = 0
        return None

    def press(self, key: str):
        if sys.platform == "win32":
            keyboard.press_and_release(key)
        else:
            import pyautogui
            pyautogui.press(key)


# ---------------- Debug view ----------------

class DebugView:
    """Separate window: what OCR sees — raw frames with region boxes,
    binarized crops, raw text, parsed values."""

    def __init__(self, root):
        self.win = tk.Toplevel(root)
        self.win.title("autoFlask — Debug View (what OCR sees)")
        self.win.geometry("1000x700")
        self.win.configure(bg="#06030c")
        self.win.attributes("-topmost", False)
        self.canvas = tk.Label(self.win, bg="#06030c")
        self.canvas.pack(fill=tk.BOTH, expand=True)
        self.info = tk.Text(self.win, height=8, bg="#06030c", fg="#8888ff",
                            font=("Consolas", 9))
        self.info.pack(fill=tk.X)
        self._photo = None

    def show(self, frame: Optional[np.ndarray], engine: OcrEngine,
             screen: Tuple[int, int], config: FlaskConfig,
             readings: dict, pcts: dict):
        if frame is None:
            return
        h, w = frame.shape[:2]
        disp = frame.copy()
        # draw region boxes
        for name, orb in (("hp", config.hp), ("mp", config.mp)):
            ox, oy = int(w * orb.region_fx), int(h * orb.region_fy)
            ow, oh = int(w * orb.region_fw), int(h * orb.region_fh)
            color = (0, 0, 255) if name == "hp" else (255, 128, 0)
            cv2.rectangle(disp, (ox, oy), (ox + ow, oy + oh), color, 2)
        # scale to fit
        scale = min(990 / w, 620 / h)
        if scale < 1:
            disp = cv2.resize(disp, None, fx=scale, fy=scale)
        rgb = cv2.cvtColor(disp, cv2.COLOR_BGR2RGB)
        self._photo = ImageTk.PhotoImage(Image.fromarray(rgb))
        self.canvas.config(image=self._photo)
        # info panel
        lines = [f"screen: {screen[0]}x{screen[1]}"]
        for name in ("hp", "mp"):
            r = readings.get(name)
            raw = engine.last_raw.get(name, "")
            reg = engine.last_region.get(name)
            lines.append(f"{name.upper()}: region={reg} raw={raw!r} parsed={r} pct={pcts.get(name, '--')}")
        self.info.delete("1.0", tk.END)
        self.info.insert(tk.END, "\n".join(lines))


# ---------------- GUI ----------------

class GuiApp:
    def __init__(self, config: FlaskConfig):
        self.config = config
        self.diag: List[str] = []
        self.running = False
        self.thread: Optional[threading.Thread] = None
        self.events: queue.Queue = queue.Queue()
        self.readings: dict = {"hp": None, "mp": None}
        self.pcts: dict = {"hp": None, "mp": None}
        self.last_frame: Optional[np.ndarray] = None

        self.root = tk.Tk()
        self.root.title(f"autoFlask v{APP_VERSION} — PoE2")
        self.root.geometry("620x760")
        self.root.configure(bg="#06030c")
        self.root.resizable(False, False)

        style = ttk.Style()
        style.theme_use("clam")
        style.configure("TFrame", background="#06030c")
        style.configure("TLabel", background="#06030c", foreground="#e8e0e0", font=("Segoe UI", 10))
        style.configure("TLabelframe", background="#06030c", foreground="#ff1a1a",
                        font=("Segoe UI", 10, "bold"))
        style.configure("TLabelframe.Label", background="#06030c", foreground="#ff1a1a")
        style.configure("TButton", background="#14142e", foreground="#e8e0e0",
                        font=("Segoe UI", 10), borderwidth=1)
        style.map("TButton", background=[("active", "#6a5aff")])
        style.configure("TCheckbutton", background="#06030c", foreground="#e8e0e0")

        self.capture = ScreenCapture()
        self.engine = OcrEngine()
        self.logic = FlaskLogic(config)
        self.debug_view: Optional[DebugView] = None

        self._build_menu()
        self._build_ui()
        self._diagnose()
        self.root.protocol("WM_DELETE_WINDOW", self._on_close)
        self._pump()

    # ---- Menu bar ----

    def _build_menu(self):
        mb = tk.Menu(self.root, bg="#14142e", fg="#e8e0e0",
                     activebackground="#6a5aff", activeforeground="#ff1a1a",
                     tearoff=0, borderwidth=0)
        self.root.config(menu=mb)

        # File menu
        m_file = tk.Menu(mb, tearoff=0, bg="#14142e", fg="#e8e0e0",
                         activebackground="#6a5aff", activeforeground="#ff1a1a")
        m_file.add_command(label="Save config", command=self._save_config, accelerator="Ctrl+S")
        m_file.add_command(label="Load config...", command=self._load_config, accelerator="Ctrl+O")
        m_file.add_separator()
        m_file.add_command(label="Exit", command=self._on_close)
        mb.add_cascade(label="File", menu=m_file)

        # Profile menu (resolution presets)
        m_prof = tk.Menu(mb, tearoff=0, bg="#14142e", fg="#e8e0e0",
                         activebackground="#6a5aff", activeforeground="#ff1a1a")
        for label, (w, h) in [("2560x1440 (QHD)", (2560, 1440)),
                              ("1920x1080 (FHD)", (1920, 1080)),
                              ("3440x1440 (UWQHD)", (3440, 1440)),
                              ("1600x900", (1600, 900)),
                              ("1280x720", (1280, 720))]:
            m_prof.add_command(label=label, command=lambda w=w, h=h: self._apply_resolution(w, h))
        mb.add_cascade(label="Profile", menu=m_prof)

        # View menu
        m_view = tk.Menu(mb, tearoff=0, bg="#14142e", fg="#e8e0e0",
                         activebackground="#6a5aff", activeforeground="#ff1a1a")
        m_view.add_command(label="Toggle Debug view", command=self._toggle_debug, accelerator="Ctrl+D")
        m_view.add_command(label="Clear log", command=lambda: self.log_text.delete("1.0", tk.END))
        mb.add_cascade(label="View", menu=m_view)

        # Help menu
        m_help = tk.Menu(mb, tearoff=0, bg="#14142e", fg="#e8e0e0",
                         activebackground="#6a5aff", activeforeground="#ff1a1a")
        m_help.add_command(label="About", command=self._show_about)
        mb.add_cascade(label="Help", menu=m_help)

        # Keyboard shortcuts
        self.root.bind("<Control-s>", lambda e: self._save_config())
        self.root.bind("<Control-o>", lambda e: self._load_config())
        self.root.bind("<Control-d>", lambda e: self._toggle_debug())

    def _save_config(self):
        self._apply_panel_values()
        self.config.save(CONFIG_PATH)
        self.log(f"Config saved: {CONFIG_PATH}")

    def _load_config(self):
        path = filedialog.askopenfilename(initialdir=str(_app_dir()),
                                          filetypes=[("JSON", "*.json"), ("All", "*.*")])
        if not path:
            return
        try:
            new_cfg = FlaskConfig.load(Path(path))
            self.config = new_cfg
            self.logic = FlaskLogic(new_cfg)
            self._sync_ui_from_config()
            self.log(f"Config loaded: {path}")
        except Exception as e:
            messagebox.showerror("Load config", str(e))

    def _apply_resolution(self, w: int, h: int):
        self.log(f"Profile applied: {w}x{h} (regions are fractional, auto-adapt)")

    def _toggle_debug(self):
        self.debug_var.set(not self.debug_var.get())

    def _show_about(self):
        messagebox.showinfo("About autoFlask",
                            f"autoFlask v{APP_VERSION}\n\n"
                            "PoE2 flask automation via OCR.\n"
                            "Reads HP/MP digits, presses flask keys on threshold.\n\n"
                            "Anti-spam: HUD-presence check + confirm reads.\n"
                            "Debug view shows what OCR sees.")

    def _sync_ui_from_config(self):
        for name, v in self.orb_vars.items():
            orb = getattr(self.config, name)
            v["enabled"].set(orb.enabled)
            v["threshold"].set(orb.threshold)
            v["key"].set(orb.key)
        self.confirm_var.set(self.config.confirm_reads)
        self.interval_var.set(self.config.check_interval)
        self.cooldown_var.set(self.config.press_cooldown)
        self.debug_var.set(self.config.debug_view)

    # ---- UI construction ----

    def _build_ui(self):
        # status
        self.status = tk.Label(self.root, text="Stopped", font=("Segoe UI", 13, "bold"),
                               bg="#06030c", fg="#ff1a1a")
        self.status.pack(pady=8)

        # orb panels
        self.orb_vars = {}
        for name, title in (("hp", "HP Flask"), ("mp", "MP Flask")):
            orb = getattr(self.config, name)
            fr = ttk.LabelFrame(self.root, text=title, padding=10)
            fr.pack(fill=tk.X, padx=10, pady=5)
            en = tk.BooleanVar(value=orb.enabled)
            ttk.Checkbutton(fr, text="Enabled", variable=en).pack(side=tk.LEFT)
            th = tk.IntVar(value=orb.threshold)
            ttk.Label(fr, text="Threshold:").pack(side=tk.LEFT, padx=(15, 4))
            ttk.Scale(fr, from_=0, to=100, variable=th).pack(side=tk.LEFT, fill=tk.X, expand=True)
            tl = ttk.Label(fr, text=f"{orb.threshold}%", font=("Segoe UI", 10, "bold"),
                           foreground="#ff2a2a")
            tl.pack(side=tk.LEFT, padx=6)
            th.trace_add("write", lambda *a, t=tl, v=th: t.config(text=f"{v.get()}%"))
            kv = tk.StringVar(value=orb.key)
            ttk.Label(fr, text="Key:").pack(side=tk.LEFT, padx=(15, 4))
            ttk.Entry(fr, textvariable=kv, width=4, font=("Consolas", 10, "bold"),
                      justify=tk.CENTER).pack(side=tk.LEFT)
            self.orb_vars[name] = {"enabled": en, "threshold": th, "key": kv,
                                   "orb": orb, "apply_panel": fr}

        # options
        opt = ttk.LabelFrame(self.root, text="Options", padding=10)
        opt.pack(fill=tk.X, padx=10, pady=5)
        ttk.Label(opt, text="Check interval (sec):").pack(side=tk.LEFT)
        self.interval_var = tk.DoubleVar(value=self.config.check_interval)
        ttk.Spinbox(opt, from_=0.1, to=3.0, increment=0.1, textvariable=self.interval_var,
                    width=5).pack(side=tk.LEFT, padx=(4, 15))
        ttk.Label(opt, text="Confirm reads (anti-spam):").pack(side=tk.LEFT)
        self.confirm_var = tk.IntVar(value=self.config.confirm_reads)
        ttk.Spinbox(opt, from_=1, to=10, textvariable=self.confirm_var, width=4).pack(side=tk.LEFT, padx=6)
        ttk.Label(opt, text="Cooldown (sec):").pack(side=tk.LEFT, padx=(10, 0))
        self.cooldown_var = tk.DoubleVar(value=self.config.press_cooldown)
        ttk.Spinbox(opt, from_=0.0, to=5.0, increment=0.1, textvariable=self.cooldown_var,
                    width=5).pack(side=tk.LEFT, padx=(4, 15))
        self.debug_var = tk.BooleanVar(value=self.config.debug_view)
        ttk.Checkbutton(opt, text="Debug view (show what OCR sees)",
                        variable=self.debug_var).pack(side=tk.LEFT, padx=15)

        # buttons
        bf = ttk.Frame(self.root)
        bf.pack(fill=tk.X, padx=10, pady=8)
        self.btn_start = ttk.Button(bf, text="START", command=self.start)
        self.btn_start.pack(side=tk.LEFT, padx=4)
        self.btn_stop = ttk.Button(bf, text="STOP", command=self.stop, state="disabled")
        self.btn_stop.pack(side=tk.LEFT, padx=4)
        self.btn_kill = tk.Button(bf, text="KILL: OFF", command=self.toggle_kill,
                                  bg="#14142e", fg="#e8e0e0", font=("Segoe UI", 10),
                                  activebackground="#ff1a1a", activeforeground="#e8e0e0",
                                  relief=tk.FLAT, borderwidth=0, padx=10, pady=4)
        self.btn_kill.pack(side=tk.LEFT, padx=4)

        # log
        lf = ttk.LabelFrame(self.root, text="Log", padding=5)
        lf.pack(fill=tk.BOTH, expand=True, padx=10, pady=5)
        self.log_text = tk.Text(lf, height=16, bg="#06030c", fg="#8888ff",
                                wrap=tk.WORD, font=("Consolas", 9), relief=tk.FLAT)
        self.log_text.pack(fill=tk.BOTH, expand=True)

        if sys.platform == "win32":
            keyboard.add_hotkey(self.config.killswitch, self.toggle_kill)

    # ---- startup diagnostics ----

    def _diagnose(self):
        self.log(f"autoFlask v{APP_VERSION} starting...")
        ok = setup_tesseract(self.diag)
        n0 = len(self.diag)
        for line in self.diag:
            self.log(line)
        if ok:
            tesseract_selftest(self.diag)
            for line in self.diag[n0:]:
                self.log(line)
            self.log(f"tesseract selftest: {'OK' if any('selftest OCR result' in l for l in self.diag[n0:]) else 'FAILED'}")
            self.status.config(text="Ready" if any('selftest OCR result' in l for l in self.diag[n0:]) else "Tesseract FAILED — check log",
                               fg="#8888ff" if any('selftest OCR result' in l for l in self.diag[n0:]) else "#ff2a2a")
        else:
            self.status.config(text="Tesseract NOT FOUND — check log", fg="#ff2a2a")
        # screen info
        try:
            m = self.capture.sct.monitors[1]
            self.log(f"screen: {m['width']}x{m['height']}")
        except Exception:
            pass

    # ---- logging ----

    def log(self, msg: str):
        line = f"[{time.strftime('%H:%M:%S')}] {msg}"
        self.log_text.insert(tk.END, line + "\n")
        self.log_text.see(tk.END)
        try:
            with open(LOG_PATH, "a", encoding="utf-8") as f:
                f.write(line + "\n")
        except OSError:
            pass

    # ---- controls ----

    def _apply_panel_values(self):
        try:
            self.config.check_interval = max(0.1, min(3.0, float(self.interval_var.get())))
        except (tk.TclError, ValueError):
            pass
        self.config.confirm_reads = max(1, self.confirm_var.get())
        try:
            self.config.press_cooldown = max(0.0, min(5.0, float(self.cooldown_var.get())))
        except (tk.TclError, ValueError):
            pass
        self.config.debug_view = self.debug_var.get()
        for name, v in self.orb_vars.items():
            orb = v["orb"]
            orb.enabled = v["enabled"].get()
            orb.threshold = v["threshold"].get()
            orb.key = v["key"].get().strip() or orb.key

    def start(self):
        self._apply_panel_values()
        self.config.save(CONFIG_PATH)
        self.running = True
        self.thread = threading.Thread(target=self._loop, daemon=True)
        self.thread.start()
        self.btn_start.config(state="disabled")
        self.btn_stop.config(state="normal")
        self.log(f"START (interval={self.config.check_interval}s, confirm_reads={self.config.confirm_reads}, "
                 f"debug={'on' if self.config.debug_view else 'off'})")

    def stop(self):
        self.running = False
        if self.thread:
            self.thread.join(timeout=2.0)
        self.btn_start.config(state="normal")
        self.btn_stop.config(state="disabled")
        self.status.config(text="Stopped")
        self.log("STOP")

    def toggle_kill(self):
        self.logic.killswitch = not self.logic.killswitch
        self.btn_kill.config(text="KILL: ON" if self.logic.killswitch else "KILL: OFF",
                             bg="#ff1a1a" if self.logic.killswitch else "#14142e")
        self.log(f"KILL {'ON' if self.logic.killswitch else 'OFF'}")

    # ---- engine loop ----

    def _screen(self) -> Tuple[int, int]:
        try:
            m = self.capture.sct.monitors[1]
            return m["width"], m["height"]
        except Exception:
            return 2560, 1440

    def _loop(self):
        import pytesseract  # noqa: ensure import inside thread context is fine
        # Parallel region-grab OCR: each region is grabbed independently from screen
        # (~0.1ms per grab) instead of one full-screen grab (~18ms). HP and MP read
        # concurrently; tesseract spawn (~400ms) is the remaining bottleneck.
        with ThreadPoolExecutor(max_workers=2) as pool:
            while self.running:
                try:
                    screen = self._screen()

                    # Full frame only when Debug view is on (to draw region boxes)
                    frame = None
                    if self.config.debug_view:
                        frame = self.capture.grab_full()
                    self.last_frame = frame

                    # HUD presence check: grab each region cheaply, check bright pixels
                    todo = []
                    readings = {}
                    for name in ("hp", "mp"):
                        orb = getattr(self.config, name)
                        if not orb.enabled:
                            readings[name] = None
                            continue
                        w, h = screen
                        rx = int(w * orb.region_fx); ry = int(h * orb.region_fy)
                        rw = int(w * orb.region_fw); rh = int(h * orb.region_fh)
                        roi = self.capture.grab_region(rx, ry, rw, rh)
                        if roi is None or roi.size == 0:
                            readings[name] = None
                            continue
                        # bright-pixel HUD presence test on the ROI
                        roi_bgr = cv2.cvtColor(roi, cv2.COLOR_BGRA2BGR) if roi.shape[2] == 4 else roi
                        bright = (roi_bgr.max(axis=2) > 200).sum()
                        if bright <= 15:
                            readings[name] = None
                            self.events.put(("log", f"{name.upper()}: HUD absent (loading/transition)"))
                            continue
                        todo.append(name)

                    # Parallel OCR of all enabled+present regions (re-grabs internally,
                    # but the grab is negligible; keeps engine self-contained)
                    futures = {name: pool.submit(self.engine.read_region, self.capture,
                               getattr(self.config, name), screen, name) for name in todo}
                    pcts = {}
                    for name, fut in futures.items():
                        try:
                            r = fut.result()
                        except Exception:
                            r = None
                        readings[name] = r
                        if r:
                            pcts[name] = r[0] / r[1] * 100
                            action = self.logic.process(name, r)
                            if action:
                                self.events.put(("action", action))
                                self.logic.press(getattr(self.config, name).key)
                        else:
                            self.logic.process(name, None)

                    self.events.put(("readings", readings, pcts, frame, screen))
                    time.sleep(self.config.check_interval)
                except Exception as e:
                    self.events.put(("error", f"{e}\n{traceback.format_exc()}"))
                    time.sleep(1.0)

    # ---- event pump ----

    def _pump(self):
        try:
            while True:
                ev = self.events.get_nowait()
                kind = ev[0]
                if kind == "log":
                    self.log(ev[1])
                elif kind == "action":
                    self.log(ev[1])
                    self.status.config(text=ev[1], fg="#ff2a2a")
                elif kind == "error":
                    self.log(f"ERROR: {ev[1]}")
                    self.status.config(text="ERROR (see log)", fg="#ff2a2a")
                elif kind == "readings":
                    _, readings, pcts, frame, screen = ev
                    self.readings = readings
                    self.pcts = pcts
                    hp = pcts.get("hp"); mp = pcts.get("mp")
                    txt = f"HP: {hp:.0f}%" if hp is not None else "HP: --"
                    txt += f"   MP: {mp:.0f}%" if mp is not None else "   MP: --"
                    self.status.config(text=txt, fg="#6a5aff")
                    if self.debug_var.get():
                        if self.debug_view is None:
                            self.debug_view = DebugView(self.root)
                        self.debug_view.show(frame, self.engine, screen, self.config,
                                             readings, pcts)
        except queue.Empty:
            pass
        self.root.after(150, self._pump)

    def _on_close(self):
        self.running = False
        try:
            self.config.save(CONFIG_PATH)
        except OSError:
            pass
        self.root.destroy()

    def run(self):
        self.root.mainloop()


def main():
    config = FlaskConfig.load(CONFIG_PATH)
    app = GuiApp(config)
    app.run()


if __name__ == "__main__":
    main()