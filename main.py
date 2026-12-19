"""
autoFlask — автоматическое использование HP/MP фляг в PoE2.
Realtime bars, drag-выбор orb, live preview, log, kill-switch F8.
"""
import sys
import os
import time
import json
import threading
from pathlib import Path
from dataclasses import dataclass, asdict, field
from typing import Optional, Tuple, List

import cv2
import numpy as np
import mss
import pyautogui

if sys.platform == "win32":
    import keyboard

# ==================== Настройки ====================

@dataclass
class OrbConfig:
    enabled: bool = True
    threshold: int = 50
    key: str = "1"
    center: Optional[Tuple[int, int]] = None
    radius: int = 40
    hue_lower: int = 0
    hue_upper: int = 10
    sat_min: int = 100
    val_min: int = 100

@dataclass
class FlaskConfig:
    capture_region: Optional[Tuple[int, int, int, int]] = None
    hp: OrbConfig = field(default_factory=lambda: OrbConfig(key="1"))
    mp: OrbConfig = field(default_factory=lambda: OrbConfig(key="2", hue_lower=100, hue_upper=130))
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
                orb.radius = orb_data.get("radius", orb.radius)
                orb.hue_lower = orb_data.get("hue_lower", orb.hue_lower)
                orb.hue_upper = orb_data.get("hue_upper", orb.hue_upper)
                orb.sat_min = orb_data.get("sat_min", orb.sat_min)
                orb.val_min = orb_data.get("val_min", orb.val_min)
        cfg.check_interval = data.get("check_interval", cfg.check_interval)
        cfg.cooldown = data.get("cooldown", cfg.cooldown)
        cfg.killswitch = data.get("killswitch", cfg.killswitch)
        return cfg

# ==================== Скриншот ====================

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

# ==================== Детектор orbs ====================

class OrbDetector:
    def __init__(self):
        self.last_pct: dict[str, float] = {"hp": 100.0, "mp": 100.0}
    
    def detect_circle(self, frame: np.ndarray, center: Tuple[int, int], 
                     radius: int) -> Optional[Tuple[int, int, int]]:
        cx, cy = center
        r_min, r_max = max(10, radius - 20), radius + 20
        x1, y1 = max(0, cx - r_max), max(0, cy - r_max)
        x2, y2 = min(frame.shape[1], cx + r_max), min(frame.shape[0], cy + r_max)
        roi = frame[y1:y2, x1:x2]
        if roi.size == 0:
            return None
        
        gray = cv2.cvtColor(roi, cv2.COLOR_BGR2GRAY)
        gray = cv2.GaussianBlur(gray, (9, 9), 2)
        circles = cv2.HoughCircles(gray, cv2.HOUGH_GRADIENT, dp=1.2, minDist=50,
                                   param1=50, param2=30, minRadius=r_min, maxRadius=r_max)
        if circles is not None:
            c = circles[0][0]
            return (int(c[0]) + x1, int(c[1]) + y1, int(c[2]))
        return None
    
    def detect_fill_percent(self, frame: np.ndarray, center: Tuple[int, int], 
                           radius: int, orb: OrbConfig) -> float:
        cx, cy = center
        x1, y1 = max(0, cx - radius), max(0, cy - radius)
        x2, y2 = min(frame.shape[1], cx + radius), min(frame.shape[0], cy + radius)
        roi = frame[y1:y2, x1:x2]
        if roi.size == 0:
            return 0.0
        
        hsv = cv2.cvtColor(roi, cv2.COLOR_BGR2HSV)
        lower = np.array([orb.hue_lower, orb.sat_min, orb.val_min])
        upper = np.array([orb.hue_upper, 255, 255])
        mask = cv2.inRange(hsv, lower, upper)
        
        h, w = mask.shape
        circle_mask = np.zeros((h, w), dtype=np.uint8)
        cv2.circle(circle_mask, (cx - x1, cy - y1), radius, 255, -1)
        
        filled = cv2.bitwise_and(mask, circle_mask)
        fill_ratio = np.count_nonzero(filled) / max(1, np.count_nonzero(circle_mask))
        return fill_ratio * 100.0
    
    def update(self, frame: np.ndarray, config: FlaskConfig) -> Tuple[float, float]:
        if config.hp.enabled and config.hp.center:
            detected = self.detect_circle(frame, config.hp.center, config.hp.radius)
            if detected:
                config.hp.center = (detected[0], detected[1])
                config.hp.radius = detected[2]
            self.last_pct["hp"] = self.detect_fill_percent(
                frame, config.hp.center, config.hp.radius, config.hp)
        
        if config.mp.enabled and config.mp.center:
            detected = self.detect_circle(frame, config.mp.center, config.mp.radius)
            if detected:
                config.mp.center = (detected[0], detected[1])
                config.mp.radius = detected[2]
            self.last_pct["mp"] = self.detect_fill_percent(
                frame, config.mp.center, config.mp.radius, config.mp)
        
        return self.last_pct["hp"], self.last_pct["mp"]

