# -*- coding: utf-8 -*-
"""Чтение HP/MP из Life component Path of Exile 2 с OCR-fallback в autoFlask."""

import re
import struct


PROCESS_NAMES = ("PathOfExile.exe", "PathOfExileSteam.exe")

# GameHelper2 / POE2Radar: cmp [rip+rel32], rbp; rel32 -> глобальный slot GameState.
GAME_STATE_AOB = [
    0x48, 0x39, 0x2D, None, None, None, None,
    0x0F, 0x85, None, None, None, None,
    0xB9, None, None, None, None,
    0xE8, None, None, None, None,
    0x48, 0x8B, 0xF8,
    0x48, 0x89, 0x44, 0x24, 0x50,
]
AOB_DISP_OFFSET = 3
AOB_INSTR_LEN = 7

GAME_STATE_CURRENT_STATE_PTR = 0x10
GAME_STATE_STATES = 0x50
GAME_STATE_STATE_SLOT_STRIDE = 0x10
GAME_STATE_STATE_SLOT_COUNT = 13
IN_GAME_STATE_AREA_INSTANCE_DATA = 0x290
AREA_INSTANCE_LOCAL_PLAYERS = 0x5D0

ENTITY_DETAILS_PTR = 0x08
ENTITY_COMPONENT_LIST = 0x10
ENTITY_DETAILS_COMPONENT_LOOKUP_PTR = 0x28
COMPONENT_LOOKUP_NAME_AND_INDEX_BUCKET = 0x28
COMPONENT_LOOKUP_ENTRY_STRIDE = 0x10

LIFE_HEALTH_OFFSET = 0x1B0
LIFE_MANA_OFFSET = 0x208
VITAL_RESERVED_FLAT = 0x10
VITAL_RESERVED_FRACTION = 0x14
VITAL_MAX = 0x2C
VITAL_CURRENT = 0x30
VITAL_STRUCT_SIZE = 0x34


class MemoryReading(tuple):
    """(current, unreserved_max); slash=True и memory=True для FlaskLogic."""

    slash: bool
    memory: bool

    def __new__(cls, cur: int, mx: int):
        self = super().__new__(cls, (cur, mx))
        self.slash = True
        self.memory = True
        return self


def _bytes(pm, address: int, size: int):
    try:
        data = pm.read_bytes(address, size)
    except Exception:
        return None
    return data if isinstance(data, (bytes, bytearray)) and len(data) == size else None


def _ptr(pm, address: int) -> int:
    data = _bytes(pm, address, 8)
    if data is None:
        return 0
    value = int.from_bytes(data, "little")
    return value if 0x10000 <= value <= 0x7FFFFFFFFFFF else 0


def _i32(pm, address: int):
    data = _bytes(pm, address, 4)
    if data is None:
        return None
    return int.from_bytes(data, "little", signed=True)


def _aob_regex(pattern) -> bytes:
    out = bytearray()
    for value in pattern:
        if value is None:
            out.extend(b".")
        else:
            out.extend(re.escape(bytes([value])))
    return bytes(out)


def _read_vital(pm, address: int):
    data = _bytes(pm, address, VITAL_STRUCT_SIZE)
    if data is None:
        return None
    return (
        int.from_bytes(data[VITAL_RESERVED_FLAT:VITAL_RESERVED_FLAT + 4],
                       "little", signed=True),
        int.from_bytes(data[VITAL_RESERVED_FRACTION:VITAL_RESERVED_FRACTION + 4],
                       "little", signed=True),
        int.from_bytes(data[VITAL_MAX:VITAL_MAX + 4], "little", signed=True),
        int.from_bytes(data[VITAL_CURRENT:VITAL_CURRENT + 4], "little", signed=True),
    )


def _vital_valid(vital, known_offset: bool = False) -> bool:
    if vital is None:
        return False
    reserved_flat, reserved_fraction, mx, cur = vital
    if mx <= 0 or mx > 10_000_000:
        return False
    if reserved_flat < 0 or reserved_flat > mx:
        return False
    if reserved_fraction < 0 or reserved_fraction > 10000:
        return False
    if known_offset:
        return -mx <= cur <= 10_000_000
    return -mx <= cur <= mx + 1


def _unreserved_max(vital) -> int:
    reserved_flat, reserved_fraction, mx, _ = vital
    reserved = (reserved_fraction * mx + 9999) // 10000 + reserved_flat
    return max(0, mx - reserved)


