"""
autoFlask v0.6 — PoE2 HP/MP flask automation.
OCR-based detection (digits above orbs) + overlays + in-app log + Pick.
"""
import sys
import os
import re
import time
import json
import threading
import queue
from pathlib import Path
from dataclasses import dataclass, asdict, field
from typing import Optional, Tuple, List

import cv2
import numpy as np
import mss
import pyautogui
import tkinter as tk
from tkinter import ttk, messagebox
from PIL import Image, ImageDraw, ImageTk
import pytesseract

if sys.platform == "win32":
    import keyboard

# ==================== Settings ====================

@dataclass
class OrbConfig:
    enabled: bool = True
    threshold: int = 50
    key: str = "1"
    center: Optional[Tuple[int, int]] = None
    fx: float = 0.0  # anchor as fraction of screen width
    fy: float = 0.0  # anchor as fraction of screen height
    radius: int = 40
    text_region: Optional[Tuple[int, int, int, int]] = None  # region above orb for OCR
    hue_lower: int = 0
    hue_upper: int = 10
    sat_min: int = 100
    val_min: int = 100

# Orb anchor fractions (verified on real PoE2 HUD 2559x1439) — resolution-independent
HP_FX, HP_FY = 0.0903, 0.7632  # orb center (not digits)
MP_FX, MP_FY = 0.9522, 0.7632
# Text block offsets as fractions of resolution (digits sit above orb center)
TEXT_DY = 0.148
TEXT_DX = 0.0098
TEXT_W = 0.11
TEXT_H = 0.021

# PRECISE digit regions from real screenshot (2559x1439) — use these directly
HP_TEXT_FX, HP_TEXT_FY, HP_TEXT_FW, HP_TEXT_FH = 0.0754, 0.7422, 0.0258, 0.0327
MP_TEXT_FX, MP_TEXT_FY, MP_TEXT_FW, MP_TEXT_FH = 0.9347, 0.7422, 0.0332, 0.0327

@dataclass
class FlaskConfig:
    capture_region: Optional[Tuple[int, int, int, int]] = None
    hp: OrbConfig = field(default_factory=lambda: OrbConfig(key="1", fx=HP_FX, fy=HP_FY,
                                                             text_region=None))  # will use HP_TEXT_F*
    mp: OrbConfig = field(default_factory=lambda: OrbConfig(key="2", fx=MP_FX, fy=MP_FY,
                                                             hue_lower=100, hue_upper=130,
                                                             text_region=None))  # will use MP_TEXT_F*
    check_interval: float = 0.5
    cooldown: float = 0.0
    killswitch: str = "f8"
    resolution: str = "Auto"

    def save(self, path: str):
        with open(path, "w", encoding="utf-8") as f:
            json.dump(asdict(self), f, indent=2, ensure_ascii=False)

    @classmethod
    def load(cls, path: str) -> "FlaskConfig":
        with open(path, "r", encoding="utf-8") as f:
            data = json.load(f)
        cfg = cls()
        if data.get("capture_region"):
            cfg.capture_region = tuple(data["capture_region"])
        for key in ("hp", "mp"):
            if data.get(key):
                orb_data = data[key]
                orb = getattr(cfg, key)
                orb.enabled = orb_data.get("enabled", orb.enabled)
                orb.threshold = orb_data.get("threshold", orb.threshold)
                orb.key = orb_data.get("key", orb.key)
                if orb_data.get("center"):
                    orb.center = tuple(orb_data["center"])
                if orb_data.get("fx") is not None:
                    orb.fx = orb_data["fx"]
                if orb_data.get("fy") is not None:
                    orb.fy = orb_data["fy"]
                if orb_data.get("text_region"):
                    orb.text_region = tuple(orb_data["text_region"])
                orb.radius = orb_data.get("radius", orb.radius)
                orb.hue_lower = orb_data.get("hue_lower", orb.hue_lower)
                orb.hue_upper = orb_data.get("hue_upper", orb.hue_upper)
                orb.sat_min = orb_data.get("sat_min", orb.sat_min)
                orb.val_min = orb_data.get("val_min", orb.val_min)
        cfg.check_interval = data.get("check_interval", cfg.check_interval)
        cfg.cooldown = data.get("cooldown", cfg.cooldown)
        cfg.killswitch = data.get("killswitch", cfg.killswitch)
        cfg.resolution = data.get("resolution", cfg.resolution)
        return cfg

# ==================== Tesseract path ====================