# ==================== Менеджер фляг ====================

class FlaskManager:
    def __init__(self, config: FlaskConfig):
        self.config = config
        self.last_use: dict[str, float] = {"hp": 0.0, "mp": 0.0}
        self.paused = False
        self.killswitch_active = False
    
    def use_flask(self, which: str):
        if sys.platform == "win32":
            keyboard.press_and_release(self.config.hp.key if which == "hp" else self.config.mp.key)
        else:
            pyautogui.press(self.config.hp.key if which == "hp" else self.config.mp.key)
    
    def check_and_use(self, hp_pct: float, mp_pct: float) -> List[str]:
        if self.paused or self.killswitch_active:
            return []
        now = time.time()
        actions = []
        
        if self.config.hp.enabled and hp_pct < self.config.hp.threshold:
            if now - self.last_use["hp"] >= self.config.cooldown:
                self.use_flask("hp")
                self.last_use["hp"] = now
                actions.append(f"HP {hp_pct:.0f}% -> {self.config.hp.key}")
        
        if self.config.mp.enabled and mp_pct < self.config.mp.threshold:
            if now - self.last_use["mp"] >= self.config.cooldown:
                self.use_flask("mp")
                self.last_use["mp"] = now
                actions.append(f"MP {mp_pct:.0f}% -> {self.config.mp.key}")
        
        return actions

# ==================== Главный движок ====================

class AutoFlaskEngine:
    def __init__(self, config: FlaskConfig, on_action=None, on_status=None, on_frame=None):
        self.config = config
        self.capture = ScreenCapture(config.capture_region)
        self.detector = OrbDetector()
        self.manager = FlaskManager(config)
        self.running = False
        self.thread: Optional[threading.Thread] = None
        self.on_action = on_action
        self.on_status = on_status
        self.on_frame = on_frame
        self.last_frame: Optional[np.ndarray] = None
    
    def start(self):
        self.running = True
        self.thread = threading.Thread(target=self._loop, daemon=True)
        self.thread.start()
    
    def stop(self):
        self.running = False
        if self.thread:
            self.thread.join(timeout=2.0)
    
    def pause(self):
        self.manager.paused = True
    
    def resume(self):
        self.manager.paused = False
    
    def toggle_killswitch(self):
        self.manager.killswitch_active = not self.manager.killswitch_active
    
    def _loop(self):
        while self.running:
            try:
                frame = self.capture.grab()
                if frame is None:
                    time.sleep(1.0)
                    continue
                self.last_frame = frame
                hp_pct, mp_pct = self.detector.update(frame, self.config)
                actions = self.manager.check_and_use(hp_pct, mp_pct)
                
                if self.on_status:
                    self.on_status(hp_pct, mp_pct)
                for action in actions:
                    if self.on_action:
                        self.on_action(action)
                if self.on_frame:
                    self.on_frame(frame)
                
                time.sleep(self.config.check_interval)
            except Exception as e:
                if self.on_status:
                    self.on_status(-1, -1, str(e))
                time.sleep(1.0)

# ==================== GUI ====================