class MemoryEngine:
    """AOB -> GameState -> AreaInstance -> local player -> Life component.

    Offset’ы VitalStruct самоисцеляются в узком окне, как в POE2Radar.
    Если чтение памяти недоступно, вызывающий использует OCR.
    """

    def __init__(self, pm=None):
        self.pm = pm
        self._process_name = None
        self._aob_scanned = False
        self._aob_slots = []
        self._life_addr = 0
        self._player_addr = 0
        self._offsets = {"hp": LIFE_HEALTH_OFFSET, "mp": LIFE_MANA_OFFSET}
        self._offset_resolved = {"hp": False, "mp": False}
        self.last_source = {"hp": "ocr", "mp": "ocr"}

    def _ensure_process(self) -> bool:
        if self.pm is not None:
            if self._process_name is None:
                return True
            try:
                base = self.pm.base_address
                if base and self.pm.read_bytes(base, 2):
                    return True
            except Exception:
                pass
            self._drop_process()
        try:
            import pymem
        except ImportError:
            return False
        for name in PROCESS_NAMES:
            try:
                pm = pymem.Pymem()
                pm.open_process_from_name(name)
                self.pm = pm
                self._process_name = name
                self._reset_chain()
                return True
            except Exception:
                continue
        return False

    def _drop_process(self):
        if self.pm is not None:
            try:
                self.pm.close_process()
            except Exception:
                pass
        self.pm = None
        self._process_name = None
        self._reset_chain()

    def _reset_chain(self):
        self._aob_scanned = False
        self._aob_slots = []
        self._life_addr = 0
        self._player_addr = 0
        self._offset_resolved = {"hp": False, "mp": False}

    def _find_aob_slots(self):
        if self._aob_scanned:
            return self._aob_slots
        self._aob_scanned = True
        if self.pm is None:
            return []
        module = getattr(self.pm, "process_base", None)
        if module is None:
            return []
        try:
            matches = self.pm.pattern_scan_module(
                _aob_regex(GAME_STATE_AOB), module, return_multiple=True)
        except Exception:
            return []
        if not matches:
            return []
        if isinstance(matches, int):
            matches = [matches]
        slots = []
        for match in list(matches)[:128]:
            disp = _i32(self.pm, match + AOB_DISP_OFFSET)
            if disp is None:
                continue
            slot = match + AOB_INSTR_LEN + disp
            if 0x10000 <= slot <= 0x7FFFFFFFFFFF:
                slots.append(slot)
        self._aob_slots = slots
        return slots

    def _read_utf8(self, address: int, limit: int = 32) -> str:
        try:
            data = self.pm.read_bytes(address, limit)
        except Exception:
            return ""
        if not isinstance(data, (bytes, bytearray)) or not data:
            return ""
        return bytes(data).split(b"\0", 1)[0].decode("utf-8", errors="ignore")

    def _read_std_wstring(self, address: int) -> str:
        size = _i32(self.pm, address + 0x10)
        if size is None or size <= 0 or size > 1024:
            return ""
        if size < 8:
            data = _bytes(self.pm, address, size * 2)
        else:
            pointer = _ptr(self.pm, address)
            if not pointer:
                return ""
            data = _bytes(self.pm, pointer, size * 2)
        if data is None:
            return ""
        return bytes(data).decode("utf-16-le", errors="ignore").split("\x00", 1)[0]

    def _read_metadata(self, entity: int) -> str:
        details = _ptr(self.pm, entity + ENTITY_DETAILS_PTR)
        if not details:
            return ""
        return self._read_std_wstring(details + 0x08)

    def _resolve_local_player(self, area: int) -> int:
        data = _bytes(self.pm, area + AREA_INSTANCE_LOCAL_PLAYERS, 24)
        if data is None:
            return 0
        first, last, end = struct.unpack("<QQQ", data)
        if not first or end < last:
            return 0
        size = last - first
        if size < 8 or size > 32 or size % 8:
            return 0
        for address in range(first, last, 8):
            player = _ptr(self.pm, address)
            if player and self._read_metadata(player).startswith("Metadata/Characters/"):
                return player
        return 0

    def _resolve_component(self, entity: int, name: str) -> int:
        details = _ptr(self.pm, entity + ENTITY_DETAILS_PTR)
        if not details:
            return 0
        lookup = _ptr(self.pm, details + ENTITY_DETAILS_COMPONENT_LOOKUP_PTR)
        if not lookup:
            return 0
        data = _bytes(self.pm, entity + ENTITY_COMPONENT_LIST, 24)
        if data is None:
            return 0
        first, last, _ = struct.unpack("<QQQ", data)
        if not first or last < first:
            return 0
        comp_count = (last - first) // 8
        if comp_count <= 0 or comp_count > 256:
            return 0

        bucket = lookup + COMPONENT_LOOKUP_NAME_AND_INDEX_BUCKET
        bucket_first = _ptr(self.pm, bucket)
        bucket_last = _ptr(self.pm, bucket + 8)
        if not bucket_first or not bucket_last or bucket_last < bucket_first:
            return 0
        entries = (bucket_last - bucket_first) // COMPONENT_LOOKUP_ENTRY_STRIDE
        if entries <= 0 or entries > 256:
            return 0

        for index in range(entries):
            entry = bucket_first + index * COMPONENT_LOOKUP_ENTRY_STRIDE
            name_ptr = _ptr(self.pm, entry)
            component_index = _i32(self.pm, entry + 8)
            if (not name_ptr or component_index is None
                    or component_index < 0 or component_index >= comp_count):
                continue
            if self._read_utf8(name_ptr) != name:
                continue
            return _ptr(self.pm, first + component_index * 8)
        return 0

    def _resolve_chain(self) -> bool:
        if not self._ensure_process():
            return False
        for slot in self._find_aob_slots():
            game_state = _ptr(self.pm, slot)
            if not game_state:
                continue
            candidates = []
            vec_first = _ptr(self.pm, game_state + GAME_STATE_CURRENT_STATE_PTR)
            if vec_first:
                candidates.append(_ptr(self.pm, vec_first))
            for i in range(GAME_STATE_STATE_SLOT_COUNT):
                address = (game_state + GAME_STATE_STATES
                           + i * GAME_STATE_STATE_SLOT_STRIDE)
                candidates.append(_ptr(self.pm, address))
            for in_game_state in candidates:
                if not in_game_state:
                    continue
                area = _ptr(self.pm, in_game_state
                            + IN_GAME_STATE_AREA_INSTANCE_DATA)
                if not area:
                    continue
                player = self._resolve_local_player(area)
                if not player:
                    continue
                life = self._resolve_component(player, "Life")
                if not life:
                    continue
                self._player_addr = player
                self._life_addr = life
                self._offset_resolved = {"hp": False, "mp": False}
                return True
        return False

    def _resolve_vital_offset(self, name: str):
        if self._offset_resolved[name]:
            return self._offsets[name]
        if not self._life_addr:
            return None
        configured = self._offsets[name]
        vital = _read_vital(self.pm, self._life_addr + configured)
        if _vital_valid(vital, known_offset=True):
            self._offset_resolved[name] = True
            return configured

        best = None
        best_distance = None
        start = max(0x80, configured - 0x18)
        for offset in range(start, configured + 0x30 + 1, 4):
            candidate = _read_vital(self.pm, self._life_addr + offset)
            if not _vital_valid(candidate):
                continue
            distance = abs(offset - configured)
            if best_distance is None or distance < best_distance:
                best, best_distance = offset, distance
        if best is None and name == "hp":
            for offset in range(0x80, 0x400 + 1, 4):
                candidate = _read_vital(self.pm, self._life_addr + offset)
                if _vital_valid(candidate):
                    best = offset
                    break
        if best is None:
            return None
        self._offsets[name] = best
        self._offset_resolved[name] = True
        return best

    def read_vitals(self) -> dict:
        """Возвращает {'hp': MemoryReading, 'mp': MemoryReading} для удачных чтений."""
        result = {}
        if not self._ensure_process():
            return result
        if not self._life_addr and not self._resolve_chain():
            return result

        for name in ("hp", "mp"):
            offset = self._resolve_vital_offset(name)
            if offset is None:
                self.last_source[name] = "ocr"
                continue
            vital = _read_vital(self.pm, self._life_addr + offset)
            if not _vital_valid(vital, known_offset=True):
                self._life_addr = 0
                self._offset_resolved = {"hp": False, "mp": False}
                if not self._resolve_chain():
                    self.last_source[name] = "ocr"
                    continue
                offset = self._resolve_vital_offset(name)
                if offset is None:
                    self.last_source[name] = "ocr"
                    continue
                vital = _read_vital(self.pm, self._life_addr + offset)
            if not _vital_valid(vital, known_offset=True):
                self.last_source[name] = "ocr"
                continue
            mx = _unreserved_max(vital)
            if mx <= 0:
                self.last_source[name] = "ocr"
                continue
            cur = vital[3]
            result[name] = MemoryReading(cur, mx)
            self.last_source[name] = "memory"
        return result