def setup_tesseract():
    """Find tesseract.exe: PyInstaller bundle or system PATH. Add bundle to PATH for DLL resolution."""
    if getattr(sys, 'frozen', False):
        bundle_dir = sys._MEIPASS
        # CRITICAL: Add bundle to PATH so tesseract.exe finds its DLLs (libleptonica-6, etc.)
        # PyInstaller extracts binaries here, but Windows DLL loader doesn't search _MEIPASS by default
        os.environ["PATH"] = bundle_dir + os.pathsep + os.environ.get("PATH", "")
        # CRITICAL: tesseract.exe has hardcoded build-time tessdata path; override via TESSDATA_PREFIX
        tessdata_dir = os.path.join(bundle_dir, "tessdata")
        if os.path.isdir(tessdata_dir):
            os.environ["TESSDATA_PREFIX"] = tessdata_dir
        tess_path = os.path.join(bundle_dir, "tesseract.exe")
        if os.path.exists(tess_path):
            pytesseract.pytesseract.tesseract_cmd = tess_path
            return True
    tess_path = r"C:\Program Files\Tesseract-OCR\tesseract.exe"
    if os.path.exists(tess_path):
        pytesseract.pytesseract.tesseract_cmd = tess_path
        return True
    return False

def resolve_screen_size(config: FlaskConfig) -> Tuple[int, int]:
    """Screen size to use: explicit resolution from config, else primary monitor."""
    res = config.resolution
    if res and res != "Auto":
        try:
            w, h = res.split("x")
            return int(w), int(h)
        except ValueError:
            pass
    try:
        with mss.mss() as sct:
            m = sct.monitors[1]
            return m["width"], m["height"]
    except Exception:
        return 1920, 1080


def apply_resolution(config: FlaskConfig, screen: Tuple[int, int]) -> None:
    """Recompute orb centers and OCR text regions from fractions for given screen size.
    Uses PRECISE digit regions from real screenshot (HP_TEXT_F*, MP_TEXT_F*) instead of generic offsets."""
    w, h = screen
    # HP orb center + digit region
    config.hp.center = (int(w * HP_FX), int(h * HP_FY))
    config.hp.text_region = (int(w * HP_TEXT_FX), int(h * HP_TEXT_FY),
                             int(w * HP_TEXT_FW), int(h * HP_TEXT_FH))
    # MP orb center + digit region
    config.mp.center = (int(w * MP_FX), int(h * MP_FY))
    config.mp.text_region = (int(w * MP_TEXT_FX), int(h * MP_TEXT_FY),
                             int(w * MP_TEXT_FW), int(h * MP_TEXT_FH))

class ScreenCapture:
    def __init__(self, region: Optional[Tuple[int, int, int, int]] = None):
        self.sct = mss.mss()
        self.region = region

    def resolution(self) -> Tuple[int, int]:
        m = self.sct.monitors[1]
        return m["width"], m["height"]

    def grab(self) -> Optional[np.ndarray]:
        try:
            if self.region:
                monitor = {"left": self.region[0], "top": self.region[1],
                           "width": self.region[2], "height": self.region[3]}
            else:
                monitor = self.sct.monitors[1]
            img = self.sct.grab(monitor)
            frame = np.array(img)
            return cv2.cvtColor(frame, cv2.COLOR_BGRA2BGR)
        except Exception:
            return None

# ==================== OCR detection ====================

