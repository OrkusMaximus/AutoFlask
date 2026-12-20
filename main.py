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
    radius: int = 40
    text_region: Optional[Tuple[int, int, int, int]] = None  # region above orb for OCR
    hue_lower: int = 0
    hue_upper: int = 10
    sat_min: int = 100
    val_min: int = 100

# Verified defaults on real PoE2 HUD (2559x1439); Pick adjusts if resolution differs
DEFAULT_HP_CENTER = (175, 1318)
DEFAULT_HP_TEXT = (100, 1090, 200, 30)
DEFAULT_MP_CENTER = (2382, 1318)
DEFAULT_MP_TEXT = (2280, 1085, 280, 35)

@dataclass
class FlaskConfig:
    capture_region: Optional[Tuple[int, int, int, int]] = None
    hp: OrbConfig = field(default_factory=lambda: OrbConfig(
        key="1", center=DEFAULT_HP_CENTER, text_region=DEFAULT_HP_TEXT))
    mp: OrbConfig = field(default_factory=lambda: OrbConfig(
        key="2", center=DEFAULT_MP_CENTER, text_region=DEFAULT_MP_TEXT,
        hue_lower=100, hue_upper=130))
    check_interval: float = 0.5
    cooldown: float = 0.0
    killswitch: str = "f8"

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
        return cfg

# ==================== Tesseract path ====================

def setup_tesseract():
    """Find tesseract.exe: PyInstaller bundle or system PATH."""
    if getattr(sys, 'frozen', False):
        bundle_dir = sys._MEIPASS
        tess_path = os.path.join(bundle_dir, "tesseract.exe")
        if os.path.exists(tess_path):
            pytesseract.pytesseract.tesseract_cmd = tess_path
            return True
    tess_path = r"C:\Program Files\Tesseract-OCR\tesseract.exe"
    if os.path.exists(tess_path):
        pytesseract.pytesseract.tesseract_cmd = tess_path
        return True
    return False

# ==================== Screen capture ====================

class ScreenCapture:
    def __init__(self, region: Optional[Tuple[int, int, int, int]] = None):
        self.sct = mss.mss()
        self.region = region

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
        # Parse "46/461" or "446/464"
        match = re.search(r"(\d+)\s*/\s*(\d+)", text)
        if match:
            return int(match.group(1)), int(match.group(2))
        return None

    def update(self, frame: np.ndarray, config: FlaskConfig) -> Tuple[float, float]:
        # HP: OCR text_region above orb
        if config.hp.enabled and config.hp.text_region:
            nums = self.extract_numbers(frame, config.hp.text_region)
            if nums:
                cur, mx = nums
                self.last_pct["hp"] = (cur / mx * 100) if mx > 0 else 0.0
        # MP: OCR text_region above orb
        if config.mp.enabled and config.mp.text_region:
            nums = self.extract_numbers(frame, config.mp.text_region)
            if nums:
                cur, mx = nums
                self.last_pct["mp"] = (cur / mx * 100) if mx > 0 else 0.0
        return self.last_pct["hp"], self.last_pct["mp"]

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
                hp_pct, mp_pct = self.detector.update(frame, self.config)
                self.events.put(("status", (hp_pct, mp_pct)))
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

    root = tk.Tk()
    root.title("autoFlask - PoE2")
    root.geometry("560x760")
    root.configure(bg="#1e1e1e")

    style = ttk.Style()
    style.theme_use("clam")
    style.configure("TFrame", background="#1e1e1e")
    style.configure("TLabel", background="#1e1e1e", foreground="#e0e0e0")
    style.configure("TButton", background="#2d2d2d", foreground="#e0e0e0")
    style.map("TButton", background=[("active", "#3d3d3d")])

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
    log_text = tk.Text(log_frame, height=14, bg="#141414", fg="#b8e986",
                       wrap=tk.WORD, font=("Consolas", 9))
    log_text.pack(fill=tk.BOTH, expand=True)

    # ---- status ----
    status_label = tk.Label(root, text="Stopped", font=("Segoe UI", 12),
                            bg="#1e1e1e", fg="#4fc3f7")
    status_label.pack()

    # ---- orb settings ----
    def orb_panel(name: str, orb: OrbConfig, title: str):
        frame = ttk.LabelFrame(root, text=title, padding=8)
        frame.pack(fill=tk.X, padx=10, pady=4)
        enabled = tk.BooleanVar(value=orb.enabled)
        ttk.Checkbutton(frame, text="Enabled", variable=enabled).pack(side=tk.LEFT)
        thresh = tk.IntVar(value=orb.threshold)
        ttk.Label(frame, text="Threshold:").pack(side=tk.LEFT, padx=(10, 2))
        ttk.Scale(frame, from_=0, to=100, variable=thresh).pack(side=tk.LEFT, fill=tk.X, expand=True)
        tlabel = ttk.Label(frame, text=f"{orb.threshold}%")
        tlabel.pack(side=tk.LEFT, padx=4)
        thresh.trace_add("write", lambda *a: tlabel.config(text=f"{thresh.get()}%"))
        key = tk.StringVar(value=orb.key)
        ttk.Label(frame, text="Key:").pack(side=tk.LEFT, padx=(10, 2))
        ttk.Entry(frame, textvariable=key, width=4).pack(side=tk.LEFT)
        center_txt = ttk.Label(frame, text=str(orb.center or "not set"))
        center_txt.pack(side=tk.LEFT, padx=10)

        def pick():
            status_label.config(text=f"Pick {name}: click the orb in 3 sec...", fg="#ffb74d")
            root.after(3000, _do_pick)

        def _do_pick():
            pos = pyautogui.position()
            orb.center = (pos.x, pos.y)
            # Auto-set text_region: 150px above orb, 200px wide, 40px tall
            # Verified offsets on real PoE2 HUD: text sits ~228px above orb center
            orb.text_region = (pos.x - 80, pos.y - 230, 240, 40)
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
    btn_frame.pack(fill=tk.X, padx=10, pady=6)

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
        btn_kill.config(text="KILL: ON" if active else "KILL: OFF")
        log_line(f"KILL {'ON' if active else 'OFF'}")

    def save_config():
        apply_hp(); apply_mp()
        config.save(config_path)
        log_line(f"Config saved: {config_path}")
        messagebox.showinfo("Saved", f"Config saved to {config_path}")

    btn_start = ttk.Button(btn_frame, text="START", command=start)
    btn_start.pack(side=tk.LEFT, padx=4)
    btn_stop = ttk.Button(btn_frame, text="STOP", command=stop, state="disabled")
    btn_stop.pack(side=tk.LEFT, padx=4)
    btn_kill = ttk.Button(btn_frame, text="KILL: OFF", command=toggle_kill)
    btn_kill.pack(side=tk.LEFT, padx=4)
    ttk.Button(btn_frame, text="Save Config", command=save_config).pack(side=tk.LEFT, padx=4)

    # ---- event pump from worker thread ----
    def pump():
        try:
            while True:
                kind, payload = engine.events.get_nowait()
                if kind == "status":
                    hp, mp = payload
                    status_label.config(text=f"HP: {hp:.1f}%   MP: {mp:.1f}%", fg="#4fc3f7")
                    if "hp" in overlays:
                        overlays["hp"].render(hp, config.hp.threshold)
                    if "mp" in overlays:
                        overlays["mp"].render(mp, config.mp.threshold)
                elif kind == "action":
                    log_line(payload)
                elif kind == "error":
                    log_line(f"ERROR: {payload}")
                    status_label.config(text=f"ERROR: {payload}", fg="#ff5252")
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