def run_gui(config_path: str):
    import tkinter as tk
    from tkinter import ttk, messagebox, colorchooser
    
    if Path(config_path).exists():
        config = FlaskConfig.load(config_path)
    else:
        config = FlaskConfig()
    
    root = tk.Tk()
    root.title("autoFlask — PoE2")
    root.geometry("800x900")
    root.configure(bg="#1e1e1e")
    
    style = ttk.Style()
    style.theme_use("clam")
    style.configure("TFrame", background="#1e1e1e")
    style.configure("TLabel", background="#1e1e1e", foreground="#e0e0e0")
    style.configure("TButton", background="#2d2d2d", foreground="#e0e0e0")
    style.configure("TCheckbutton", background="#1e1e1e", foreground="#e0e0e0")
    style.map("TButton", background=[("active", "#3d3d3d")])
    
    engine = AutoFlaskEngine(config)
    
    # Live preview
    preview_label = tk.Label(root, bg="#000000")
    preview_label.pack(pady=5)
    
    # Realtime bars
    bars_frame = ttk.Frame(root)
    bars_frame.pack(fill=tk.X, padx=10, pady=5)
    
    hp_bar = tk.Canvas(bars_frame, height=30, bg="#2d2d2d", highlightthickness=0)
    hp_bar.pack(fill=tk.X, pady=2)
    mp_bar = tk.Canvas(bars_frame, height=30, bg="#2d2d2d", highlightthickness=0)
    mp_bar.pack(fill=tk.X, pady=2)
    
    def update_bar(canvas, pct, color_safe, color_warn, color_danger):
        canvas.delete("all")
        width = canvas.winfo_width() or 780
        fill_width = int(width * pct / 100)
        if pct > 60:
            color = color_safe
        elif pct > 30:
            color = color_warn
        else:
            color = color_danger
        canvas.create_rectangle(0, 0, fill_width, 30, fill=color, outline="")
        canvas.create_text(width//2, 15, text=f"{pct:.1f}%", fill="#ffffff", font=("Segoe UI", 10, "bold"))
    
    # Status
    status_label = tk.Label(root, text="HP: --%  MP: --%", font=("Segoe UI", 12),
                           bg="#1e1e1e", fg="#4fc3f7")
    status_label.pack()
    
    # Log
    log_text = tk.Text(root, height=6, bg="#2d2d2d", fg="#e0e0e0", wrap=tk.WORD)
    log_text.pack(fill=tk.BOTH, expand=True, padx=10, pady=5)
    
    def on_status(hp, mp, err=None):
        if err:
            status_label.config(text=f"ERROR: {err}", fg="#ff5252")
        else:
            status_label.config(text=f"HP: {hp:.1f}%  MP: {mp:.1f}%", fg="#4fc3f7")
            update_bar(hp_bar, hp, "#4caf50", "#ff9800", "#f44336")
            update_bar(mp_bar, mp, "#2196f3", "#ff9800", "#f44336")
    
    def on_action(action):
        log_text.insert(tk.END, f"[{time.strftime('%H:%M:%S')}] {action}\n")
        log_text.see(tk.END)
    
    def on_frame(frame):
        # Конвертировать BGR -> RGB для tkinter
        rgb = cv2.cvtColor(frame, cv2.COLOR_BGR2RGB)
        # Уменьшить для превью
        h, w = rgb.shape[:2]
        scale = min(400/w, 300/h)
        new_w, new_h = int(w*scale), int(h*scale)
        rgb = cv2.resize(rgb, (new_w, new_h))
        photo = tk.PhotoImage(data=cv2.imencode('.png', rgb)[1].tobytes())
        preview_label.config(image=photo)
        preview_label.photo = photo  # keep reference
    
    engine.on_status = on_status
    engine.on_action = on_action
    engine.on_frame = on_frame
    
    # HP settings
    hp_frame = ttk.LabelFrame(root, text="HP Flask", padding=10)
    hp_frame.pack(fill=tk.X, padx=10, pady=5)
    
    hp_enabled = tk.BooleanVar(value=config.hp.enabled)
    ttk.Checkbutton(hp_frame, text="Enabled", variable=hp_enabled).pack(anchor=tk.W)
    
    hp_thresh = tk.IntVar(value=config.hp.threshold)
    ttk.Label(hp_frame, text="Threshold:").pack(anchor=tk.W)
    hp_scale = ttk.Scale(hp_frame, from_=0, to=100, variable=hp_thresh, orient=tk.HORIZONTAL)
    hp_scale.pack(fill=tk.X)
    hp_thresh_label = ttk.Label(hp_frame, text=f"{config.hp.threshold}%")
    hp_thresh_label.pack()
    
    def update_hp_thresh(val):
        hp_thresh_label.config(text=f"{int(float(val))}%")
    hp_scale.config(command=update_hp_thresh)
    
    hp_key = tk.StringVar(value=config.hp.key)
    ttk.Label(hp_frame, text="Key:").pack(anchor=tk.W)
    ttk.Entry(hp_frame, textvariable=hp_key, width=5).pack(anchor=tk.W)
    
    # MP settings
    mp_frame = ttk.LabelFrame(root, text="MP Flask", padding=10)
    mp_frame.pack(fill=tk.X, padx=10, pady=5)
    
    mp_enabled = tk.BooleanVar(value=config.mp.enabled)
    ttk.Checkbutton(mp_frame, text="Enabled", variable=mp_enabled).pack(anchor=tk.W)
    
    mp_thresh = tk.IntVar(value=config.mp.threshold)
    ttk.Label(mp_frame, text="Threshold:").pack(anchor=tk.W)
    mp_scale = ttk.Scale(mp_frame, from_=0, to=100, variable=mp_thresh, orient=tk.HORIZONTAL)
    mp_scale.pack(fill=tk.X)
    mp_thresh_label = ttk.Label(mp_frame, text=f"{config.mp.threshold}%")
    mp_thresh_label.pack()
    
    def update_mp_thresh(val):
        mp_thresh_label.config(text=f"{int(float(val))}%")
    mp_scale.config(command=update_mp_thresh)
    
    mp_key = tk.StringVar(value=config.mp.key)
    ttk.Label(mp_frame, text="Key:").pack(anchor=tk.W)
    ttk.Entry(mp_frame, textvariable=mp_key, width=5).pack(anchor=tk.W)
    
    # Buttons
    btn_frame = ttk.Frame(root)
    btn_frame.pack(fill=tk.X, padx=10, pady=5)
    
    def apply_settings():
        config.hp.enabled = hp_enabled.get()
        config.hp.threshold = hp_thresh.get()
        config.hp.key = hp_key.get()
        config.mp.enabled = mp_enabled.get()
        config.mp.threshold = mp_thresh.get()
        config.mp.key = mp_key.get()
    
    def start():
        apply_settings()
        engine.start()
        btn_start.config(state=tk.DISABLED)
        btn_stop.config(state=tk.NORMAL)
    
    def stop():
        engine.stop()
        btn_start.config(state=tk.NORMAL)
        btn_stop.config(state=tk.DISABLED)
    
    def toggle_killswitch():
        engine.toggle_killswitch()
        btn_kill.config(text="KILL: ON" if engine.manager.killswitch_active else "KILL: OFF")
    
    def save_config():
        apply_settings()
        config.save(config_path)
        messagebox.showinfo("autoFlask", "Config saved")
    
    btn_start = ttk.Button(btn_frame, text="START", command=start)
    btn_start.pack(side=tk.LEFT, padx=5)
    btn_stop = ttk.Button(btn_frame, text="STOP", command=stop, state=tk.DISABLED)
    btn_stop.pack(side=tk.LEFT, padx=5)
    btn_kill = ttk.Button(btn_frame, text="KILL: OFF", command=toggle_killswitch)
    btn_kill.pack(side=tk.LEFT, padx=5)
    ttk.Button(btn_frame, text="Save Config", command=save_config).pack(side=tk.LEFT, padx=5)
    
    # Killswitch hotkey (Windows only)
    if sys.platform == "win32":
        keyboard.add_hotkey(config.killswitch, toggle_killswitch)
    
    root.protocol("WM_DELETE_WINDOW", lambda: (engine.stop(), root.destroy()))
    root.mainloop()

# ==================== CLI ====================

def main():
    import argparse
    parser = argparse.ArgumentParser(description="autoFlask — авто-фляги PoE2")
    parser.add_argument("--config", default="config.json", help="путь к config.json")
    parser.add_argument("--init", action="store_true", help="создать config.json")
    args = parser.parse_args()
    
    config_path = Path(args.config)
    
    if args.init:
        config = FlaskConfig()
        config.save(str(config_path))
        print(f"Config created: {config_path}")
        return
    
    run_gui(str(config_path))

if __name__ == "__main__":
    main()