class OCRCDetector:
    """Read 'HP 46/461' or 'MP 446/464' digits above orbs."""

    def __init__(self):
        self.last_pct: dict[str, float] = {"hp": 100.0, "mp": 100.0}

    def extract_numbers(self, frame: np.ndarray, region: Tuple[int, int, int, int]) -> Optional[Tuple[int, int]]:
        """OCR region, return (current, max) from 'X/Y' pattern."""
        x, y, w, h = region
        roi = frame[y:y+h, x:x+w]
        if roi.size == 0:
            return None
        # Preprocess: grayscale, upscale x4, binarize (verified on real PoE2 HUD)
        gray = cv2.cvtColor(roi, cv2.COLOR_BGR2GRAY)
        big = cv2.resize(gray, None, fx=4, fy=4, interpolation=cv2.INTER_CUBIC)
        _, thresh = cv2.threshold(big, 127, 255, cv2.THRESH_BINARY)
        # OCR with digits-only whitelist
        config = "--psm 7 -c tessedit_char_whitelist=0123456789/"
        text = pytesseract.image_to_string(thresh, config=config)
        # Log raw OCR text (first 5 captures)
        if not hasattr(self, '_ocr_log_count'):
            self._ocr_log_count = 0
        if self._ocr_log_count < 5:
            print(f"[OCR RAW] region={region} text={repr(text)}")
            self._ocr_log_count += 1
        # Save OCR debug screenshot (first 3 captures only)
        if not hasattr(self, '_debug_count'):
            self._debug_count = 0
        if self._debug_count < 3:
            debug_path = Path.cwd() / f"ocr_debug_{self._debug_count}_{region[2]}x{region[3]}.png"
            cv2.imwrite(str(debug_path), thresh)
            self._debug_count += 1
        # Parse "46/461" or "446/464"
        match = re.search(r"(\d+)\s*/\s*(\d+)", text)
        if match:
            return int(match.group(1)), int(match.group(2))
        return None

    def update(self, frame: np.ndarray, config: FlaskConfig) -> dict:
        """Returns {'hp': (cur, mx, pct) | None, 'mp': ...}."""
        res = {}
        for name, orb in (("hp", config.hp), ("mp", config.mp)):
            if orb.enabled and orb.text_region:
                nums = self.extract_numbers(frame, orb.text_region)
                if nums:
                    cur, mx = nums
                    pct = (cur / mx * 100) if mx > 0 else 0.0
                    self.last_pct[name] = pct
                    res[name] = (cur, mx, pct)
                else:
                    res[name] = None
            else:
                res[name] = None
        return res

# ==================== Flask manager ====================

class FlaskManager:
    def __init__(self, config: FlaskConfig):
        self.config = config
        self.last_use: dict[str, float] = {"hp": 0.0, "mp": 0.0}
        self.paused = False
        self.killswitch_active = False

    def use_flask(self, which: str):
        key = self.config.hp.key if which == "hp" else self.config.mp.key
        if sys.platform == "win32":
            keyboard.press_and_release(key)
        else:
            pyautogui.press(key)

    def check_and_use(self, hp_pct: float, mp_pct: float) -> List[str]:
        if self.paused or self.killswitch_active:
            return []
        now = time.time()
        actions = []
        if self.config.hp.enabled and hp_pct < self.config.hp.threshold:
            if now - self.last_use["hp"] >= self.config.cooldown:
                self.use_flask("hp")
                self.last_use["hp"] = now
                actions.append(f"HP {hp_pct:.0f}% < {self.config.hp.threshold}% -> key '{self.config.hp.key}'")
        if self.config.mp.enabled and mp_pct < self.config.mp.threshold:
            if now - self.last_use["mp"] >= self.config.cooldown:
                self.use_flask("mp")
                self.last_use["mp"] = now
                actions.append(f"MP {mp_pct:.0f}% < {self.config.mp.threshold}% -> key '{self.config.mp.key}'")
        return actions

# ==================== Engine ====================

class AutoFlaskEngine:
    def __init__(self, config: FlaskConfig):
        self.config = config
        self.capture = ScreenCapture(config.capture_region)
        self.detector = OCRCDetector()
        self.manager = FlaskManager(config)
        self.running = False
        self.thread: Optional[threading.Thread] = None
        self.events: "queue.Queue" = queue.Queue()

    def start(self):
        self.running = True
        self.thread = threading.Thread(target=self._loop, daemon=True)
        self.thread.start()

    def stop(self):
        self.running = False
        if self.thread:
            self.thread.join(timeout=2.0)

    def toggle_killswitch(self):
        self.manager.killswitch_active = not self.manager.killswitch_active
        return self.manager.killswitch_active

    def _loop(self):
        while self.running:
            try:
                frame = self.capture.grab()
                if frame is None:
                    self.events.put(("error", "screen grab failed"))
                    time.sleep(1.0)
                    continue
                res = self.detector.update(frame, self.config)
                hp = res["hp"]
                mp = res["mp"]
                hp_pct = hp[2] if hp else self.detector.last_pct["hp"]
                mp_pct = mp[2] if mp else self.detector.last_pct["mp"]
                self.events.put(("status", hp_pct, mp_pct))
                # Detailed per-check log (for verification)
                if hp:
                    self.events.put(("log", f"HP: {hp[0]}/{hp[1]} = {hp[2]:.1f}% (порог {self.config.hp.threshold}%)"))
                else:
                    self.events.put(("log", "HP: OCR не распознан"))
                if mp:
                    self.events.put(("log", f"MP: {mp[0]}/{mp[1]} = {mp[2]:.1f}% (порог {self.config.mp.threshold}%)"))
                else:
                    self.events.put(("log", "MP: OCR не распознан"))
                for action in self.manager.check_and_use(hp_pct, mp_pct):
                    self.events.put(("action", action))
                time.sleep(self.config.check_interval)
            except Exception as e:
                self.events.put(("error", str(e)))
                time.sleep(1.0)

