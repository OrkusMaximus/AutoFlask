#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
autoFlask — авто-зелья для Path of Exile 2 по HP/MP из памяти Life component.

Основной источник — poe2_memory (AOB -> GameState -> AreaInstance -> Life),
OCR двух малых ROI остаётся fallback. История версий: README.md.
Настройки: config.json рядом с exe.
"""
import sys
import os
import re
import time
import json
import queue
import threading
import traceback
import statistics
from pathlib import Path
from dataclasses import dataclass, field, asdict
from typing import Optional, Tuple, List, Dict
from collections import deque
from concurrent.futures import ThreadPoolExecutor

import cv2
import numpy as np
import mss
import tkinter as tk
from tkinter import ttk, messagebox, filedialog
from PIL import Image, ImageTk

try:
    import pytesseract
except ImportError:          # GUI покажет понятную диагностику, а не упадёт
    pytesseract = None

try:
    from poe2_memory import MemoryEngine
except ImportError:
    MemoryEngine = None       # без модуля работы через память — OCR fallback

if sys.platform == "win32":
    import keyboard

APP_VERSION = "3.3.0"

# Maelstrom palette
BG    = "#06030c"
PANEL = "#14142e"
RED   = "#ff1a1a"
RED2  = "#ff2a2a"
IND   = "#6a5aff"
IND2  = "#8888ff"
TXT   = "#e8e0e0"
DIM   = "#5a5470"
EDGE  = "#2a2440"
HOVER = "#241640"

# ---------------- OCR-настройки (крути, если что-то не так) ----------------
# Без tessedit_char_whitelist: на LSTM-движке он зануляет confidence слов,
# соседних с отфильтрованными (MP-строка «Mana 688/688» давала conf=0).
# Буквы и мусорные символы отсекает парсер (таблица двойников + regex).
OCR_CONFIG       = "--psm 7"
OCR_CONFIG_RETRY = "--psm 6"
OCR_TIMEOUT   = 3.0        # сек; зависший tesseract не вешает цикл
OCR_SOFT_CONF = 45.0       # минимальная уверенность для приёма чтения
TEXT_V_MIN    = 140        # минимальная яркость текста (если текст тусклый — снизь)
TEXT_SAT_KEEP = 0.70       # min-канал >= 0.70*max -> пиксель почти белый (текст)
TEXT_GROW_V   = 110        # дорастание антиалиасных краёв вокруг ядра глифа
TEXT_TARGET_H = 44         # целевая высота глифа для tesseract, px
MAX_OVERFLOW_RATIO = 2.0   # cur > mx*2 — мусор OCR (вставка цифры), не overflow
NONE_GAP_LIMIT = 4         # подряд пропавших чтений перед сбросом подтверждения
FAST_DROP_MARGIN = 25.0    # п.п. ниже порога: резкий обвал -> нажатие без confirm
HUD_TEXT_MIN   = 165       # min-канал яркости для "цифры видны"
HUD_BRIGHT_MIN = 15        # минимум ярких пикселей, чтобы считать HUD видимым
HUD_MISS_LIMIT = 3         # подряд пропавших тиков перед паузой

def _app_dir() -> Path:
    if getattr(sys, "frozen", False):
        return Path(sys.executable).parent
    return Path(__file__).parent

LOG_PATH = _app_dir() / "autoFlask.log"
CONFIG_PATH = _app_dir() / "config.json"

# Регионы цифр (доли экрана) — два малых прямоугольника, НЕ орбы.
HP_REGION = (0.004, 0.740, 0.115, 0.036)
MP_REGION = (0.890, 0.740, 0.106, 0.036)
HP_ORB = (0.090, 0.763)
MP_ORB = (0.952, 0.763)

_VALID_KEYS = (set("abcdefghijklmnopqrstuvwxyz0123456789")
               | {f"f{i}" for i in range(1, 13)} | {"space", "tab"})

def sanitize_key(k) -> str:
    """Пустая строка = невалидная клавиша (вызывающий оставит прежнюю)."""
    if not isinstance(k, str):
        return ""
    k = k.strip().lower()
    return k if k in _VALID_KEYS else ""

def _bar(pct: int, width: int = 12) -> str:
    filled = max(0, min(width, pct * width // 100))
    return "▓" * filled + "░" * (width - filled)

def _num(v, typ, default, lo, hi):
    try:
        x = typ(v)
    except (TypeError, ValueError):
        return default
    return max(lo, min(hi, x))

# ---------------- Конфигурация ----------------

@dataclass
class OrbConfig:
    enabled: bool = True
    threshold: int = 50
    key: str = "1"
    region_fx: float = 0.0
    region_fy: float = 0.0
    region_fw: float = 0.0
    region_fh: float = 0.0
    orb_fx: float = 0.0
    orb_fy: float = 0.0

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
    check_interval: float = 0.15
    confirm_reads: int = 2
    press_cooldown: float = 2.0
    killswitch: str = "f8"
    debug_view: bool = False

    def save(self, path: Path):
        """Атомарная запись: битый config.json больше не появится при крэше."""
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(asdict(self), indent=2, ensure_ascii=False),
                       encoding="utf-8")
        os.replace(tmp, path)

    @classmethod
    def load(cls, path: Path) -> "FlaskConfig":
        cfg = cls()
        if not path.exists():
            return cfg
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return cfg
        if not isinstance(data, dict):
            return cfg
        for name in ("hp", "mp"):
            o = data.get(name)
            if not isinstance(o, dict):
                continue
            orb = getattr(cfg, name)
            if isinstance(o.get("enabled"), bool):
                orb.enabled = o["enabled"]
            orb.threshold = int(_num(o.get("threshold", orb.threshold), int,
                                     orb.threshold, 0, 100))
            k = sanitize_key(o.get("key", orb.key))
            if k:
                orb.key = k
            for f in ("region_fx", "region_fy", "region_fw", "region_fh",
                      "orb_fx", "orb_fy"):
                setattr(orb, f, _num(o.get(f, getattr(orb, f)), float,
                                     getattr(orb, f), 0.0, 1.0))
            if orb.region_fw <= 0 or orb.region_fh <= 0:
                d = HP_REGION if name == "hp" else MP_REGION
                (orb.region_fx, orb.region_fy,
                 orb.region_fw, orb.region_fh) = d
        cfg.check_interval = _num(data.get("check_interval", cfg.check_interval),
                                  float, cfg.check_interval, 0.05, 3.0)
        cfg.confirm_reads = int(_num(data.get("confirm_reads", cfg.confirm_reads),
                                     int, cfg.confirm_reads, 1, 10))
        cfg.press_cooldown = _num(data.get("press_cooldown", cfg.press_cooldown),
                                  float, cfg.press_cooldown, 0.0, 10.0)
        ks = sanitize_key(data.get("killswitch", cfg.killswitch))
        if ks:
            cfg.killswitch = ks
        if isinstance(data.get("debug_view"), bool):
            cfg.debug_view = data["debug_view"]
        return cfg

# ---------------- Tesseract: самодиагностика ----------------

def setup_tesseract(diag: List[str]) -> bool:
    def d(msg: str):
        diag.append(msg)

    if pytesseract is None:
        d("ОШИБКА: модуль pytesseract не установлен (pip install pytesseract)")
        return False

    candidates = []
    if getattr(sys, "frozen", False):
        bundle = sys._MEIPASS
        d(f"frozen: bundle={bundle}")
        os.environ["PATH"] = bundle + os.pathsep + os.environ.get("PATH", "")
        candidates.append(os.path.join(bundle, "tesseract.exe"))
        root_eng = os.path.join(bundle, "eng.traineddata")
        sub_eng = os.path.join(bundle, "tessdata", "eng.traineddata")
        if os.path.exists(root_eng):
            os.environ["TESSDATA_PREFIX"] = bundle
            d(f"TESSDATA_PREFIX={bundle}")
        elif os.path.exists(sub_eng):
            os.environ["TESSDATA_PREFIX"] = os.path.join(bundle, "tessdata")
            d(f"TESSDATA_PREFIX={bundle}\\tessdata")
        else:
            d("ВНИМАНИЕ: eng.traineddata не найден в сборке")
    else:
        d("dev-режим (не frozen)")
    candidates.append(r"C:\Program Files\Tesseract-OCR\tesseract.exe")

    for c in candidates:
        exists = os.path.exists(c)
        d(f"кандидат: {c} exists={exists}")
        if exists:
            pytesseract.pytesseract.tesseract_cmd = c
            return True
    d("ОШИБКА: tesseract.exe не найден")
    return False

def tesseract_selftest(diag: List[str]) -> Optional[str]:
    """Один крошечный OCR-вызов доказывает, что стек жив. Возвращает текст или None."""
    if pytesseract is None:
        return None
    try:
        from PIL import ImageDraw, ImageFont
        im = Image.new("L", (80, 40), 255)
        dr = ImageDraw.Draw(im)
        try:
            font = ImageFont.truetype("arial.ttf", 28)
        except OSError:
            font = ImageFont.load_default()
        dr.text((20, 2), "7", fill=0, font=font)
        txt = pytesseract.image_to_string(
            im, config="--psm 10 -c tessedit_char_whitelist=0123456789",
            timeout=10)
        diag.append(f"selftest OCR: {txt.strip()!r}")
        return txt.strip()
    except Exception as e:
        diag.append(f"selftest ИСКЛЮЧЕНИЕ: {e}")
        return None

# ---------------- Захват экрана (потокобезопасный) ----------------

class ScreenCapture:
    """mss НЕ потокобезопасен: каждому потоку — свой экземпляр (thread-local)."""

    def __init__(self):
        self._local = threading.local()

    def _sct(self):
        s = getattr(self._local, "sct", None)
        if s is None:
            s = mss.mss()
            self._local.sct = s
        return s

    def monitor(self) -> dict:
        try:
            mons = self._sct().monitors
            # mss: monitors[0] — все экраны вместе; monitors[N>0] — физический N
            return mons[1] if len(mons) > 1 else mons[0]
        except Exception:
            return {"left": 0, "top": 0, "width": 2560, "height": 1440}

    def grab_region(self, x: int, y: int, w: int, h: int) -> Optional[np.ndarray]:
        if w <= 0 or h <= 0:
            return None
        try:
            img = self._sct().grab({"left": x, "top": y, "width": w, "height": h})
            return np.asarray(img)
        except Exception:
            return None

    def grab_full(self) -> Optional[np.ndarray]:
        try:
            img = self._sct().grab(self.monitor())
            return cv2.cvtColor(np.asarray(img), cv2.COLOR_BGRA2BGR)
        except Exception:
            return None

def region_px(orb: OrbConfig, mon: dict) -> Tuple[int, int, int, int]:
    x = mon["left"] + int(mon["width"] * orb.region_fx)
    y = mon["top"] + int(mon["height"] * orb.region_fy)
    w = max(1, int(mon["width"] * orb.region_fw))
    h = max(1, int(mon["height"] * orb.region_fh))
    return x, y, w, h

def hud_digits_visible(roi: Optional[np.ndarray]) -> bool:
    """min-канал: белый текст ярок во ВСЕХ каналах, цветной орб/фон — нет.
    (alpha=255 у mss на min не влияет, конвертация не нужна)"""
    if roi is None or roi.size == 0:
        return False
    minc = roi.min(axis=2) if roi.ndim == 3 else roi
    return int((minc > HUD_TEXT_MIN).sum()) > HUD_BRIGHT_MIN

# ---------------- Парсер и OCR ----------------

# Whitelist не используется (зануляет confidence на LSTM) — буквы приходят в
# текст; нормализуем похожие символы. Вертикальная палка между цифрами —
# почти всегда misread '/'.
_OCR_FIX = str.maketrans({
    "O": "0", "o": "0", "Q": "0", "D": "0",
    "I": "1", "l": "1", "i": "1",
    "Z": "2", "z": "2", "S": "5", "s": "5", "B": "8",
    "G": "6", "b": "6", "g": "9", "q": "9",
    "|": "/", "!": "/", "\\": "/",
    ",": "", ".": "", "'": "", "`": "",
})

class Parsed(tuple):
    """(cur, mx) + признак формата чтения: был ли слэш в исходном тексте.
    Сравнение и распаковка как у обычного tuple — совместимо со всем кодом."""
    slash: bool  # объявление для типчекера; рантайм даёт __dict__ (у tuple его нет в __slots__)

    def __new__(cls, cur: int, mx: int, slash: bool):
        self = super().__new__(cls, (cur, mx))
        self.slash = slash
        return self


def parse_fraction(text: str) -> Optional[Tuple[int, int]]:
    """'520/980' -> (520, 980). Игра печатает тысячи через пробел
    («1 059/1 059»), поэтому числа собираются из групп цифр: группа справа
    всегда ровно 3 цифры, крайняя левая — 1-3. Слева может стоять щит/ward —
    берём самое ПРАВОЕ число в своей половине до слэша. Если при склейке
    получилось cur > mx*2 (в ward-случае ward склеился с cur) — следующий
    вариант правее. Если слэш потерян и групп ровно две — считаем их cur/max."""
    t = (text or "").translate(_OCR_FIX)
    t = t.replace("\u00a0", " ").replace("\u202f", " ")
    parts = t.split("/")

    def candidates(seg: str) -> List[int]:
        """Число из цифры справа: варианты склейки групп от самой широкой.
        Одиночная группа (OCR уже склеил тысячи) — как есть."""
        groups = re.findall(r"\d+", seg)
        if not groups:
            return []
        if len(groups) == 1:
            return [int(groups[0])]
        out = []
        for k in range(len(groups), 1, -1):
            chunk = groups[-k:]
            if all(len(g) == 3 for g in chunk[1:]) and 1 <= len(chunk[0]) <= 3:
                out.append(int("".join(chunk)))
        out.append(int(groups[-1]))
        return out

    if len(parts) >= 2:
        mxs = candidates(parts[-1])
        if not mxs:
            return None
        mx = mxs[0]
        if mx <= 0:                                     # «0/0» — мусор, не ресурс
            return None
        for cur in candidates(parts[-2]):
            if 0 <= cur <= mx * MAX_OVERFLOW_RATIO:
                return Parsed(cur, mx, True)
        return None

    groups = re.findall(r"\d{1,7}", t)
    if len(groups) != 2:
        return None
    # Слитые группы без слэша: считаем cur/max. Разовый шум («9 980»,
    # «1 059» без второй половины) отсекает серия подтверждений в FlaskLogic.
    cur, mx = int(groups[0]), int(groups[1])
    if mx <= 0 or cur > mx * MAX_OVERFLOW_RATIO:
        return None
    return Parsed(cur, mx, False)

class OcrEngine:
    """Два малых ROI с цифрами -> маска 'яркий И ахроматичный' -> чистка
    компонент -> чёрное на белом -> OCR с confidence. Если маска пуста —
    классический Otsu-fallback (инвертированный)."""

    def __init__(self):
        self.last_raw: Dict[str, str] = {"hp": "", "mp": ""}
        self.last_thresh: Dict[str, Optional[np.ndarray]] = {"hp": None, "mp": None}
        self.last_region: Dict[str, Optional[tuple]] = {"hp": None, "mp": None}
        self.last_roi: Dict[str, Optional[np.ndarray]] = {"hp": None, "mp": None}

    @staticmethod
    def _text_mask(bgr: np.ndarray):
        """Возвращает (маска глифов 0/1, медианная высота глифа) или (None, 0)."""
        maxc = cv2.medianBlur(bgr.max(axis=2), 3)
        minc = cv2.medianBlur(bgr.min(axis=2), 3)
        core = ((maxc >= TEXT_V_MIN) &
                (minc >= TEXT_SAT_KEEP * maxc)).astype(np.uint8)
        # гистерезис: возвращаем антиалиасные края глифов (смешаны с фоном)
        grow = cv2.dilate(core, np.ones((3, 3), np.uint8))
        mask = grow & (maxc >= TEXT_GROW_V).astype(np.uint8)
        mask = cv2.morphologyEx(mask, cv2.MORPH_CLOSE,
                                cv2.getStructuringElement(cv2.MORPH_CROSS, (3, 3)))
        n, lab, stats, _ = cv2.connectedComponentsWithStats(mask, connectivity=8)
        H, W = mask.shape

        def collect(strict: bool):
            comps = []
            for i in range(1, n):
                x, y, w, h, area = stats[i]
                # блики/фон лезут с краёв ROI; цифры обычно стоят внутри с зазором
                if strict and (x <= 1 or y <= 1 or x + w >= W - 1 or y + h >= H - 1):
                    continue
                h_lo = 0.15 * H if strict else 0.12 * H
                h_hi = 0.98 * H if strict else H
                w_hi = 0.65 * W if strict else 0.85 * W
                a_lo = 8 if strict else 6
                if h_lo <= h <= h_hi and w <= w_hi and area >= a_lo:
                    comps.append((i, y + h, h))        # (id, низ, высота)
            return comps

        # строгий проход; если ROI узкий и цифры касаются краёв — смягчённый
        comps = collect(strict=True) or collect(strict=False)
        if not comps:
            return None, 0
        max_h = max(c[2] for c in comps)
        tall = [c for c in comps if c[2] >= 0.6 * max_h]   # относительно, не от H
        baseline = statistics.median(c[1] for c in tall)
        keep = [c[0] for c in comps if abs(c[1] - baseline) <= max(3, 0.18 * H)]
        if not keep:
            return None, 0
        out = np.isin(lab, keep).astype(np.uint8)
        return out, statistics.median(c[2] for c in tall)

    @staticmethod
    def _fallback_preprocess(roi: np.ndarray) -> np.ndarray:
        gray = roi if roi.ndim == 2 else cv2.cvtColor(roi, cv2.COLOR_BGR2GRAY)
        gray = cv2.medianBlur(gray, 3)
        _, th = cv2.threshold(gray, 0, 255, cv2.THRESH_BINARY_INV + cv2.THRESH_OTSU)
        big = cv2.resize(th, None, fx=3, fy=3, interpolation=cv2.INTER_CUBIC)
        return cv2.copyMakeBorder(big, 12, 12, 12, 12, cv2.BORDER_CONSTANT, value=255)

    @staticmethod
    def preprocess(roi: np.ndarray) -> np.ndarray:
        if roi.ndim == 3 and roi.shape[2] == 4:
            roi = cv2.cvtColor(roi, cv2.COLOR_BGRA2BGR)
        if roi.ndim == 2:
            return OcrEngine._fallback_preprocess(roi)
        mask, glyph_h = OcrEngine._text_mask(roi)
        if mask is None:
            return OcrEngine._fallback_preprocess(roi)
        ys, xs = np.where(mask)
        crop = mask[ys.min():ys.max() + 1, xs.min():xs.max() + 1]
        scale = float(np.clip(TEXT_TARGET_H / max(glyph_h, 1), 0.75, 6.0))
        img = 255 - crop * 255                     # чёрные цифры на белом
        interp = cv2.INTER_CUBIC if scale > 1 else cv2.INTER_AREA
        big = cv2.resize(img, None, fx=scale, fy=scale, interpolation=interp)
        _, big = cv2.threshold(big, 127, 255, cv2.THRESH_BINARY)
        return cv2.copyMakeBorder(big, 12, 12, 12, 12, cv2.BORDER_CONSTANT, value=255)

    @staticmethod
    def _ocr(img: np.ndarray, config: str) -> Tuple[str, float]:
        """OCR + уверенность. Возвращает (текст, conf). conf считается только по
        словам с цифрами: слова 'Mana'/'Health' рядом с числами тянут общее
        среднее вниз (реальный кейс: 'Mane 855/855' давал 49% и лишнюю попытку
        psm 6). Если цифр в строке нет — используется общая уверенность."""
        try:
            d = pytesseract.image_to_data(img, config=config, timeout=OCR_TIMEOUT,
                                          output_type=pytesseract.Output.DICT)
        except Exception:
            return "", 0.0
        words = [(t, float(c)) for t, c in zip(d["text"], d["conf"])
                 if t.strip() and float(c) >= 0]
        if not words:
            return "", 0.0
        text = " ".join(t for t, _ in words)
        dig = [(t, c) for t, c in words if re.search(r"\d", t)] or words
        tot = sum(len(t) for t, _ in dig)
        return text, sum(c * len(t) for t, c in dig) / tot

    def read_roi(self, roi: np.ndarray, name: str) -> Optional[Tuple[int, int]]:
        """OCR по УЖЕ захваченному ROI (один захват на тик)."""
        if pytesseract is None or roi is None or roi.size == 0:
            return None
        self.last_roi[name] = roi
        thresh = self.preprocess(roi)
        self.last_thresh[name] = thresh
        text, conf = self._ocr(thresh, OCR_CONFIG)
        parsed = parse_fraction(text)
        if parsed is None:                               # второй шанс только при провале: psm 6
            text2, conf2 = self._ocr(thresh, OCR_CONFIG_RETRY)
            p2 = parse_fraction(text2)
            if p2 is not None:
                text, conf, parsed = text2, conf2, p2
        self.last_raw[name] = f"{text} [{conf:.0f}%]"   # confidence виден в Debug
        if parsed is not None and conf >= OCR_SOFT_CONF:
            return parsed
        return None

class ReadingFilter:
    """Отсев мусора OCR по стабильности знаменателя.
    max HP/MP меняется редко -> резкий скачок знаменателя подозрителен и
    принимается только после adapt_after одинаковых подряд чтений (смена шмота,
    уровень). Переполнение (cur > mx) мусор НЕ напоминает и проходит свободно.

    Числитель (cur) НЕ фильтруем: HP падает рывками, и обвал ниже порога —
    событие, на которое бот обязан реагировать сразу; фильтр «стабильности
    cur» (v3.2.2) при шуме OCR (300<->30) блокировал реальный урон намертво.
    Одиночные выбросы cur (980->9->980) гасятся confirm_reads: следующее
    чтение выше порога сбрасывает серию. Повторные выбросы ограничены
    кулдауном нажатия; при ложных нажатиях поднимай confirm_reads, а не
    возвращай cur-фильтр."""

    def __init__(self, window: int = 6, tol: float = 0.25, adapt_after: int = 3):
        self.maxes: deque = deque(maxlen=window)
        self.tol = tol
        self.adapt_after = adapt_after
        self._pending: Optional[int] = None
        self._pending_n = 0

    def accept(self, reading: Optional[Tuple[int, int]]) -> Optional[Tuple[int, int]]:
        if reading is None:
            self._pending, self._pending_n = None, 0
            return None
        _, mx = reading
        if not self.maxes:
            self.maxes.append(mx)
            return reading
        ref = statistics.median(self.maxes)
        if abs(mx - ref) <= self.tol * ref:
            self.maxes.append(mx)
            self._pending, self._pending_n = None, 0
            return reading
        if self._pending is not None and abs(mx - self._pending) <= self.tol * self._pending:
            self._pending_n += 1
        else:
            self._pending, self._pending_n = mx, 1
        if self._pending_n >= self.adapt_after:
            self.maxes.clear()
            self.maxes.append(mx)
            self._pending, self._pending_n = None, 0
            return reading
        return None

# ---------------- Логика фласок ----------------

class FlaskLogic:
    """N подтверждённых чтений ниже порога -> нажатие.
    Переполнение (>=100%), смерть (cur=0), кулдаун — безопасны и не спамят."""

    def __init__(self, config: FlaskConfig):
        self.config = config
        self.filters = {"hp": ReadingFilter(), "mp": ReadingFilter()}
        self.streak = {"hp": 0, "mp": 0}
        self.last_action = {"hp": 0.0, "mp": 0.0}
        self.last_pct: Dict[str, Optional[float]] = {"hp": None, "mp": None}
        self._none_run = {"hp": 0, "mp": 0}
        self.killswitch = False

    def process(self, name: str, raw: Optional[Tuple[int, int]]) -> Optional[str]:
        orb = getattr(self.config, name)
        if self.killswitch or not orb.enabled:
            self.streak[name] = 0
            self._none_run[name] = 0
            return None
        if raw is None:
            # Одиночный пропуск OCR не обнуляет серию подтверждений (иначе
            # при чередующихся промахах низкое HP никогда не подтвердится);
            # сброс — только после серии пропусков (загрузка/переход).
            self._none_run[name] += 1
            if self._none_run[name] >= NONE_GAP_LIMIT:
                self.streak[name] = 0
            return None
        self._none_run[name] = 0
        if getattr(raw, "memory", False):
            reading = raw
        else:
            reading = self.filters[name].accept(raw)
            if reading is None:
                self.streak[name] = 0
                return None
        cur, mx = reading
        pct = cur / mx * 100.0
        self.last_pct[name] = pct
        if cur <= 0:                     # персонаж мёртв — фласки бесполезны
            self.streak[name] = 0
            return None
        if pct >= 100.0:                 # ПОЛНЫЕ баки, включая переполнение
            self.streak[name] = 0
            return None
        if pct < orb.threshold:
            self.streak[name] += 1
            # Резкий обвал (чтение со слэшем глубоко ниже порога) — нажатие сразу:
            # ожидание confirm_reads стоит целый тик, в бою это может стоить жизни.
            # Шум потери цифр приходит в основном без слэша — он идёт обычным путём.
            deep = (getattr(reading, "slash", True)
                    and pct <= orb.threshold - FAST_DROP_MARGIN)
            if self.streak[name] >= self.config.confirm_reads or deep:
                now = time.time()
                if now - self.last_action[name] >= self.config.press_cooldown:
                    self.last_action[name] = now
                    self.streak[name] = 0
                    return (f"{name.upper()} {cur}/{mx} = {pct:.0f}% "
                            f"< {orb.threshold}% -> клавиша '{orb.key}'")
        else:
            self.streak[name] = 0
        return None

    def press(self, key: str) -> Optional[str]:
        """Возвращает текст ошибки или None. Вызывается из рабочего потока."""
        try:
            if sys.platform == "win32":
                keyboard.press_and_release(key)
            else:
                import pyautogui
                pyautogui.press(key)
            return None
        except Exception as e:
            return f"не удалось нажать '{key}': {e}"

# ---------------- Debug-окно ----------------

class DebugView:
    def __init__(self, root):
        self.win = tk.Toplevel(root)
        self.win.title(f"▓▒░ autoFlask DEBUG v{APP_VERSION} ░▒▓")
        self.win.geometry("1000x700")
        self.win.configure(bg=BG)
        self.canvas = tk.Label(self.win, bg=BG)
        self.canvas.pack(fill=tk.BOTH, expand=True)
        self.info = tk.Text(self.win, height=8, bg=BG, fg=IND2,
                            font=("Consolas", 9), relief=tk.FLAT)
        self.info.pack(fill=tk.X)
        self._photo = None

    def show(self, frame, engine: OcrEngine, screen, config: FlaskConfig,
             readings: dict, pcts: dict):
        if frame is not None:
            h, w = frame.shape[:2]
            disp = frame.copy()
            for name, orb in (("hp", config.hp), ("mp", config.mp)):
                ox, oy = int(w * orb.region_fx), int(h * orb.region_fy)
                ow, oh = int(w * orb.region_fw), int(h * orb.region_fh)
                color = (26, 26, 255) if name == "hp" else (255, 90, 106)
                cv2.rectangle(disp, (ox, oy), (ox + ow, oy + oh), color, 2)
            scale = min(990 / w, 620 / h)
            if scale < 1:
                disp = cv2.resize(disp, None, fx=scale, fy=scale)
            rgb = cv2.cvtColor(disp, cv2.COLOR_BGR2RGB)
            self._photo = ImageTk.PhotoImage(Image.fromarray(rgb))
            self.canvas.config(image=self._photo)
        lines = [f"screen: {screen[0]}x{screen[1]}"]
        for name in ("hp", "mp"):
            r = readings.get(name)
            raw = engine.last_raw.get(name, "")
            reg = engine.last_region.get(name)
            p = pcts.get(name)
            ps = f"{p:.0f}%" if p is not None else "--"
            lines.append(f"{name.upper()}: region={reg} raw={raw!r} parsed={r} pct={ps}")
        self.info.delete("1.0", tk.END)
        self.info.insert(tk.END, "\n".join(lines))

# ---------------- GUI ----------------

class GuiApp:
    def __init__(self, config: FlaskConfig):
        self.config = config
        self.diag: List[str] = []
        self.stop_event = threading.Event()
        self.stop_event.set()
        self.thread: Optional[threading.Thread] = None
        self.events: queue.Queue = queue.Queue()
        self._hud_ok: Dict[str, Optional[bool]] = {"hp": None, "mp": None}
        self._hud_miss: Dict[str, int] = {"hp": 0, "mp": 0}

        self.root = tk.Tk()
        self.root.title(f"▓▒░ autoFlask v{APP_VERSION} ░▒▓")
        self.root.geometry("660x840")
        self.root.configure(bg=BG)
        self.root.resizable(False, False)

        style = ttk.Style()
        style.theme_use("clam")
        style.configure("TLabel", background=BG, foreground=TXT,
                        font=("Segoe UI", 10))
        style.configure("TCheckbutton", background=BG, foreground=TXT)
        style.map("TCheckbutton", background=[("active", BG)])
        style.configure("TSpinbox", fieldbackground=PANEL, background=PANEL,
                        foreground=TXT, arrowcolor=IND2, bordercolor=EDGE,
                        lightcolor=PANEL, darkcolor=PANEL)

        self.capture = ScreenCapture()
        self.engine = OcrEngine()
        self.memory = MemoryEngine() if MemoryEngine is not None else None
        self._memory_error_logged = False
        self.logic = FlaskLogic(config)
        self.debug_view: Optional[DebugView] = None

        self._build_menu()
        self._build_ui()
        self._diagnose()
        self.root.protocol("WM_DELETE_WINDOW", self._on_close)
        self._pump()

    # ---- меню ----

    def _build_menu(self):
        def menu(parent, **kw):
            return tk.Menu(parent, tearoff=0, bg=PANEL, fg=TXT,
                           activebackground=IND, activeforeground=RED, **kw)

        mb = menu(self.root, borderwidth=0)
        self.root.config(menu=mb)
        m_file = menu(mb)
        m_file.add_command(label="Сохранить конфиг", command=self._save_config,
                           accelerator="Ctrl+S")
        m_file.add_command(label="Загрузить конфиг...", command=self._load_config,
                           accelerator="Ctrl+O")
        m_file.add_separator()
        m_file.add_command(label="Выход", command=self._on_close)
        mb.add_cascade(label="Файл", menu=m_file)
        m_view = menu(mb)
        m_view.add_command(label="Debug-окно", command=self._toggle_debug,
                           accelerator="Ctrl+D")
        m_view.add_command(label="Сохранить ROI-снимок", command=self._save_rois)
        m_view.add_command(label="Очистить лог",
                           command=lambda: self.log_text.delete("1.0", tk.END))
        mb.add_cascade(label="Вид", menu=m_view)
        m_help = menu(mb)
        m_help.add_command(label="О программе", command=self._show_about)
        mb.add_cascade(label="Справка", menu=m_help)
        self.root.bind("<Control-s>", lambda e: self._save_config())
        self.root.bind("<Control-o>", lambda e: self._load_config())
        self.root.bind("<Control-d>", lambda e: self._toggle_debug())

    def _save_config(self):
        self._apply_panel_values()
        try:
            self.config.save(CONFIG_PATH)
            self.log(f"Конфиг сохранён: {CONFIG_PATH}")
        except OSError as e:
            self.log(f"ОШИБКА сохранения конфига: {e}")

    def _load_config(self):
        path = filedialog.askopenfilename(initialdir=str(_app_dir()),
                                          filetypes=[("JSON", "*.json"), ("All", "*.*")])
        if not path:
            return
        try:
            self.config = FlaskConfig.load(Path(path))
            self.logic = FlaskLogic(self.config)
            self._sync_ui_from_config()
            self._sync_kill_button()   # новый logic => killswitch выключен
            self.log(f"Конфиг загружен: {path}")
        except Exception as e:
            messagebox.showerror("Загрузка конфига", str(e))

    def _toggle_debug(self):
        self.debug_var.set(not self.debug_var.get())

    def _save_rois(self):
        """Сохраняет сырой ROI и то, что видит OCR — для калибровки регионов."""
        saved = []
        for name in ("hp", "mp"):
            roi = self.engine.last_roi.get(name)
            th = self.engine.last_thresh.get(name)
            try:
                if roi is not None:
                    p = _app_dir() / f"{name}_roi.png"
                    cv2.imwrite(str(p), roi)
                    saved.append(p.name)
                if th is not None:
                    p = _app_dir() / f"{name}_thresh.png"
                    cv2.imwrite(str(p), th)
                    saved.append(p.name)
            except Exception as e:
                self.log(f"ROI-снимок {name}: ошибка {e}")
        if saved:
            self.log("ROI-снимок сохранён: " + ", ".join(saved))
        else:
            self.log("ROI-снимок: нет кадров — нажми START и подожди пару тиков")

    def _show_about(self):
        messagebox.showinfo("autoFlask",
                            f"▓▒░  AUTOFLASK v{APP_VERSION}  ░▒▓\n\n"
                            "Авто-фласки PoE2 через OCR цифр HP/MP.\n"
                            "Переполнение (cur > max) = полный ресурс, без нажатий.\n"
                            "Анти-спам: HUD-проверка + confirm reads + кулдаун.")

    def _sync_ui_from_config(self):
        for name, v in self.orb_vars.items():
            orb = getattr(self.config, name)
            v["enabled"].set(orb.enabled)
            v["threshold"].set(orb.threshold)   # Scale привязан к этому же IntVar
            v["key"].set(orb.key)
        self.confirm_var.set(self.config.confirm_reads)
        self.interval_var.set(self.config.check_interval)
        self.cooldown_var.set(self.config.press_cooldown)
        self.debug_var.set(self.config.debug_view)

    # ---- UI ----

    def _flat_button(self, parent, text, fg, command,
                     font=("Segoe UI", 12, "bold"), padx=20, state=tk.NORMAL):
        b = tk.Button(parent, text=text, command=command, bg=PANEL, fg=fg,
                      font=font, relief=tk.FLAT, bd=0, padx=padx, pady=6,
                      activebackground=IND, activeforeground=TXT,
                      disabledforeground=DIM, state=state,
                      highlightthickness=1, highlightbackground=EDGE,
                      highlightcolor=EDGE)

        def _enter(e, bb=b):
            if str(bb["state"]) == "normal":
                bb.config(bg=HOVER)

        def _leave(e, bb=b):
            if str(bb["state"]) == "normal":
                bb.config(bg=PANEL)

        b.bind("<Enter>", _enter)
        b.bind("<Leave>", _leave)
        return b

    def _set_status(self, text: str, fg: str):
        self.status.config(text=text, fg=fg)

    def _build_ui(self):
        banner = tk.Label(self.root, text="▓▒░  AUTOFLASK  ░▒▓",
                          font=("Consolas", 16, "bold"), bg=BG, fg=RED)
        banner.pack(pady=(12, 0))
        sub = tk.Label(self.root, text="PoE2 · авто-зелья по OCR · HP/MP",
                       font=("Segoe UI", 9), bg=BG, fg=IND2)
        sub.pack()

        strip = tk.Frame(self.root, bg=PANEL)
        strip.pack(fill=tk.X, pady=(8, 4))
        self.status = tk.Label(strip, text="○ ОСТАНОВЛЕНО", anchor=tk.W,
                               font=("Consolas", 11, "bold"), bg=PANEL, fg=RED,
                               padx=12, pady=5)
        self.status.pack(fill=tk.X)

        self.orb_vars = {}
        self.live_labels = {}
        for name, title, accent in (("hp", "HP", RED), ("mp", "MP", IND)):
            orb = getattr(self.config, name)
            fr = tk.LabelFrame(self.root, bg=BG, highlightbackground=accent,
                               highlightcolor=accent, highlightthickness=1, bd=0)
            fr.pack(fill=tk.X, padx=12, pady=6)
            tk.Label(fr, text=title, font=("Consolas", 22, "bold"),
                     bg=BG, fg=accent).pack(anchor=tk.W, padx=10, pady=(6, 0))
            live = tk.Label(fr, text="--", font=("Consolas", 30, "bold"),
                            bg=BG, fg=TXT)
            live.pack(anchor=tk.W, padx=10, pady=(0, 2))
            self.live_labels[name] = live
            row = tk.Frame(fr, bg=BG)
            row.pack(fill=tk.X, padx=10, pady=(4, 8))
            en = tk.BooleanVar(value=orb.enabled)
            ttk.Checkbutton(row, text="Вкл", variable=en).pack(side=tk.LEFT)
            th = tk.IntVar(value=orb.threshold)
            ttk.Label(row, text="Порог:").pack(side=tk.LEFT, padx=(15, 4))
            sc = tk.Scale(row, from_=0, to=100, variable=th,
                          orient=tk.HORIZONTAL, showvalue=False,
                          bg=PANEL, fg=TXT, troughcolor=BG, bd=2,
                          sliderrelief=tk.RAISED, activebackground=IND,
                          highlightthickness=0)
            sc.pack(side=tk.LEFT, fill=tk.X, expand=True)
            tl = tk.Label(row, text=f"{_bar(orb.threshold)} {orb.threshold}%",
                          font=("Consolas", 10, "bold"), bg=BG, fg=accent)
            tl.pack(side=tk.LEFT, padx=6)
            th.trace_add("write",
                         lambda *a, t=tl, v=th: t.config(text=f"{_bar(v.get())} {v.get()}%"))
            kv = tk.StringVar(value=orb.key)
            ttk.Label(row, text="Клавиша:").pack(side=tk.LEFT, padx=(15, 4))
            tk.Entry(row, textvariable=kv, width=4, font=("Consolas", 12, "bold"),
                     justify=tk.CENTER, bg=PANEL, fg=TXT, insertbackground=RED,
                     relief=tk.FLAT, highlightthickness=1,
                     highlightbackground=EDGE, highlightcolor=accent
                     ).pack(side=tk.LEFT, ipady=2)
            self.orb_vars[name] = {"enabled": en, "threshold": th, "key": kv}

        opt = tk.LabelFrame(self.root, text="ПАРАМЕТРЫ", bg=BG, fg=IND2,
                            highlightbackground=EDGE, highlightcolor=EDGE,
                            highlightthickness=1, bd=0,
                            font=("Segoe UI", 9, "bold"))
        opt.pack(fill=tk.X, padx=12, pady=6)
        inner = tk.Frame(opt, bg=BG)
        inner.pack(fill=tk.X, padx=8, pady=6)
        ttk.Label(inner, text="Интервал (с):").pack(side=tk.LEFT)
        self.interval_var = tk.DoubleVar(value=self.config.check_interval)
        ttk.Spinbox(inner, from_=0.05, to=3.0, increment=0.05,
                    textvariable=self.interval_var, width=5).pack(side=tk.LEFT, padx=(4, 12))
        ttk.Label(inner, text="Подтв. чтений:").pack(side=tk.LEFT)
        self.confirm_var = tk.IntVar(value=self.config.confirm_reads)
        ttk.Spinbox(inner, from_=1, to=10, textvariable=self.confirm_var,
                    width=4).pack(side=tk.LEFT, padx=6)
        ttk.Label(inner, text="Кулдаун (с):").pack(side=tk.LEFT, padx=(10, 0))
        self.cooldown_var = tk.DoubleVar(value=self.config.press_cooldown)
        ttk.Spinbox(inner, from_=0.0, to=10.0, increment=0.5,
                    textvariable=self.cooldown_var, width=5).pack(side=tk.LEFT, padx=(4, 12))
        self.debug_var = tk.BooleanVar(value=self.config.debug_view)
        ttk.Checkbutton(inner, text="Debug", variable=self.debug_var).pack(side=tk.LEFT)
        self.debug_var.trace_add(
            "write", lambda *a: setattr(self.config, "debug_view", self.debug_var.get()))

        bf = tk.Frame(self.root, bg=BG)
        bf.pack(fill=tk.X, padx=12, pady=8)
        self.btn_start = self._flat_button(bf, "▶ СТАРТ", RED, self.start)
        self.btn_start.pack(side=tk.LEFT, padx=4)
        self.btn_stop = self._flat_button(bf, "■ СТОП", IND2, self.stop,
                                          state=tk.DISABLED)
        self.btn_stop.pack(side=tk.LEFT, padx=4)
        self.btn_kill = self._flat_button(bf, "✕ KILL: OFF", TXT, self.toggle_kill,
                                          font=("Segoe UI", 10), padx=12)
        self.btn_kill.pack(side=tk.LEFT, padx=4)
        tk.Label(bf, text=f"{self.config.killswitch.upper()} — авари-стоп",
                 font=("Segoe UI", 9), bg=BG, fg=DIM).pack(side=tk.LEFT, padx=(10, 4))

        lf = tk.LabelFrame(self.root, text="ЖУРНАЛ", bg=BG, fg=IND2,
                           highlightbackground=EDGE, highlightcolor=EDGE,
                           highlightthickness=1, bd=0,
                           font=("Segoe UI", 9, "bold"))
        lf.pack(fill=tk.BOTH, expand=True, padx=12, pady=(6, 12))
        self.log_text = tk.Text(lf, height=14, bg=BG, fg=IND2, wrap=tk.WORD,
                                font=("Consolas", 9), relief=tk.FLAT,
                                insertbackground=IND2, padx=6, pady=4)
        self.log_text.pack(fill=tk.BOTH, expand=True)

        if sys.platform == "win32":
            try:
                keyboard.add_hotkey(self.config.killswitch,
                                    lambda: self.events.put(("kill",)))
            except Exception as e:
                self.log(f"Хоткей '{self.config.killswitch}' не зарегистрирован: {e}")

    # ---- диагностика ----

    def _diagnose(self):
        self._rotate_log()
        self.log(f"autoFlask v{APP_VERSION} запуск...")
        self.log("HP/MP: память Life component + OCR fallback")
        ok = setup_tesseract(self.diag)
        for line in self.diag:
            self.log(line)
        if ok:
            n0 = len(self.diag)
            res = tesseract_selftest(self.diag)
            for line in self.diag[n0:]:
                self.log(line)
            if res is not None:
                self._set_status("◇ ГОТОВ · OCR ОТВЕЧАЕТ", IND)
                if res != "7":
                    self.log(f"selftest прочитал {res!r} вместо '7' — шрифт мелкий, "
                             "но tesseract отвечает (не критично)")
            else:
                self._set_status("▲ TESSERACT НЕ РАБОТАЕТ — СМОТРИ ЛОГ", RED2)
        else:
            self._set_status("▲ TESSERACT НЕ НАЙДЕН — СМОТРИ ЛОГ", RED2)
        m = self.capture.monitor()
        self.log(f"экран: {m['width']}x{m['height']}")

    @staticmethod
    def _rotate_log():
        try:
            if LOG_PATH.exists() and LOG_PATH.stat().st_size > 1_000_000:
                LOG_PATH.replace(LOG_PATH.with_name("autoFlask.log.old"))
        except OSError:
            pass

    def log(self, msg: str):
        line = f"[{time.strftime('%H:%M:%S')}] {msg}"
        self.log_text.insert(tk.END, line + "\n")
        self.log_text.see(tk.END)
        try:
            with open(LOG_PATH, "a", encoding="utf-8") as f:
                f.write(line + "\n")
        except OSError:
            pass

    # ---- управление ----

    @staticmethod
    def _safe_get(var, default):
        try:
            return var.get()
        except Exception:
            return default

    def _apply_panel_values(self):
        self.config.check_interval = _num(
            self._safe_get(self.interval_var, self.config.check_interval),
            float, self.config.check_interval, 0.05, 3.0)
        self.config.confirm_reads = int(_num(
            self._safe_get(self.confirm_var, self.config.confirm_reads),
            int, self.config.confirm_reads, 1, 10))
        self.config.press_cooldown = _num(
            self._safe_get(self.cooldown_var, self.config.press_cooldown),
            float, self.config.press_cooldown, 0.0, 10.0)
        self.config.debug_view = bool(self._safe_get(self.debug_var, False))
        for name, v in self.orb_vars.items():
            orb = getattr(self.config, name)
            orb.enabled = bool(self._safe_get(v["enabled"], orb.enabled))
            orb.threshold = int(_num(self._safe_get(v["threshold"], orb.threshold),
                                     int, orb.threshold, 0, 100))
            k = sanitize_key(self._safe_get(v["key"], orb.key))
            if k:
                orb.key = k
            else:
                v["key"].set(orb.key)

    def start(self):
        if self.thread is not None and self.thread.is_alive():
            return
        self._apply_panel_values()
        try:
            self.config.save(CONFIG_PATH)
        except OSError as e:
            self.log(f"ОШИБКА сохранения конфига: {e}")
        self.stop_event.clear()
        self.thread = threading.Thread(target=self._loop, daemon=True)
        self.thread.start()
        self.btn_start.config(state="disabled")
        self.btn_stop.config(state="normal")
        self._set_status("● РАБОТА · ЖДЁМ ЧТЕНИЙ", IND)
        self.log(f"СТАРТ (интервал={self.config.check_interval}s, "
                 f"подтв.={self.config.confirm_reads}, кулдаун={self.config.press_cooldown}s)")

    def stop(self):
        self.stop_event.set()
        if self.thread is not None:
            self.thread.join(timeout=4.0)
        self.btn_start.config(state="normal")
        self.btn_stop.config(state="disabled")
        self._set_status("○ ОСТАНОВЛЕНО", RED)
        self.log("СТОП")

    def toggle_kill(self):
        """Вызывается ТОЛЬКО из главного потока (через очередь событий)."""
        self.logic.killswitch = not self.logic.killswitch
        self._sync_kill_button()
        self.log(f"KILL {'ON' if self.logic.killswitch else 'OFF'}")

    def _sync_kill_button(self):
        on = self.logic.killswitch
        self.btn_kill.config(text="✕ KILL: ON" if on else "✕ KILL: OFF",
                             bg=RED if on else PANEL)

    # ---- рабочий цикл ----

    def _process_reading(self, name: str, reading):
        action = self.logic.process(name, reading)
        if not action:
            return
        self.events.put(("action", action))
        err = self.logic.press(getattr(self.config, name).key)
        if err:
            self.events.put(("log", f"ОШИБКА: {err}"))

    def _loop(self):
        with ThreadPoolExecutor(max_workers=2) as pool:
            while not self.stop_event.is_set():
                t0 = time.perf_counter()
                try:
                    mon = self.capture.monitor()
                    screen = (mon["width"], mon["height"])
                    frame = (self.capture.grab_full()
                             if self.config.debug_view else None)

                    memory_readings = {}
                    if self.memory is not None:
                        try:
                            memory_readings = self.memory.read_vitals()
                        except Exception as e:
                            if not self._memory_error_logged:
                                self.events.put(("log", f"память: {e}; fallback OCR"))
                                self._memory_error_logged = True

                    readings: Dict[str, Optional[tuple]] = {"hp": None, "mp": None}
                    rois: Dict[str, np.ndarray] = {}
                    for name in ("hp", "mp"):
                        orb = getattr(self.config, name)
                        if not orb.enabled:
                            self.logic.process(name, None)
                            continue
                        memory_reading = memory_readings.get(name)
                        if memory_reading is not None:
                            readings[name] = memory_reading
                            self.engine.last_raw[name] = "память: Life component"
                            self.engine.last_region[name] = None
                            self._process_reading(name, memory_reading)
                            continue
                        rx, ry, rw, rh = region_px(orb, mon)
                        roi = self.capture.grab_region(rx, ry, rw, rh)
                        visible = hud_digits_visible(roi)
                        if visible:
                            self._hud_miss[name] = 0
                            hud_now = True
                        else:
                            self._hud_miss[name] += 1
                            hud_now = (bool(self._hud_ok[name])
                                       and self._hud_miss[name] <= HUD_MISS_LIMIT)
                        if self._hud_ok[name] != hud_now:
                            self._hud_ok[name] = hud_now
                            self.events.put(("log",
                                f"{name.upper()}: HUD {'виден' if hud_now else 'не виден (загрузка/переход) — пауза'}"))
                        if not hud_now:
                            self.logic.process(name, None)
                            continue
                        self.engine.last_region[name] = (rx, ry, rw, rh)
                        rois[name] = roi   # один захват на тик: и HUD-тест, и OCR

                    futures = {n: pool.submit(self.engine.read_roi, r, n)
                               for n, r in rois.items()}
                    for name, fut in futures.items():
                        try:
                            r = fut.result(timeout=OCR_TIMEOUT + 2)
                        except Exception:
                            r = None
                        readings[name] = r
                        self._process_reading(name, r)

                    pcts = dict(self.logic.last_pct)
                    self.events.put(("readings", readings, pcts, frame, screen))
                except Exception as e:
                    self.events.put(("error", f"{e}\n{traceback.format_exc()}"))
                    self.stop_event.wait(1.0)
                elapsed = time.perf_counter() - t0
                self.stop_event.wait(max(0.02, self.config.check_interval - elapsed))

    # ---- насос событий (главный поток) ----

    def _pump(self):
        try:
            while True:
                try:
                    ev = self.events.get_nowait()
                except queue.Empty:
                    break
                try:
                    self._handle_event(ev)
                except Exception as e:
                    # Исключение одного события не должно убивать насос: иначе
                    # обновления статуса замирают навсегда, а рабочий поток
                    # с нажатиями продолжает работать без обратной связи.
                    self.log(f"ОШИБКА обработки события: {e}")
        finally:
            self.root.after(150, self._pump)

    def _handle_event(self, ev):
        kind = ev[0]
        if kind == "log":
            self.log(ev[1])
        elif kind == "kill":
            self.toggle_kill()
        elif kind == "action":
            self.log(ev[1])
            self._set_status("● " + ev[1], RED2)
        elif kind == "error":
            self.log(f"ОШИБКА: {ev[1]}")
            self._set_status("▲ ОШИБКА — СМОТРИ ЛОГ", RED2)
        elif kind == "readings":
            _, readings, pcts, frame, screen = ev
            hp, mp = pcts.get("hp"), pcts.get("mp")
            htxt = f"{_bar(int(hp))} {hp:.0f}%" if hp is not None else f"{_bar(0)} --"
            mtxt = f"{_bar(int(mp))} {mp:.0f}%" if mp is not None else f"{_bar(0)} --"
            self._set_status(f"● HP {htxt}   MP {mtxt}", IND)
            for nm, pct in (("hp", hp), ("mp", mp)):
                lv = self.live_labels[nm]
                thr = self.orb_vars[nm]["threshold"].get()
                lv.config(text=f"{pct:.0f}%" if pct is not None else "--",
                          fg=RED if (pct is not None and pct <= thr) else TXT)
            if self.debug_var.get():
                if self.debug_view is None or not self.debug_view.win.winfo_exists():
                    self.debug_view = DebugView(self.root)
                self.debug_view.show(frame, self.engine, screen,
                                     self.config, readings, pcts)

    def _on_close(self):
        self.stop_event.set()
        if self.thread is not None:
            self.thread.join(timeout=2.0)
        if sys.platform == "win32":
            try:
                keyboard.unhook_all_hotkeys()
            except Exception:
                pass
        try:
            self.config.save(CONFIG_PATH)
        except OSError:
            pass
        self.root.destroy()

    def run(self):
        self.root.mainloop()

def main():
    if sys.platform == "win32":
        import ctypes
        try:
            ctypes.windll.shcore.SetProcessDpiAwareness(2)
        except Exception:
            try:
                ctypes.windll.user32.SetProcessDPIAware()
            except Exception:
                pass
    config = FlaskConfig.load(CONFIG_PATH)
    app = GuiApp(config)
    app.run()

if __name__ == "__main__":
    main()