# ==================== Orb overlay window ====================

class OrbOverlay:
    """Small borderless window: circle filled from bottom + percent + threshold line."""

    SIZE = 130

    def __init__(self, root, title: str, color: Tuple[int, int, int]):
        self.color = color
        self.win = tk.Toplevel(root)
        self.win.title(title)
        self.win.configure(bg="#141414")
        self.win.attributes("-topmost", True)
        self.win.overrideredirect(True)
        self.win.geometry(f"{self.SIZE}x{self.SIZE + 22}+30+30")
        self.canvas = tk.Canvas(self.win, width=self.SIZE, height=self.SIZE,
                                bg="#141414", highlightthickness=0)
        self.canvas.pack()
        self.label = tk.Label(self.win, text="--%", bg="#141414", fg="#e0e0e0",
                              font=("Consolas", 11, "bold"))
        self.label.pack()
        self._photo = None

    def move(self, x: int, y: int):
        self.win.geometry(f"+{x}+{y}")

    def render(self, pct: float, threshold: int):
        s = self.SIZE
        img = Image.new("RGBA", (s, s), (20, 20, 20, 255))
        d = ImageDraw.Draw(img)
        box = [4, 4, s - 4, s - 4]
        mask = Image.new("L", (s, s), 0)
        ImageDraw.Draw(mask).ellipse(box, fill=255)
        fill = Image.new("RGBA", (s, s), (0, 0, 0, 0))
        fh = int((s - 8) * max(0.0, min(100.0, pct)) / 100)
        if fh > 0:
            ImageDraw.Draw(fill).rectangle([4, s - 4 - fh, s - 4, s - 4],
                                           fill=self.color + (255,))
        img.paste(fill, (0, 0), mask)
        d.ellipse(box, outline=(150, 150, 150), width=3)
        ty = 4 + int((s - 8) * (1 - threshold / 100))
        d.line([6, ty, s - 6, ty], fill=(255, 210, 0), width=2)
        self._photo = ImageTk.PhotoImage(img)
        self.canvas.delete("all")
        self.canvas.create_image(0, 0, image=self._photo, anchor="nw")
        danger = pct < threshold
        self.label.config(text=f"{pct:.0f}%", fg="#ff5252" if danger else "#e0e0e0")

# ==================== GUI ====================

def run_gui(config_path: str):
    config = FlaskConfig.load(config_path) if Path(config_path).exists() else FlaskConfig()
    log_path = Path(config_path).parent / "autoFlask.log"

    screen = resolve_screen_size(config)
    apply_resolution(config, screen)

    root = tk.Tk()
    root.title("autoFlask - PoE2")
    root.geometry("600x900")
    root.configure(bg="#0d1117")
    root.resizable(False, False)

    style = ttk.Style()
    style.theme_use("clam")
    style.configure("TFrame", background="#0d1117")
    style.configure("TLabel", background="#0d1117", foreground="#c9d1d9", font=("Segoe UI", 10))
    style.configure("TLabelframe", background="#0d1117", foreground="#58a6ff", font=("Segoe UI", 10, "bold"))
    style.configure("TLabelframe.Label", background="#0d1117", foreground="#58a6ff")
    style.configure("TButton", background="#21262d", foreground="#c9d1d9", font=("Segoe UI", 10), borderwidth=1)
    style.map("TButton", background=[("active", "#30363d"), ("pressed", "#161b22")])
    style.configure("TCheckbutton", background="#0d1117", foreground="#c9d1d9")
    style.configure("TCombobox", fieldbackground="#161b22", background="#21262d", foreground="#c9d1d9")

    engine = AutoFlaskEngine(config)
    overlays: dict[str, OrbOverlay] = {}

    def log_line(msg: str):
        line = f"[{time.strftime('%H:%M:%S')}] {msg}"
        log_text.insert(tk.END, line + "\n")
        log_text.see(tk.END)
        try:
            with open(log_path, "a", encoding="utf-8") as f:
                f.write(line + "\n")
        except OSError:
            pass

    # ---- LOG (in-app) ----
    log_frame = ttk.LabelFrame(root, text="Log", padding=5)
    log_frame.pack(fill=tk.BOTH, expand=True, padx=10, pady=5)
    log_text = tk.Text(log_frame, height=14, bg="#010409", fg="#7ee787",
                       wrap=tk.WORD, font=("Consolas", 9), relief=tk.FLAT, borderwidth=0)
    log_text.pack(fill=tk.BOTH, expand=True)

    # ---- status ----
    status_label = tk.Label(root, text="Stopped", font=("Segoe UI", 13, "bold"),
                            bg="#0d1117", fg="#58a6ff")
    status_label.pack(pady=8)

    # ---- resolution menu ----
    RES_OPTIONS = ["Auto", "1920x1080", "2560x1440", "2559x1439", "1280x720", "1600x900", "3440x1440"]
    res_frame = ttk.LabelFrame(root, text="Resolution", padding=6)
    res_frame.pack(fill=tk.X, padx=10, pady=4)
    res_var = tk.StringVar(value=config.resolution if config.resolution in RES_OPTIONS else "Auto")
    res_combo = ttk.Combobox(res_frame, textvariable=res_var, values=RES_OPTIONS,
                             state="readonly", width=14)
    res_combo.pack(side=tk.LEFT)
    res_info = ttk.Label(res_frame, text=f"current: {screen[0]}x{screen[1]}")
    res_info.pack(side=tk.LEFT, padx=10)

    def apply_res(*_args):
        apply_resolution(config, screen)
        center_hp_txt.config(text=str(config.hp.center))
        center_mp_txt.config(text=str(config.mp.center))
        log_line(f"Resolution applied: {res_var.get()} -> {screen[0]}x{screen[1]}")

    res_combo.bind("<<ComboboxSelected>>", apply_res)

    # ---- orb settings ----
    def orb_panel(name: str, orb: OrbConfig, title: str):
        frame = ttk.LabelFrame(root, text=title, padding=10)
        frame.pack(fill=tk.X, padx=10, pady=5)
        enabled = tk.BooleanVar(value=orb.enabled)
        ttk.Checkbutton(frame, text="Enabled", variable=enabled).pack(side=tk.LEFT)
        thresh = tk.IntVar(value=orb.threshold)
        ttk.Label(frame, text="Threshold:").pack(side=tk.LEFT, padx=(15, 4))
        ttk.Scale(frame, from_=0, to=100, variable=thresh).pack(side=tk.LEFT, fill=tk.X, expand=True)
        tlabel = ttk.Label(frame, text=f"{orb.threshold}%", font=("Segoe UI", 10, "bold"), foreground="#f0883e")
        tlabel.pack(side=tk.LEFT, padx=6)
        thresh.trace_add("write", lambda *a: tlabel.config(text=f"{thresh.get()}%"))
        key = tk.StringVar(value=orb.key)
        ttk.Label(frame, text="Key:").pack(side=tk.LEFT, padx=(15, 4))
        key_entry = ttk.Entry(frame, textvariable=key, width=4, font=("Consolas", 10, "bold"), justify=tk.CENTER)
        key_entry.pack(side=tk.LEFT)
        center_txt = ttk.Label(frame, text=str(orb.center or "not set"), font=("Consolas", 9), foreground="#8b949e")
        center_txt.pack(side=tk.LEFT, padx=15)

        def pick():
            status_label.config(text=f"Pick {name}: click the orb in 3 sec...", fg="#ffb74d")
            root.after(3000, _do_pick)

        def _do_pick():
            pos = pyautogui.position()
            orb.center = (pos.x, pos.y)
            # Pick overrides fraction anchors too
            orb.fx = pos.x / screen[0]
            orb.fy = pos.y / screen[1]
            orb.text_region = (pos.x - int(screen[0] * TEXT_DX), pos.y - int(screen[1] * TEXT_DY),
                               int(screen[0] * TEXT_W), int(screen[1] * TEXT_H))
            center_txt.config(text=str(orb.center))
            status_label.config(text=f"{name} center set: {orb.center}", fg="#4fc3f7")
            log_line(f"{name} center set to {orb.center}, text_region={orb.text_region}")
            messagebox.showinfo("Pick", f"{name} center set to {orb.center}")

        ttk.Button(frame, text="Pick", width=6, command=pick).pack(side=tk.LEFT, padx=6)

        def apply():
            orb.enabled = enabled.get()
            orb.threshold = thresh.get()
            orb.key = key.get()
        return apply

    apply_hp = orb_panel("HP", config.hp, "HP Flask (red)")
    apply_mp = orb_panel("MP", config.mp, "MP Flask (blue)")

    # ---- buttons ----
    btn_frame = ttk.Frame(root)
    btn_frame.pack(fill=tk.X, padx=10, pady=8)

    def ensure_overlays():
        if "hp" not in overlays:
            overlays["hp"] = OrbOverlay(root, "HP", (220, 40, 40))
            overlays["hp"].move(30, 30)
        if "mp" not in overlays:
            overlays["mp"] = OrbOverlay(root, "MP", (40, 90, 220))
            overlays["mp"].move(30, 200)

    def start():
        apply_hp(); apply_mp()
        ensure_overlays()
        engine.start()
        btn_start.config(state="disabled")
        btn_stop.config(state="normal")
        log_line("START")

    def stop():
        engine.stop()
        btn_start.config(state="normal")
        btn_stop.config(state="disabled")
        status_label.config(text="Stopped")
        log_line("STOP")

    def toggle_kill():
        active = engine.toggle_killswitch()
        btn_kill.config(text="KILL: ON" if active else "KILL: OFF",
                       background="#da3633" if active else "#21262d")
        log_line(f"KILL {'ON' if active else 'OFF'}")

    def save_config():
        apply_hp(); apply_mp()
        config.resolution = res_var.get()
        config.save(config_path)
        log_line(f"Config saved: {config_path}")
        messagebox.showinfo("Saved", f"Config saved to {config_path}")

    btn_start = ttk.Button(btn_frame, text="START", command=start)
    btn_start.pack(side=tk.LEFT, padx=4)
    btn_stop = ttk.Button(btn_frame, text="STOP", command=stop, state="disabled")
    btn_stop.pack(side=tk.LEFT, padx=4)
    btn_kill = tk.Button(btn_frame, text="KILL: OFF", command=toggle_kill,
                        bg="#21262d", fg="#c9d1d9", font=("Segoe UI", 10), 
                        activebackground="#da3633", activeforeground="#ffffff",
                        relief=tk.FLAT, borderwidth=0, padx=10, pady=4)
    btn_kill.pack(side=tk.LEFT, padx=4)
    ttk.Button(btn_frame, text="Save Config", command=save_config).pack(side=tk.RIGHT, padx=4)

    # ---- event pump from worker thread ----
    def pump():
        try:
            while True:
                ev = engine.events.get_nowait()
                kind = ev[0]
                if kind == "status":
                    hp, mp = ev[1], ev[2]
                    status_label.config(text=f"HP: {hp:.1f}%   MP: {mp:.1f}%", fg="#4fc3f7")
                    if "hp" in overlays:
                        overlays["hp"].render(hp, config.hp.threshold)
                    if "mp" in overlays:
                        overlays["mp"].render(mp, config.mp.threshold)
                elif kind == "log":
                    log_line(ev[1])
                elif kind == "action":
                    log_line(ev[1])
                elif kind == "error":
                    log_line(f"ERROR: {ev[1]}")
                    status_label.config(text=f"ERROR: {ev[1]}", fg="#ff5252")
        except queue.Empty:
            pass
        root.after(150, pump)

    if sys.platform == "win32":
        keyboard.add_hotkey(config.killswitch, toggle_kill)

    root.protocol("WM_DELETE_WINDOW", lambda: (engine.stop(), root.destroy()))
    log_line("autoFlask started. Set orb centers with Pick, then START.")
    pump()
    root.mainloop()

# ==================== CLI ====================

def main():
    import argparse
    parser = argparse.ArgumentParser(description="autoFlask - PoE2")
    parser.add_argument("--config", default="config.json")
    parser.add_argument("--init", action="store_true")
    parser.add_argument("--set-center", nargs=2, metavar=("ORB", "X Y"))
    args = parser.parse_args()
    config_path = Path(args.config)

    if args.init:
        FlaskConfig().save(str(config_path))
        print(f"Config created: {config_path}")
        return
    if args.set_center:
        orb_name, coords = args.set_center
        if orb_name not in ("hp", "mp"):
            print("orb must be hp or mp"); return
        x, y = map(int, coords.split())
        cfg = FlaskConfig.load(str(config_path)) if config_path.exists() else FlaskConfig()
        getattr(cfg, orb_name).center = (x, y)
        getattr(cfg, orb_name).text_region = (x - 100, y - 150, 200, 40)
        cfg.save(str(config_path))
        print(f"Set {orb_name} center to ({x}, {y}), text_region=({x-100}, {y-150}, 200, 40)")
        return
    setup_tesseract()
    run_gui(str(config_path))

if __name__ == "__main__":
    main()
