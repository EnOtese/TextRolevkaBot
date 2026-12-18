"""Random combat encounter generator, balance scaling, and SQLite combat tracker."""

from __future__ import annotations

import html
import json
import random
import re
import sqlite3
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path

from characters import (
    DEFAULT_DB_PATH,
    DEFAULT_MAX_ENERGY,
    ENERGY_COMBAT_COST,
    Character,
    CharacterStore,
    InventoryItem,
    LootDropStore,
    _extract_simple_weapon_bonus,
    apply_damage_bonus,
    boost_burst_damage_expr,
    boost_headshot_damage_expr,
    calc_evasion,
    COMBAT_REACTION_CAP,
    HACK_SCRIPTS,
    MECH_MODULES,
    dump_injuries,
    effective_armor_kz,
    format_injuries_compact,
    format_weapon_accuracy_display,
    get_active_effects_totals,
    get_clothing_modifiers,
    get_effective_intellect,
    get_effective_max_energy,
    get_effective_strength,
    get_energy_debuffs,
    get_equipped_cyberdeck,
    get_equipped_drone,
    get_implant_totals,
    get_injury_debuffs,
    get_mech_effective_stats,
    has_heavy_armor_equipped,
    is_heavy_melee_weapon,
    is_lmg_weapon,
    is_shotgun_weapon,
    is_sniper_weapon,
    is_two_handed_weapon,
    parse_injuries,
    render_loot_drop_message,
    resolve_armor_hit,
    resolve_medical_consumable,
)
from dice import DiceParseError, roll_expression
from loot import CURRENCY_NAME, RARITY_META, Rarity

ENC_CB_PREFIX = "enc:"
_ENC_RNG = random.SystemRandom()

DIFFICULTIES: dict[str, tuple[str, str, float, int]] = {
    # key: (icon, label, budget_multiplier, loot_modifier)
    "easy": ("🟢", "Лёгкая", 0.7, -1),
    "medium": ("🟡", "Средняя", 1.0, 0),
    "hard": ("🔴", "Тяжёлая", 1.45, 1),
    "deadly": ("💀", "Смертельная", 2.0, 2),
}

FACTIONS: dict[str, tuple[str, str]] = {
    # key: (icon, label)
    "random": ("🎲", "Случайная"),
    "mercs": ("🪖", "ЧВК"),
    "drones": ("🤖", "Дроны и Мехи"),
    "mechs": ("🦾", "Мехи (Боссы)"),
    "clones": ("🧬", "Клоны Виши"),
    "mixed": ("🔀", "Смешанная"),
}

COMPOSITIONS: dict[str, tuple[str, str]] = {
    "auto": ("🎲", "Авто"),
    "solo": ("👑", "Одиночка/Босс"),
    "squad": ("👥", "Отряд (2–3)"),
    "horde": ("🐺", "Стая/Толпа (4+)"),
    "boss_guards": ("🛡", "Босс + охрана"),
}

FRONTLINE_META: dict[int, tuple[str, str]] = {
    0: ("⚔️", "Авангард"),
    1: ("🎯", "Центр"),
    2: ("🔭", "Тыл"),
}


def _default_enemy_position(tmpl: "EnemyTemplate") -> int:
    if tmpl.key in ("merc_scout", "merc_breacher", "drone_scout", "mech_atlas", "mech_goliath"):
        return 0
    if tmpl.key in ("merc_sniper", "merc_ew"):
        return 2
    return 1


def get_combat_distance(pos_attacker: int, pos_target: int) -> int:
    """Return distance (0..4) between mirrored frontlines: 0=point-blank, 1=close, 2=medium, 3..4=far."""
    return max(0, min(4, int(pos_attacker) + int(pos_target)))


def get_distance_label(dist: int) -> str:
    if dist <= 0:
        return "В упор"
    if dist == 1:
        return "Ближняя"
    if dist == 2:
        return "Средняя"
    return "Дальняя"


def get_weapon_distance_mod(weapon: InventoryItem | None, dist: int) -> int:
    """Return accuracy modifier based on weapon class and combat distance (0..4)."""
    if weapon is None or weapon.max_ammo <= 0:
        if dist <= 0:
            return 1
        if dist == 1:
            return 0
        return -3
    low_name = weapon.name.lower()
    if "бортовая автопушка" in low_name:
        if dist == 0 or dist >= 4:
            return -1
        return 0
    if "бортовой энергоизлучатель" in low_name:
        if dist <= 2:
            return 0
        if dist == 3:
            return -1
        return -2
    cal = weapon.ammo_type.strip().lower()
    if cal == "12к" or any(kw in low_name for kw in ("дробовик", "ружь", "обрез")):
        if dist <= 1:
            return 1
        if dist == 2:
            return -1
        return -4
    if cal == ".308" or "снайпер" in low_name:
        if dist == 0:
            return -4
        if dist == 1:
            return -2
        if dist == 2:
            return 0
        return 1
    if cal in ("9x19", ".357") or any(kw in low_name for kw in ("пистолет", "револьвер")):
        if dist <= 2:
            return 0
        if dist == 3:
            return -2
        return -3
    if cal == "7.62" or "пулем" in low_name:
        if dist == 0:
            return -2
        if dist <= 3:
            return 0
        return -1
    # Assault rifles / carbines / default firearms
    if dist == 0 or dist >= 4:
        return -1
    return 0


def _get_participant_weapons(char: Character | None, p: "EncounterParticipant | None") -> list[tuple[int, InventoryItem]]:
    """Return equipped weapons plus mounted mech weapon (eq_idx == -2) if active."""
    if p is not None and p.in_mech and p.mech_hp > 0 and p.mech_class == "light_mech":
        weapons: list[tuple[int, InventoryItem]] = []
    else:
        weapons = [
            (eq_i, it)
            for eq_i, it in (enumerate(char.equipment_items) if char else ())
            if it.slot == "weapon"
        ]
    if p is not None and p.in_mech and p.mech_hp > 0 and p.mech_weapon_key in MECH_MODULES:
        _, title, _, base_price, w_stats, desc = MECH_MODULES[p.mech_weapon_key]
        atk_b = int(w_stats.get("atk", 0))
        dmg = str(w_stats.get("damage", "2d6"))
        w_mode = str(w_stats.get("mode", "single"))
        max_a = p.mech_max_ammo if p.mech_max_ammo > 0 else int(w_stats.get("ammo", 6))
        mech_it = InventoryItem(
            name=title,
            qty=1,
            price=base_price,
            slot="weapon",
            attack_expr=f"1d20+{atk_b}" if atk_b > 0 else "1d20",
            damage_expr=dmg,
            ammo=max(0, min(max_a, p.mech_ammo)),
            max_ammo=max_a,
            allow_single=True,
            allow_burst=(w_mode == "burst_auto"),
            allow_auto=(w_mode == "burst_auto"),
            burst_cost=3,
            auto_cost=6,
        )
        weapons.append((-2, mech_it))
    elif p is not None and p.in_mech and p.mech_hp > 0 and p.mech_class == "light_mech" and not weapons:
        weapons.append((
            -2,
            InventoryItem(
                name="Таран манипулятором",
                qty=1,
                price=0,
                slot="weapon",
                attack_expr="1d20",
                damage_expr="1d6",
                ammo=0,
                max_ammo=0,
                allow_single=True,
            ),
        ))
    return weapons


def _is_melee_enemy_text(low_name: str, low_trait: str = "") -> bool:
    return any(
        kw in low_name or kw in low_trait
        for kw in ("клинок", "когт", "дубин", "кулак", "рукопаш", "меч", "топор", "ближн", "нож", "мачете")
    )


def _is_mechanical_enemy(enemy: "EncounterEnemy") -> bool:
    low_name = enemy.name.lower()
    return any(kw in low_name for kw in ("дрон", "турель", "мех", "бот", "робот"))


def _is_cyborg_enemy(enemy: "EncounterEnemy") -> bool:
    low = (enemy.name + " " + enemy.trait).lower()
    return any(kw in low for kw in ("киборг", "имплант", "рэб"))


def _get_enemy_distance_mod(enemy: "EncounterEnemy", dist: int) -> int:
    low_name = enemy.name.lower()
    if _is_melee_enemy_text(low_name, enemy.trait.lower()):
        if dist <= 0:
            return 1
        if dist == 1:
            return 0
        return -3
    if any(kw in low_name for kw in ("дробовик",)):
        if dist <= 1:
            return 1
        if dist == 2:
            return -1
        return -4
    if "снайпер" in low_name:
        if dist == 0:
            return -4
        if dist == 1:
            return -2
        if dist == 2:
            return 0
        return 1
    if "пулем" in low_name:
        if dist == 0:
            return -2
        if dist <= 3:
            return 0
        return -1
    if dist == 0 or dist >= 4:
        return -1
    return 0


@dataclass(frozen=True)
class EnemyTemplate:
    key: str
    name: str
    faction: str
    role: str  # minion | regular | elite | boss
    power_cost: float
    hp_base: int
    armor_kz: int
    reaction: int
    attack_bonus: int
    damage_expr: str
    trait: str


ENEMY_TEMPLATES: tuple[EnemyTemplate, ...] = (
    # --- PMCs (ЧВК) ---
    EnemyTemplate(
        "merc_scout",
        "Разведчик ЧВК",
        "mercs",
        "minion",
        0.65,
        10,
        3,
        3,
        1,
        "1d6+1",
        "Фланговый манёвр: быстро меняет позицию",
    ),
    EnemyTemplate(
        "merc_rifleman",
        "Штурмовик ЧВК",
        "mercs",
        "regular",
        1.1,
        14,
        5,
        2,
        1,
        "1d8+1",
        "Слаженный огонь из укрытия",
    ),
    EnemyTemplate(
        "merc_medic",
        "Полевой медик ЧВК",
        "mercs",
        "regular",
        1.0,
        13,
        4,
        2,
        1,
        "1d6+1",
        "Медпакет: раз в бой лечит союзника (+4 HP)",
    ),
    EnemyTemplate(
        "merc_breacher",
        "Штурмовик-дробовик ЧВК",
        "mercs",
        "regular",
        1.2,
        15,
        5,
        1,
        1,
        "2d6",
        "Дробовик: опасен на ближней дистанции",
    ),
    EnemyTemplate(
        "merc_sniper",
        "Снайпер ЧВК",
        "mercs",
        "elite",
        1.55,
        12,
        4,
        2,
        2,
        "1d10+3",
        "Прицел: бьёт с дальней дистанции",
    ),
    EnemyTemplate(
        "merc_gunner",
        "Пулемётчик ЧВК",
        "mercs",
        "elite",
        1.75,
        18,
        6,
        1,
        0,
        "2d6+2",
        "Подавляющий огонь очередями",
    ),
    EnemyTemplate(
        "merc_sapper",
        "Инженер-сапёр ЧВК",
        "mercs",
        "elite",
        1.6,
        15,
        5,
        2,
        1,
        "1d8+2",
        "Осколочная граната 1 раз за бой (2d6 по зоне; ЭМИ против мехов/киборгов)",
    ),
    EnemyTemplate(
        "merc_ew",
        "Оператор РЭБ ЧВК",
        "mercs",
        "elite",
        1.65,
        13,
        4,
        2,
        1,
        "1d6+1",
        "РЭБ (Инт +3, RAM 4): взлом оптики и замыкание по мехам/киборгам",
    ),
    EnemyTemplate(
        "merc_commander",
        "Командир ЧВК",
        "mercs",
        "boss",
        2.25,
        24,
        6,
        2,
        2,
        "1d10+2",
        "Тактик: координирует отряд (+1 к атаке союзников)",
    ),
    # --- Drones & Mechs (Дроны и Мехи) ---
    EnemyTemplate(
        "drone_scout",
        "Дрон-разведчик",
        "drones",
        "minion",
        0.55,
        8,
        3,
        3,
        1,
        "1d6",
        "Летающий: +1 к уклонению",
    ),
    EnemyTemplate(
        "drone_turret",
        "Авто-турель",
        "drones",
        "regular",
        1.15,
        14,
        5,
        0,
        2,
        "1d8+1",
        "Неподвижна, но стабильно стреляет",
    ),
    EnemyTemplate(
        "drone_enforcer",
        "Охранный мех-бот",
        "drones",
        "elite",
        1.7,
        18,
        6,
        1,
        2,
        "1d10+2",
        "Усиленная броня: гасит слабые калибры",
    ),
    EnemyTemplate(
        "mech_atlas",
        "Мех «Атлас»",
        "mechs",
        "boss",
        2.6,
        28,
        9,
        1,
        2,
        "2d8+2",
        "Боевой мех (КЗ 9): пехотное оружие рикошетит, опасен для любого отряда",
    ),
    EnemyTemplate(
        "mech_goliath",
        "Штурмовой Мех «Голиаф»",
        "mechs",
        "boss",
        3.1,
        34,
        11,
        1,
        2,
        "2d10+2",
        "Тяжёлый мех-босс (КЗ 11): сокрушает пехоту, нужен другой мех или тяжёлое ПТ-оружие",
    ),
    # --- Vichy Clones (Клоны Виши — строго одна вариация, не в смешанных боях) ---
    EnemyTemplate(
        "vichy_clone",
        "Клон Виши",
        "clones",
        "regular",
        1.15,
        14,
        5,
        2,
        1,
        "1d8+1",
        "AR-15 (5.56): унифицированный клон под копирку",
    ),
)

# Trophy loot pools per enemy faction (no location attachment)
_ENEMY_TROPHY_POOLS: dict[
    str, tuple[tuple[str, Rarity, str, int, tuple[str, ...], dict[str, object]], ...]
] = {
    "mercs": (
        (
            "Потрёпанный магазин 5.45/5.56",
            Rarity.COMMON,
            "Б/у",
            35,
            ("сталь", "оружейный_узел"),
            {"slot": "mag", "ammo": 0, "max_ammo": 30, "ammo_type": "5.56"},
        ),
        (
            "Индивидуальный перевязочный пакет",
            Rarity.COMMON,
            "Целое",
            40,
            ("медицина", "ткань"),
            {"slot": "medkit", "note": "+4 HP | Стаб. тяжёлую травму"},
        ),
        (
            "Тактические перчатки и подсумок",
            Rarity.COMMON,
            "Б/у",
            45,
            ("кевлар", "ткань"),
            {"slot": "clothing", "armor_def": "1 подсумок", "rig_slots": 1, "rig_items": [None]},
        ),
        ("Кевларовая бронепластина (целая)", Rarity.RARE, "Целое", 140, ("кевлар", "броня"), {}),
        (
            "Полевая аптечка ЧВК",
            Rarity.RARE,
            "Целое",
            125,
            ("медицина", "стимулятор"),
            {"slot": "medkit", "note": "+6 HP | Лечит 1 лёгкую травму"},
        ),
        ("Коллиматорный прицел ЧВК", Rarity.RARE, "Б/у", 155, ("оптика", "оружейный_узел"), {}),
        (
            "Штурмовой жилет ЧВК (КЗ 4)",
            Rarity.EPIC,
            "Б/у",
            380,
            ("кевлар", "титан", "броня"),
            {"slot": "armor", "armor_def": "КЗ 4", "armor_kz": 4, "durability": 10, "max_durability": 12},
        ),
        ("Зашифрованный тактический планшет", Rarity.EPIC, "Рабочее", 340, ("электроника", "память"), {}),
        ("Глушитель и ЛЦУ спецназа", Rarity.LEGENDARY, "Отличное", 780, ("титан", "оптика", "оружейный_узел"), {}),
    ),
    "clones": (
        (
            "Магазин STANAG 5.56 (30 патр.)",
            Rarity.COMMON,
            "Стандарт",
            40,
            ("сталь", "оружейный_узел"),
            {"slot": "mag", "ammo": 0, "max_ammo": 30, "ammo_type": "5.56"},
        ),
        (
            "Штатный ИПП Виши",
            Rarity.COMMON,
            "Целое",
            38,
            ("медицина", "ткань"),
            {"slot": "medkit", "note": "+4 HP | Стаб. тяжёлую травму"},
        ),
        ("Тактическая гарнитура Виши", Rarity.COMMON, "Б/у", 50, ("электроника", "пластик"), {}),
        (
            "Карабин AR-15 (5.56, стандарт Виши)",
            Rarity.RARE,
            "Рабочее",
            240,
            ("оружейный_узел", "сталь"),
            {
                "slot": "weapon",
                "attack_expr": "+1",
                "damage_expr": "1d8+1",
                "ammo": 15,
                "max_ammo": 30,
                "ammo_type": "5.56",
                "auto_cost": 6,
                "allow_single": True,
                "allow_burst": True,
                "allow_auto": True,
            },
        ),
        (
            "Унифицированный жилет Виши (КЗ 3)",
            Rarity.RARE,
            "Б/у",
            175,
            ("кевлар", "броня"),
            {"slot": "armor", "armor_def": "КЗ 3", "armor_kz": 3, "durability": 8, "max_durability": 9},
        ),
        ("Биометрический жетон Клона Виши", Rarity.RARE, "Целое", 110, ("электроника", "память"), {}),
        ("Прицел ACOG 4x (стандарт Виши)", Rarity.EPIC, "Отличное", 360, ("оптика", "оружейный_узел"), {}),
    ),
    "drones": (
        ("Повреждённый сервопривод", Rarity.COMMON, "Под разбор", 42, ("сталь", "механика"), {}),
        ("Промышленная аккумуляторная ячейка", Rarity.COMMON, "Б/у", 48, ("электроника", "энергия"), {}),
        ("Оптический сенсор дрона", Rarity.RARE, "Целое", 135, ("оптика", "электроника"), {}),
        ("Гиростабилизатор турели", Rarity.RARE, "Б/у", 150, ("механика", "сталь"), {}),
        ("Модуль наведения авто-бота", Rarity.EPIC, "Рабочее", 410, ("электроника", "нейрочип"), {}),
        ("Титановая пластина шасси", Rarity.EPIC, "Целое", 430, ("титан", "броня"), {}),
    ),
    "mechs": (
        ("Оплавленный силовой кабель", Rarity.COMMON, "Под разбор", 38, ("медь", "проводка"), {}),
        ("Титановый крепёж сервопривода", Rarity.COMMON, "Целое", 44, ("титан", "крепёж"), {}),
        ("Осколок титановой брони меха", Rarity.RARE, "Под разбор", 160, ("титан", "сталь"), {}),
        ("Силовой гидравлический цилиндр", Rarity.RARE, "Б/у", 190, ("механика", "титан"), {}),
        ("Блок управления автопушкой", Rarity.EPIC, "Рабочее", 460, ("оружейный_узел", "электроника"), {}),
        ("Титановая бронеплита «Голиаф»", Rarity.EPIC, "Целое", 520, ("титан", "броня"), {}),
        ("Ядро микрореактора меха", Rarity.LEGENDARY, "Целое", 950, ("энергия", "титан", "электроника"), {}),
    ),
}


@dataclass
class EncounterEnemy:
    idx: int
    name: str
    role: str
    hp: int
    max_hp: int
    armor_kz: int
    reaction: int
    attack_bonus: int
    damage_expr: str
    trait: str
    armor_durability: int = 0
    max_armor_durability: int = 0
    initiative: int | None = None
    suppressed: bool = False
    trait_used: bool = False
    position: int = 1
    ram: int = 0
    max_ram: int = 0
    optic_jammed: bool = False
    ping_vuln_owner_id: int | None = None
    ping_vuln_cycles: int = 0
    hijacked_turns: int = 0
    hijack_used: bool = False
    jammed: bool = False

    @property
    def evasion(self) -> int:
        bonus = 1 if ("уклонению" in self.trait and not self.optic_jammed) else 0
        ping_pen = -2 if self.ping_vuln_cycles > 0 else 0
        return 10 + self.reaction + bonus + ping_pen

    @property
    def effective_kz(self) -> int:
        base = effective_armor_kz(
            self.armor_kz, self.armor_durability, self.max_armor_durability
        )
        if self.ping_vuln_cycles > 0 and base > 0:
            return max(0, base - 1)
        return base

    @property
    def is_alive(self) -> bool:
        return self.hp > 0

    @property
    def total_attack_mod(self) -> int:
        return self.reaction + self.attack_bonus

    @property
    def attack_expr(self) -> str:
        mod = self.total_attack_mod
        if mod > 0:
            return f"1d20+{mod}"
        if mod < 0:
            return f"1d20{mod}"
        return "1d20"

    def to_dict(self) -> dict[str, object]:
        return {
            "idx": self.idx,
            "name": self.name,
            "role": self.role,
            "hp": self.hp,
            "max_hp": self.max_hp,
            "armor_kz": self.armor_kz,
            "armor_durability": self.armor_durability,
            "max_armor_durability": self.max_armor_durability,
            "reaction": self.reaction,
            "attack_bonus": self.attack_bonus,
            "damage_expr": self.damage_expr,
            "trait": self.trait,
            "initiative": self.initiative,
            "suppressed": self.suppressed,
            "trait_used": self.trait_used,
            "position": self.position,
            "ram": self.ram,
            "max_ram": self.max_ram,
            "optic_jammed": self.optic_jammed,
            "ping_vuln_owner_id": self.ping_vuln_owner_id,
            "ping_vuln_cycles": self.ping_vuln_cycles,
            "hijacked_turns": self.hijacked_turns,
            "hijack_used": self.hijack_used,
            "jammed": self.jammed,
        }

    @classmethod
    def from_dict(cls, data: dict[str, object]) -> EncounterEnemy:
        init_val = data.get("initiative")
        kz = max(0, int(data.get("armor_kz", 0)))
        if "max_armor_durability" in data:
            max_dur = max(0, int(data.get("max_armor_durability", 0) or 0))
            dur = max(0, min(max_dur, int(data.get("armor_durability", 0) or 0)))
        elif kz > 0:
            max_dur = kz * 3
            dur = max_dur
        else:
            max_dur = 0
            dur = 0
        return cls(
            idx=int(data.get("idx", 0)),
            name=str(data.get("name", "Враг")),
            role=str(data.get("role", "regular")),
            hp=max(0, int(data.get("hp", 10))),
            max_hp=max(1, int(data.get("max_hp", 10))),
            armor_kz=kz,
            armor_durability=dur,
            max_armor_durability=max_dur,
            reaction=int(data.get("reaction", 0)),
            attack_bonus=int(data.get("attack_bonus", 0)),
            damage_expr=str(data.get("damage_expr", "1d6")),
            trait=str(data.get("trait", "")),
            initiative=int(init_val) if init_val is not None else None,
            suppressed=bool(data.get("suppressed", False)),
            trait_used=bool(data.get("trait_used", False)),
            position=max(0, min(2, 1 if data.get("position") is None else int(data["position"]))),
            ram=max(0, int(data.get("ram", 0) or 0)),
            max_ram=max(0, int(data.get("max_ram", 0) or 0)),
            optic_jammed=bool(data.get("optic_jammed", False)),
            ping_vuln_owner_id=int(data["ping_vuln_owner_id"]) if data.get("ping_vuln_owner_id") is not None else None,
            ping_vuln_cycles=max(0, int(data.get("ping_vuln_cycles", 0) or 0)),
            hijacked_turns=max(0, int(data.get("hijacked_turns", 0) or 0)),
            hijack_used=bool(data.get("hijack_used", False)),
            jammed=bool(data.get("jammed", False)),
        )


@dataclass
class EncounterParticipant:
    user_id: int
    char_id: int
    name: str
    hp: int
    max_hp: int
    reaction: int
    armor_kz: int
    armor_dur: int
    max_armor_dur: int
    helmet_kz: int = 0
    helmet_dur: int = 0
    max_helmet_dur: int = 0
    initiative: int | None = None
    attack_buff: int = 0
    suppressed: bool = False
    in_cover: bool = False
    jammed_weapons: tuple[int, ...] = ()
    energy: int = DEFAULT_MAX_ENERGY
    max_energy: int = DEFAULT_MAX_ENERGY
    effect_atk: int = 0
    effect_eva: int = 0
    effect_init: int = 0
    injuries: dict[str, dict[str, object]] = field(default_factory=dict)
    armor_heavy: bool = False
    position: int = 1
    moved_this_turn: bool = False
    knocked_down: bool = False
    # v2.2 Hacking, Implants, Mechs, Drones
    ram: int = 0
    max_ram: int = 0
    deck_bonus: int = 0
    deck_reloaded: bool = False
    implant_count: int = 0
    dist_fix: int = 0
    first_atk_bonus: int = 0
    first_atk_used_round: int = 0
    in_mech: bool = False
    mech_class: str = ""
    mech_name: str = ""
    mech_hp: int = 0
    mech_max_hp: int = 0
    mech_kz: int = 0
    mech_pb: int = 0
    mech_max_pb: int = 0
    mech_str: int = 0
    mech_rea: int = 0
    mech_weapon_key: str = ""
    mech_ammo: int = 0
    mech_max_ammo: int = 0
    mech_anti_emp: int = 0
    mech_hack_sl: int = 0
    mech_atk_bonus: int = 0
    mech_init_bonus: int = 0
    drone_kind: str = ""
    drone_name: str = ""
    drone_hp: int = 0
    drone_max_hp: int = 0
    drone_charges: int = 0

    @property
    def is_alive(self) -> bool:
        return self.hp > 0

    @property
    def evasion(self) -> int:
        inj = get_injury_debuffs(self.injuries)
        eff_max_e = max(5, self.max_energy - inj.max_energy_pen)
        _, _, en_eva_pen, _ = get_energy_debuffs(min(self.energy, eff_max_e), eff_max_e)
        in_live_mech = self.in_mech and self.mech_hp > 0
        if in_live_mech:
            cover_bonus = (
                max(0, 2 + inj.cover_bonus_pen)
                if (self.in_cover and self.mech_class != "light_mech")
                else 0
            )
            kd_pen = -2 if self.knocked_down else 0
            return calc_evasion(self.mech_rea) + en_eva_pen + self.effect_eva + cover_bonus + kd_pen
        heavy_pen = inj.heavy_armor_eva_pen if self.armor_heavy else 0
        cover_bonus = max(0, 2 + inj.cover_bonus_pen) if self.in_cover else 0
        kd_pen = -2 if self.knocked_down else 0
        return calc_evasion(self.reaction) + en_eva_pen + self.effect_eva + inj.eva_pen + heavy_pen + cover_bonus + kd_pen

    @property
    def effective_kz(self) -> int:
        return effective_armor_kz(self.armor_kz, self.armor_dur, self.max_armor_dur)

    def to_dict(self) -> dict[str, object]:
        return {
            "user_id": self.user_id,
            "char_id": self.char_id,
            "name": self.name,
            "hp": self.hp,
            "max_hp": self.max_hp,
            "reaction": self.reaction,
            "armor_kz": self.armor_kz,
            "armor_dur": self.armor_dur,
            "max_armor_dur": self.max_armor_dur,
            "helmet_kz": self.helmet_kz,
            "helmet_dur": self.helmet_dur,
            "max_helmet_dur": self.max_helmet_dur,
            "initiative": self.initiative,
            "attack_buff": self.attack_buff,
            "suppressed": self.suppressed,
            "in_cover": self.in_cover,
            "jammed_weapons": list(self.jammed_weapons),
            "energy": self.energy,
            "max_energy": self.max_energy,
            "effect_atk": self.effect_atk,
            "effect_eva": self.effect_eva,
            "effect_init": self.effect_init,
            "injuries": self.injuries,
            "armor_heavy": self.armor_heavy,
            "position": self.position,
            "moved_this_turn": self.moved_this_turn,
            "knocked_down": self.knocked_down,
            "ram": self.ram,
            "max_ram": self.max_ram,
            "deck_bonus": self.deck_bonus,
            "deck_reloaded": self.deck_reloaded,
            "implant_count": self.implant_count,
            "dist_fix": self.dist_fix,
            "first_atk_bonus": self.first_atk_bonus,
            "first_atk_used_round": self.first_atk_used_round,
            "in_mech": self.in_mech,
            "mech_class": self.mech_class,
            "mech_name": self.mech_name,
            "mech_hp": self.mech_hp,
            "mech_max_hp": self.mech_max_hp,
            "mech_kz": self.mech_kz,
            "mech_pb": self.mech_pb,
            "mech_max_pb": self.mech_max_pb,
            "mech_str": self.mech_str,
            "mech_rea": self.mech_rea,
            "mech_weapon_key": self.mech_weapon_key,
            "mech_ammo": self.mech_ammo,
            "mech_max_ammo": self.mech_max_ammo,
            "mech_anti_emp": self.mech_anti_emp,
            "mech_hack_sl": self.mech_hack_sl,
            "mech_atk_bonus": self.mech_atk_bonus,
            "mech_init_bonus": self.mech_init_bonus,
            "drone_kind": self.drone_kind,
            "drone_name": self.drone_name,
            "drone_hp": self.drone_hp,
            "drone_max_hp": self.drone_max_hp,
            "drone_charges": self.drone_charges,
        }

    @classmethod
    def from_dict(cls, data: dict[str, object]) -> EncounterParticipant:
        init_val = data.get("initiative")
        return cls(
            user_id=int(data.get("user_id", 0)),
            char_id=int(data.get("char_id", 0)),
            name=str(data.get("name", "Игрок")),
            hp=max(0, int(data.get("hp", 10))),
            max_hp=max(1, int(data.get("max_hp", 10))),
            reaction=int(data.get("reaction", 0)),
            armor_kz=max(0, int(data.get("armor_kz", 0))),
            armor_dur=max(0, int(data.get("armor_dur", 0))),
            max_armor_dur=max(0, int(data.get("max_armor_dur", 0))),
            helmet_kz=max(0, int(data.get("helmet_kz", 0))),
            helmet_dur=max(0, int(data.get("helmet_dur", 0))),
            max_helmet_dur=max(0, int(data.get("max_helmet_dur", 0))),
            initiative=int(init_val) if init_val is not None else None,
            attack_buff=int(data.get("attack_buff", 0)),
            suppressed=bool(data.get("suppressed", False)),
            in_cover=bool(data.get("in_cover", False)),
            jammed_weapons=tuple(int(x) for x in (data.get("jammed_weapons") or ())),
            energy=max(0, int(data.get("energy", DEFAULT_MAX_ENERGY))),
            max_energy=max(1, int(data.get("max_energy", DEFAULT_MAX_ENERGY))),
            effect_atk=int(data.get("effect_atk", 0)),
            effect_eva=int(data.get("effect_eva", 0)),
            effect_init=int(data.get("effect_init", 0)),
            injuries=parse_injuries(data.get("injuries")),
            armor_heavy=bool(data.get("armor_heavy", False)),
            position=max(0, min(2, 1 if data.get("position") is None else int(data["position"]))),
            moved_this_turn=bool(data.get("moved_this_turn", False)),
            knocked_down=bool(data.get("knocked_down", False)),
            ram=max(0, int(data.get("ram", 0) or 0)),
            max_ram=max(0, int(data.get("max_ram", 0) or 0)),
            deck_bonus=int(data.get("deck_bonus", 0) or 0),
            deck_reloaded=bool(data.get("deck_reloaded", False)),
            implant_count=max(0, int(data.get("implant_count", 0) or 0)),
            dist_fix=max(0, int(data.get("dist_fix", 0) or 0)),
            first_atk_bonus=max(0, int(data.get("first_atk_bonus", 0) or 0)),
            first_atk_used_round=max(0, int(data.get("first_atk_used_round", 0) or 0)),
            in_mech=bool(data.get("in_mech", False)),
            mech_class=str(data.get("mech_class", "") or ""),
            mech_name=str(data.get("mech_name", "") or ""),
            mech_hp=max(0, int(data.get("mech_hp", 0) or 0)),
            mech_max_hp=max(0, int(data.get("mech_max_hp", 0) or 0)),
            mech_kz=max(0, int(data.get("mech_kz", 0) or 0)),
            mech_pb=max(0, int(data.get("mech_pb", 0) or 0)),
            mech_max_pb=max(0, int(data.get("mech_max_pb", 0) or 0)),
            mech_str=int(data.get("mech_str", 0) or 0),
            mech_rea=int(data.get("mech_rea", 0) or 0),
            mech_weapon_key=str(data.get("mech_weapon_key", "") or ""),
            mech_ammo=max(0, int(data.get("mech_ammo", 0) or 0)),
            mech_max_ammo=max(0, int(data.get("mech_max_ammo", 0) or 0)),
            mech_anti_emp=max(0, int(data.get("mech_anti_emp", 0) or 0)),
            mech_hack_sl=max(0, int(data.get("mech_hack_sl", 0) or 0)),
            mech_atk_bonus=int(data.get("mech_atk_bonus", 0) or 0),
            mech_init_bonus=int(data.get("mech_init_bonus", 0) or 0),
            drone_kind=str(data.get("drone_kind", "") or ""),
            drone_name=str(data.get("drone_name", "") or ""),
            drone_hp=max(0, int(data.get("drone_hp", 0) or 0)),
            drone_max_hp=max(0, int(data.get("drone_max_hp", 0) or 0)),
            drone_charges=max(0, int(data.get("drone_charges", 0) or 0)),
        )


def _participant_from_char(
    user_id: int,
    char: Character,
    *,
    initiative: int | None = None,
    attack_buff: int = 0,
    suppressed: bool = False,
    in_cover: bool = False,
    jammed_weapons: tuple[int, ...] = (),
    position: int = 1,
    moved_this_turn: bool = False,
    knocked_down: bool = False,
    in_mech: bool = False,
    ram: int | None = None,
    deck_reloaded: bool = False,
    first_atk_used_round: int = 0,
    mech_hp_override: int | None = None,
    mech_pb_override: int | None = None,
    mech_ammo_override: int | None = None,
    drone_hp_override: int | None = None,
    drone_charges_override: int | None = None,
) -> EncounterParticipant:
    best_kz = 0
    best_dur = 0
    best_max = 0
    best_eff = -1
    hlm_kz = 0
    hlm_dur = 0
    hlm_max = 0
    hlm_eff = -1
    for it in char.equipment_items:
        if it.slot == "helmet":
            eff = effective_armor_kz(it.armor_kz, it.durability, it.max_durability)
            if eff > hlm_eff or (hlm_eff <= 0 and it.armor_kz > hlm_kz):
                hlm_eff = eff
                hlm_kz = it.armor_kz
                hlm_dur = it.durability
                hlm_max = it.max_durability
        elif it.slot == "armor" or (it.slot != "clothing" and it.rig_slots <= 0 and it.armor_kz > 0):
            eff = effective_armor_kz(it.armor_kz, it.durability, it.max_durability)
            if eff > best_eff or (best_eff <= 0 and it.armor_kz > best_kz):
                best_eff = eff
                best_kz = it.armor_kz
                best_dur = it.durability
                best_max = it.max_durability
    eff_atk, eff_eva, eff_init, _ = get_active_effects_totals(char)
    cloth = get_clothing_modifiers(char)
    _, max_ram, deck_bonus = get_equipped_cyberdeck(char)
    imp = get_implant_totals(char.implants)
    eff_mech = get_mech_effective_stats(char) if in_mech else None
    use_mech = bool(in_mech and eff_mech is not None and int(eff_mech["hp"]) > 0)
    wpn_k = str(eff_mech["weapon_key"]) if use_mech and eff_mech is not None else ""
    wpn_ammo_max = int(MECH_MODULES[wpn_k][4].get("ammo", 0)) if wpn_k in MECH_MODULES else 0
    drone_it, drone_kind, drone_ch = get_equipped_drone(char)
    drone_max_hp = 9 if drone_it is not None else 0
    return EncounterParticipant(
        user_id=user_id,
        char_id=char.id,
        name=char.name,
        hp=char.hp,
        max_hp=char.max_hp,
        reaction=char.stats.get("Реакция", 0),
        armor_kz=best_kz,
        armor_dur=best_dur,
        max_armor_dur=best_max,
        helmet_kz=hlm_kz,
        helmet_dur=hlm_dur,
        max_helmet_dur=hlm_max,
        initiative=initiative,
        attack_buff=attack_buff,
        suppressed=suppressed,
        in_cover=in_cover,
        jammed_weapons=jammed_weapons,
        energy=char.energy,
        max_energy=char.max_energy,
        effect_atk=eff_atk + cloth["atk"],
        effect_eva=eff_eva + cloth["eva"],
        effect_init=eff_init + imp["init"] + cloth["init"],
        injuries=parse_injuries(char.injuries),
        armor_heavy=has_heavy_armor_equipped(char) and not bool(imp["no_heavy_pen"]),
        position=position,
        moved_this_turn=moved_this_turn,
        knocked_down=knocked_down,
        ram=max_ram if ram is None else max(0, min(max_ram, ram)),
        max_ram=max_ram,
        deck_bonus=deck_bonus,
        deck_reloaded=deck_reloaded,
        implant_count=imp["count"],
        dist_fix=imp["dist_fix"],
        first_atk_bonus=imp["first_atk"],
        first_atk_used_round=first_atk_used_round,
        in_mech=use_mech,
        mech_class=str(eff_mech["mech_class"]) if use_mech and eff_mech is not None else "",
        mech_name=str(eff_mech["name"]) if use_mech and eff_mech is not None else "",
        mech_hp=(int(eff_mech["hp"]) if mech_hp_override is None else mech_hp_override) if use_mech and eff_mech is not None else 0,
        mech_max_hp=int(eff_mech["max_hp"]) if use_mech and eff_mech is not None else 0,
        mech_kz=int(eff_mech["kz"]) if use_mech and eff_mech is not None else 0,
        mech_pb=(int(eff_mech["pb"]) if mech_pb_override is None else mech_pb_override) if use_mech and eff_mech is not None else 0,
        mech_max_pb=int(eff_mech["max_pb"]) if use_mech and eff_mech is not None else 0,
        mech_str=int(eff_mech["str"]) if use_mech and eff_mech is not None else 0,
        mech_rea=int(eff_mech["rea"]) if use_mech and eff_mech is not None else 0,
        mech_weapon_key=wpn_k,
        mech_ammo=wpn_ammo_max if mech_ammo_override is None else mech_ammo_override,
        mech_max_ammo=wpn_ammo_max,
        mech_anti_emp=int(eff_mech["anti_emp"]) if use_mech and eff_mech is not None else 0,
        mech_hack_sl=int(eff_mech["hack_sl"]) if use_mech and eff_mech is not None else 0,
        mech_atk_bonus=int(eff_mech["atk_bonus"]) if use_mech and eff_mech is not None else 0,
        mech_init_bonus=int(eff_mech["init_bonus"]) if use_mech and eff_mech is not None else 0,
        drone_kind=drone_kind,
        drone_name=drone_it.name if drone_it is not None else "",
        drone_hp=drone_max_hp if drone_hp_override is None else drone_hp_override,
        drone_max_hp=drone_max_hp,
        drone_charges=drone_ch if drone_charges_override is None else drone_charges_override,
    )


@dataclass
class EncounterState:
    encounter_id: str
    owner_id: int
    difficulty: str
    party_size: int
    faction: str
    resolved_faction: str
    composition: str
    enemies: list[EncounterEnemy]
    selected_idx: int
    combat_log: list[str]
    loot_dropped: bool
    loot_drop_id: str = ""
    status: str = "lobby"  # lobby | active | victory | finished
    participants: list[EncounterParticipant] = None  # type: ignore[assignment]
    turn_order: list[str] = None  # type: ignore[assignment]
    turn_pos: int = 0
    selected_weapon_idx: int = 0
    adjust_target: str = ""
    view_mode: str = "main"  # main | add_enemy | pouch | hack
    add_faction: str = "mercs"
    round_num: int = 1
    enemies_customized: bool = False
    applied_mech_bonus: float = 0.0

    def __post_init__(self) -> None:
        if self.participants is None:
            self.participants = []
        if self.turn_order is None:
            self.turn_order = []


def parse_encounter_query(raw: str) -> tuple[str, int, str, str]:
    """Parse quick encounter arguments like 'тяж 2 рейдеры босс'.

    Returns (difficulty, party_size, faction, composition).
    """
    difficulty = "medium"
    party_size = 1
    faction = "random"
    composition = "auto"

    tokens = [t.strip().lower() for t in re.split(r"[\s,]+", raw.strip()) if t.strip()]
    for tok in tokens:
        if tok.isdigit():
            party_size = max(1, min(6, int(tok)))
            continue
        if tok.startswith(("лег", "лёг", "easy", "ez")):
            difficulty = "easy"
        elif tok.startswith(("сред", "норм", "med", "mid")):
            difficulty = "medium"
        elif tok.startswith(("тяж", "слож", "hard")):
            difficulty = "hard"
        elif tok.startswith(("смерт", "ад", "dead")):
            difficulty = "deadly"
        elif tok.startswith(("чвк", "наем", "наём", "спец", "merc")):
            faction = "mercs"
        elif tok.startswith(("клон", "виши", "clone", "vichy")):
            faction = "clones"
        elif tok.startswith(("мех", "mech")):
            faction = "mechs"
        elif tok.startswith(("дрон", "робот", "охран", "drone")):
            faction = "drones"
        elif tok.startswith(("смеш", "микс", "mix")):
            faction = "mixed"
        elif tok.startswith(("босс+охра", "свита", "boss_guards")):
            composition = "boss_guards"
        elif tok.startswith(("соло", "один", "босс", "solo", "boss")):
            composition = "solo"
        elif tok.startswith(("отряд", "груп", "squad")):
            composition = "squad"
        elif tok.startswith(("стая", "толп", "орд", "horde")):
            composition = "horde"

    return difficulty, party_size, faction, composition


def _pick_faction_pool(faction: str, rng: random.Random) -> tuple[str, list[EnemyTemplate]]:
    if faction == "random":
        chosen = rng.choice(["mercs", "drones", "mechs", "clones"])
        return _pick_faction_pool(chosen, rng)
    if faction == "mixed":
        # Vichy Clones never appear in mixed encounters
        return "mixed", [t for t in ENEMY_TEMPLATES if t.faction != "clones"]
    if faction == "drones":
        return "drones", [
            t
            for t in ENEMY_TEMPLATES
            if t.faction == "drones" or (t.faction == "mechs" and t.role == "boss")
        ]
    if faction == "mechs":
        return "mechs", [
            t
            for t in ENEMY_TEMPLATES
            if t.faction == "mechs" or (t.faction == "drones" and t.role in ("minion", "elite"))
        ]
    pool = [t for t in ENEMY_TEMPLATES if t.faction == faction]
    if not pool:
        return "mercs", [t for t in ENEMY_TEMPLATES if t.faction == "mercs"]
    return faction, pool


def _instantiate_enemy(
    tmpl: EnemyTemplate,
    idx: int,
    hp_scale: float,
    rng: random.Random,
) -> EncounterEnemy:
    if tmpl.faction == "clones":
        # All Vichy Clones have identical stats under one template
        scaled_hp = tmpl.hp_base
    else:
        variance = rng.choice([-1, 0, 0, 1])
        scaled_hp = max(4, round(tmpl.hp_base * hp_scale) + variance)
    return EncounterEnemy(
        idx=idx,
        name=tmpl.name,
        role=tmpl.role,
        hp=scaled_hp,
        max_hp=scaled_hp,
        armor_kz=tmpl.armor_kz,
        armor_durability=tmpl.armor_kz * 3,
        max_armor_durability=tmpl.armor_kz * 3,
        reaction=tmpl.reaction,
        attack_bonus=tmpl.attack_bonus,
        damage_expr=tmpl.damage_expr,
        trait=tmpl.trait,
        position=_default_enemy_position(tmpl),
        ram=4 if tmpl.key == "merc_ew" else 0,
        max_ram=4 if tmpl.key == "merc_ew" else 0,
    )


def generate_encounter(
    difficulty: str = "medium",
    party_size: int = 1,
    faction: str = "random",
    composition: str = "auto",
    rng: random.Random | None = None,
    mech_budget_bonus: float = 0.0,
) -> tuple[str, list[EncounterEnemy]]:
    """Generate a balanced list of enemies for the requested parameters."""
    r = rng or _ENC_RNG
    diff = difficulty if difficulty in DIFFICULTIES else "medium"
    p_size = max(1, min(6, int(party_size)))
    comp = composition if composition in COMPOSITIONS else "auto"

    _, _, diff_mult, _ = DIFFICULTIES[diff]
    # Sub-linear scaling for larger parties so groups stay punchy without turning into 20-enemy slog
    budget = max(0.6, diff_mult * (1.0 + 0.85 * (p_size - 1)) + max(0.0, float(mech_budget_bonus)))

    resolved_faction, pool = _pick_faction_pool(faction, r)
    minions = [t for t in pool if t.role == "minion"] or pool
    regulars = [t for t in pool if t.role == "regular"] or pool
    elites = [t for t in pool if t.role == "elite"] or regulars
    bosses = [t for t in pool if t.role == "boss"] or elites

    if comp == "auto":
        if budget < 1.25:
            comp = r.choice(["solo", "squad"])
        elif budget < 1.85:
            comp = r.choice(["squad", "horde"])
        elif diff == "deadly":
            comp = r.choice(["boss_guards", "squad"]) if p_size >= 2 else r.choice(["boss_guards", "solo", "squad"])
        elif diff == "easy":
            comp = r.choice(["squad", "horde"]) if p_size > 1 else r.choice(["solo", "squad"])
        else:
            comp = r.choice(["squad", "horde", "boss_guards"])

    chosen_templates: list[EnemyTemplate] = []
    hp_scale = 1.0

    if comp == "solo":
        if budget >= 1.9:
            boss_pool = bosses
        elif budget >= 1.4:
            boss_pool = elites + regulars
        else:
            boss_pool = [t for t in (minions + regulars) if t.power_cost <= budget + 0.2] or minions
        boss = r.choice(boss_pool)
        chosen_templates.append(boss)
        hp_scale = max(0.65, min(2.5, budget / max(0.5, boss.power_cost)))
    elif comp == "boss_guards":
        if budget >= 1.9:
            b_pool = bosses
        elif budget >= 1.35:
            b_pool = elites
        else:
            b_pool = regulars
        boss = r.choice([t for t in b_pool if t.power_cost <= budget * 1.15] or b_pool)
        chosen_templates.append(boss)
        remaining = budget - boss.power_cost
        guard_pool = minions + regulars + (elites if budget >= 3.0 else [])
        while remaining >= 0.45 and len(chosen_templates) < 6:
            slots_left = 6 - len(chosen_templates)
            avg_need = remaining / max(1, slots_left)
            cand_g = (elites + regulars) if (avg_need >= 1.25 and elites) else guard_pool
            affordable = [g for g in cand_g if g.power_cost <= remaining + 0.12]
            if not affordable:
                affordable = [g for g in guard_pool if g.power_cost <= remaining + 0.15]
            if not affordable:
                break
            pick = max(affordable, key=lambda x: x.power_cost) if (slots_left == 1 and remaining >= 1.1) else r.choice(affordable)
            chosen_templates.append(pick)
            remaining -= pick.power_cost
    elif comp == "horde":
        horde_pool = minions + [t for t in regulars if t.power_cost <= 1.05]
        remaining = budget
        while remaining >= 0.45 and len(chosen_templates) < 6:
            affordable = [t for t in (horde_pool or pool) if t.power_cost <= remaining + 0.10]
            if not affordable:
                break
            pick = r.choice(affordable)
            chosen_templates.append(pick)
            remaining -= pick.power_cost
        min_horde = 2 if budget < 1.3 else 3
        while len(chosen_templates) < min_horde and remaining >= 0.35:
            m_pick = r.choice(minions)
            chosen_templates.append(m_pick)
            remaining -= m_pick.power_cost
        if not chosen_templates:
            chosen_templates.append(r.choice(minions))
    else:  # squad
        if p_size == 1 and budget < 1.15:
            target_count = 1
        elif budget >= 4.5:
            target_count = 6
        else:
            target_count = max(2, min(6, 1 + p_size))
        remaining = budget
        while len(chosen_templates) < target_count and len(chosen_templates) < 6:
            slots_left = min(target_count, 6) - len(chosen_templates)
            avg_need = remaining / max(1, slots_left)
            if avg_need >= 1.4:
                cand_pool = elites + regulars
            elif avg_need >= 0.95:
                cand_pool = regulars + elites + minions
            else:
                cand_pool = minions + regulars
            affordable = [t for t in cand_pool if t.power_cost <= remaining + 0.10]
            if not affordable:
                affordable = [t for t in (minions + regulars + elites) if t.power_cost <= remaining + 0.15]
            if not affordable:
                if not chosen_templates:
                    chosen_templates.append(r.choice(minions))
                break
            pick = max(affordable, key=lambda x: x.power_cost) if (slots_left == 1 and remaining >= 1.1) else r.choice(affordable)
            chosen_templates.append(pick)
            remaining -= pick.power_cost
            if remaining < 0.35 and len(chosen_templates) >= 1:
                break
        while len(chosen_templates) < 6 and remaining >= 0.55:
            affordable = [t for t in (elites + regulars + minions) if t.power_cost <= remaining + 0.12]
            if not affordable:
                break
            pick = max(affordable, key=lambda x: x.power_cost) if len(chosen_templates) == 5 else r.choice(affordable)
            chosen_templates.append(pick)
            remaining -= pick.power_cost

    total_cost = sum(t.power_cost for t in chosen_templates)
    if total_cost > 0 and comp != "solo" and (total_cost < budget * 0.88 or total_cost > budget * 1.12):
        hp_scale = max(0.65, min(2.5, budget / total_cost))

    # Number duplicate enemy names cleanly (#1, #2, ...)
    counts: dict[str, int] = {}
    for tmpl in chosen_templates:
        counts[tmpl.name] = counts.get(tmpl.name, 0) + 1
    seen: dict[str, int] = {}

    enemies: list[EncounterEnemy] = []
    for idx, tmpl in enumerate(chosen_templates):
        enemy = _instantiate_enemy(tmpl, idx, hp_scale, r)
        if counts[tmpl.name] > 1:
            seen[tmpl.name] = seen.get(tmpl.name, 0) + 1
            enemy.name = f"{tmpl.name} #{seen[tmpl.name]}"
        enemies.append(enemy)

    return resolved_faction, enemies


def render_constructor_message(
    difficulty: str = "medium",
    party_size: int = 1,
    faction: str = "random",
    composition: str = "auto",
) -> tuple[str, list[list[tuple[str, str]]]]:
    """Render the 2-click encounter builder message and inline keyboard."""
    d_icon, d_name, _, _ = DIFFICULTIES.get(difficulty, DIFFICULTIES["medium"])
    f_icon, f_name = FACTIONS.get(faction, FACTIONS["random"])
    c_icon, c_name = COMPOSITIONS.get(composition, COMPOSITIONS["auto"])

    text = (
        "⚔️ <b>Конструктор боевого столкновения</b>\n\n"
        f"• Сложность: {d_icon} <b>{d_name}</b>\n"
        f"• Игроков в отряде: 👥 <b>{party_size}</b>\n"
        f"• Противники: {f_icon} <b>{f_name}</b>\n"
        f"• Формат отряда: {c_icon} <b>{c_name}</b>\n\n"
        "<i>Нажмите параметры ниже и запустите генерацию в этом же сообщении.</i>"
    )

    def _cfg_cb(d: str, p: int, f: str, c: str) -> str:
        return f"{ENC_CB_PREFIX}cfg:{d}:{p}:{f}:{c}"

    diff_row = [
        (f"{'✅ ' if k == difficulty else ''}{v[0]} {v[1]}", _cfg_cb(k, party_size, faction, composition))
        for k, v in DIFFICULTIES.items()
    ]
    party_row = [
        (f"{'✅ ' if p == party_size else ''}{p} иг.", _cfg_cb(difficulty, p, faction, composition))
        for p in (1, 2, 3, 4)
    ]
    faction_row_1 = [
        (f"{'✅ ' if k == faction else ''}{v[0]} {v[1]}", _cfg_cb(difficulty, party_size, k, composition))
        for k, v in list(FACTIONS.items())[:3]
    ]
    faction_row_2 = [
        (f"{'✅ ' if k == faction else ''}{v[0]} {v[1]}", _cfg_cb(difficulty, party_size, k, composition))
        for k, v in list(FACTIONS.items())[3:]
    ]
    comp_row_1 = [
        (f"{'✅ ' if k == composition else ''}{v[0]} {v[1]}", _cfg_cb(difficulty, party_size, faction, k))
        for k, v in list(COMPOSITIONS.items())[:3]
    ]
    comp_row_2 = [
        (f"{'✅ ' if k == composition else ''}{v[0]} {v[1]}", _cfg_cb(difficulty, party_size, faction, k))
        for k, v in list(COMPOSITIONS.items())[3:]
    ]
    go_row = [
        ("⚔️ Сгенерировать бой", f"{ENC_CB_PREFIX}go:{difficulty}:{party_size}:{faction}:{composition}"),
    ]

    return text, [diff_row, party_row, faction_row_1, faction_row_2, comp_row_1, comp_row_2, go_row]


def _token_is_alive(state: EncounterState, token: str) -> bool:
    if token.startswith("p:") and token[2:].lstrip("-").isdigit():
        uid = int(token[2:])
        for p in state.participants:
            if p.user_id == uid:
                return p.is_alive
        return False
    if token.startswith("e:") and token[2:].isdigit():
        idx = int(token[2:])
        if 0 <= idx < len(state.enemies):
            return state.enemies[idx].is_alive
    return False


def _current_turn_token(state: EncounterState) -> str:
    if not state.turn_order:
        return ""
    pos = state.turn_pos % len(state.turn_order)
    tok = state.turn_order[pos]
    if _token_is_alive(state, tok):
        return tok
    for offset in range(1, len(state.turn_order)):
        cand = state.turn_order[(pos + offset) % len(state.turn_order)]
        if _token_is_alive(state, cand):
            return cand
    return ""


def _apply_bleed_updates(
    char_store: CharacterStore | None, updates: list[tuple[int, int, int]]
) -> None:
    if char_store is None or not updates:
        return
    for uid, cid, new_hp in updates:
        char_store.update_field(uid, cid, "hp", new_hp)


def _advance_turn_and_check_victory(state: EncounterState) -> list[tuple[int, int, int]]:
    bleed_updates: list[tuple[int, int, int]] = []
    if not any(e.is_alive for e in state.enemies):
        state.status = "victory"
        state.view_mode = "main"
        state.combat_log.append("🏆 <b>Все враги повержены! Нажмите «🏁 Завершить бой».</b>")
        return bleed_updates
    if state.participants and all(not p.is_alive for p in state.participants):
        state.status = "defeat"
        state.view_mode = "main"
        state.combat_log.append("💀 <b>Все бойцы пали! Поражение.</b>")
        return bleed_updates
    if not state.turn_order:
        return bleed_updates
    n = len(state.turn_order)
    start = state.turn_pos % n
    for offset in range(1, n + 1):
        cand_pos = (start + offset) % n
        if _token_is_alive(state, state.turn_order[cand_pos]):
            if cand_pos <= start:
                state.round_num += 1
                state.combat_log.append(f"═══ 🔔 <b>Раунд {state.round_num}</b> ═══")
                dead_ids = {pp.user_id for pp in state.participants if not pp.is_alive}
                if dead_ids:
                    for en in state.enemies:
                        if en.ping_vuln_owner_id in dead_ids and en.ping_vuln_cycles > 0:
                            en.ping_vuln_cycles -= 1
                            if en.ping_vuln_cycles <= 0:
                                en.ping_vuln_owner_id = None
            state.turn_pos = cand_pos
            new_tok = state.turn_order[cand_pos]
            if new_tok.startswith("p:"):
                np = _find_participant(state, int(new_tok[2:]))
                if np is not None:
                    for en in state.enemies:
                        if en.ping_vuln_owner_id == np.user_id and en.ping_vuln_cycles > 0:
                            en.ping_vuln_cycles -= 1
                            if en.ping_vuln_cycles <= 0:
                                en.ping_vuln_owner_id = None
                    np.in_cover = False
                    if np.knocked_down:
                        np.knocked_down = False
                        np.moved_this_turn = True
                        state.combat_log.append(
                            f"🧍 <b>{html.escape(np.name)}</b> поднимается на ноги (потрачено бесплатное перемещение)."
                        )
                    else:
                        np.moved_this_turn = False
                    inj = get_injury_debuffs(np.injuries)
                    if inj.bleed_per_turn > 0 and np.hp > 1:
                        bleed = min(inj.bleed_per_turn, np.hp - 1)
                        np.hp -= bleed
                        bleed_updates.append((np.user_id, np.char_id, np.hp))
                        state.combat_log.append(
                            f"🩸 <b>{html.escape(np.name)}</b> теряет <b>{bleed} HP</b> из-за тяжёлой травмы "
                            f"(осталось {np.hp}/{np.max_hp})."
                        )
                    if np.drone_kind == "med" and np.drone_hp > 0 and np.drone_charges > 0:
                        if np.suppressed:
                            np.drone_charges -= 1
                            np.suppressed = False
                            state.combat_log.append(
                                f"🛸 <b>{html.escape(np.drone_name)}</b> снимает Подавление с {html.escape(np.name)} до начала хода (ост. {np.drone_charges})."
                            )
                        elif np.hp < np.max_hp and not (np.in_mech and np.mech_hp > 0):
                            np.drone_charges -= 1
                            old_hp = np.hp
                            np.hp = min(np.max_hp, np.hp + 3)
                            bleed_updates.append((np.user_id, np.char_id, np.hp))
                            state.combat_log.append(
                                f"🛸 <b>{html.escape(np.drone_name)}</b> лечит {html.escape(np.name)} до начала хода (+{np.hp - old_hp} HP, ост. {np.drone_charges})."
                            )
            break
    if not any(e.is_alive for e in state.enemies if e.idx == state.selected_idx):
        alive_e = [e.idx for e in state.enemies if e.is_alive]
        if alive_e:
            state.selected_idx = alive_e[0]
    return bleed_updates


def _format_enemy_armor_str(e: EncounterEnemy) -> str:
    if e.armor_kz <= 0:
        return "🛡 КЗ <b>0</b>"
    if e.armor_durability <= 0:
        return "🛡 КЗ <b>0</b> (💥 сломана)"
    return f"🛡 КЗ <b>{e.effective_kz}</b> (ПБ {e.armor_durability}/{e.max_armor_durability})"


def _format_part_armor_str(p: EncounterParticipant) -> str:
    if p.armor_kz <= 0:
        body_s = "🛡 КЗ <b>0</b>"
    elif p.armor_dur <= 0 and p.max_armor_dur > 0:
        body_s = "🛡 КЗ <b>0</b> (💥 сломана)"
    elif p.max_armor_dur > 0:
        body_s = f"🛡 КЗ <b>{p.effective_kz}</b> (ПБ {p.armor_dur}/{p.max_armor_dur})"
    else:
        body_s = f"🛡 КЗ <b>{p.armor_kz}</b>"

    if p.helmet_kz <= 0:
        return body_s
    eff_h = effective_armor_kz(p.helmet_kz, p.helmet_dur, p.max_helmet_dur)
    hlm_s = (
        f"🪖 КЗ <b>{eff_h}</b> ({p.helmet_dur}/{p.max_helmet_dur})"
        if p.helmet_dur > 0 or p.max_helmet_dur <= 0
        else "🪖 КЗ <b>0</b> (💥)"
    )
    return f"{body_s} | {hlm_s}"


def _find_participant(state: EncounterState, user_id: int) -> EncounterParticipant | None:
    for p in state.participants:
        if p.user_id == user_id:
            return p
    return None


def _render_unit_lines(state: EncounterState, active_tok: str) -> list[str]:
    lines: list[str] = []
    if state.participants:
        lines.append("🧑 <b>Участники (игроки):</b>")
        for p in state.participants:
            tok = f"p:{p.user_id}"
            turn_m = "▶️ " if state.status == "active" and tok == active_tok else ""
            adj_m = "🔧 " if state.status == "active" and state.adjust_target == tok else ""
            status_i = "💀" if not p.is_alive else ("🩸" if p.hp * 2 <= p.max_hp else "✅")
            hp_s = f"<s>{p.hp}/{p.max_hp}</s>" if not p.is_alive else f"<b>{p.hp}/{p.max_hp}</b>"
            inj = get_injury_debuffs(p.injuries)
            cov_bonus = max(0, 2 + inj.cover_bonus_pen)
            init_s = f" | ⚡ {p.initiative}" if p.initiative is not None else ""
            buff_s = f" | 💉 +{p.attack_buff} атк" if p.attack_buff else ""
            sup_s = " | ⚠️ Подавл." if p.suppressed else ""
            cov_s = f" | 🧱 Укрытие (+{cov_bonus})" if p.in_cover else ""
            kd_s = " | 🦶 Сбит" if p.knocked_down else ""
            jam_s = " | 💥 Клин" if p.jammed_weapons else ""
            ram_s = f" | 🧠 RAM {p.ram}/{p.max_ram}" if p.max_ram > 0 else ""
            mech_s = (
                f" | 🤖 {html.escape(p.mech_name)} ({p.mech_hp}/{p.mech_max_hp}HP, КЗ{effective_armor_kz(p.mech_kz, p.mech_pb, p.mech_max_pb)}, ПБ{p.mech_pb})"
                if p.in_mech and p.mech_hp > 0
                else ""
            )
            drone_s = (
                f" | 🛸 {html.escape(p.drone_name[:12])} ({p.drone_hp}HP, {p.drone_charges}зар.)"
                if p.drone_hp > 0
                else ""
            )
            eff_max_e = max(5, p.max_energy - inj.max_energy_pen)
            en_lbl, en_atk_p, en_eva_p, _ = get_energy_debuffs(min(p.energy, eff_max_e), eff_max_e)
            en_s = f" | 🥴 {en_lbl} ({en_atk_p} атк, {en_eva_p} укл)" if en_lbl else ""
            eff_parts = [
                f"{val:+d} {lbl}"
                for val, lbl in ((p.effect_atk, "атк"), (p.effect_eva, "укл"), (p.effect_init, "иниц"))
                if val
            ]
            eff_s = f" | 🧪 {', '.join(eff_parts)}" if eff_parts else ""
            inj_s = f" | 🩺 {html.escape(format_injuries_compact(p.injuries))}" if p.injuries else ""
            pos_ic, pos_lbl = FRONTLINE_META.get(p.position, ("🎯", "Центр"))
            lines.append(
                f"{turn_m}{adj_m}{status_i} <b>{html.escape(p.name)}</b> [{pos_ic}{pos_lbl}] — ❤️ {hp_s} HP | "
                f"{_format_part_armor_str(p)} | 🎯 Укл <b>{p.evasion}</b>{init_s}{mech_s}{ram_s}{drone_s}{buff_s}{sup_s}{cov_s}{kd_s}{jam_s}{en_s}{eff_s}{inj_s}"
            )
        lines.append("")

    lines.append("👾 <b>Противники:</b>")
    for e in state.enemies:
        tok = f"e:{e.idx}"
        turn_m = "▶️ " if state.status == "active" and tok == active_tok else ""
        tgt_m = "👉 " if e.idx == state.selected_idx and e.is_alive else ""
        adj_m = "🔧 " if state.status == "active" and state.adjust_target == tok else ""
        if not e.is_alive:
            status_icon = "💀"
            hp_str = f"<s>{e.hp}/{e.max_hp} HP</s> (Убит)"
        elif e.hp <= max(1, e.max_hp // 2):
            status_icon = "🩸"
            hp_str = f"<b>{e.hp}/{e.max_hp}</b> HP"
        else:
            status_icon = "✅"
            hp_str = f"<b>{e.hp}/{e.max_hp}</b> HP"

        init_str = f" | ⚡ {e.initiative}" if e.initiative is not None else ""
        sup_str = " | ⚠️ Подавл." if e.suppressed else ""
        epos_ic, epos_lbl = FRONTLINE_META.get(e.position, ("🎯", "Центр"))
        lines.append(
            f"{turn_m}{tgt_m}{adj_m}{status_icon} <b>{html.escape(e.name)}</b> [{epos_ic}{epos_lbl}] — ❤️ {hp_str} | "
            f"{_format_enemy_armor_str(e)} | 🎯 Укл <b>{e.evasion}</b>{init_str}{sup_str}"
        )
        lines.append(
            f"    🎯 <code>{e.attack_expr}</code> | 🩸 <code>{html.escape(e.damage_expr)}</code>"
            + (f" — <i>{html.escape(e.trait)}</i>" if e.trait else "")
        )
    return lines


def _render_lobby_view(state: EncounterState) -> tuple[str, list[list[tuple[str, str]]]]:
    d_icon, d_name, _, _ = DIFFICULTIES.get(state.difficulty, DIFFICULTIES["medium"])
    f_icon, f_name = FACTIONS.get(state.resolved_faction, FACTIONS["random"])

    lines = [
        f"⚔️ <b>Подготовка боя</b> — {d_icon} <b>{d_name}</b> ({f_icon} {f_name})",
        f"👥 Отряд: <b>{state.party_size}</b>  |  Врагов: <b>{len(state.enemies)}</b>  |  Игроков в бою: <b>{len(state.participants)}</b>",
        "",
    ]

    if state.view_mode == "add_enemy":
        lines.append("➕ <b>Ручное добавление врага:</b> выберите фракцию и шаблон ниже.")
        rows: list[list[tuple[str, str]]] = [
            [
                (
                    f"{'✅ ' if state.add_faction == fk else ''}{FACTIONS[fk][0]} {FACTIONS[fk][1]}",
                    f"{ENC_CB_PREFIX}addf:{state.encounter_id}:{fk}",
                )
                for fk in ("mercs", "drones")
            ],
            [
                (
                    f"{'✅ ' if state.add_faction == fk else ''}{FACTIONS[fk][0]} {FACTIONS[fk][1]}",
                    f"{ENC_CB_PREFIX}addf:{state.encounter_id}:{fk}",
                )
                for fk in ("mechs", "clones")
            ],
        ]
        tmpls = [t for t in ENEMY_TEMPLATES if t.faction == state.add_faction]
        for i in range(0, len(tmpls), 2):
            pair = tmpls[i : i + 2]
            rows.append(
                [
                    (
                        f"➕ {t.name} ({t.hp_base}HP, КЗ{t.armor_kz})",
                        f"{ENC_CB_PREFIX}adde:{state.encounter_id}:{t.key}",
                    )
                    for t in pair
                ]
            )
        rows.append([("⬅️ Назад в лобби", f"{ENC_CB_PREFIX}view:{state.encounter_id}")])
        return "\n".join(lines), rows

    lines.extend(_render_unit_lines(state, active_tok=""))
    if state.combat_log:
        lines.append("")
        lines.append("📜 <b>Журнал:</b>")
        for entry in state.combat_log[-3:]:
            lines.append(f"• {entry}")

    join_label = (
        f"🙋 Войти / Выйти ({len(state.participants)})"
        if state.participants
        else "➕ Присоединиться к бою"
    )
    rows = [
        [
            ("➕ Добавить врага", f"{ENC_CB_PREFIX}addmenu:{state.encounter_id}"),
            ("➖ Убрать врага", f"{ENC_CB_PREFIX}reme:{state.encounter_id}"),
        ],
        [
            ("🔄 Перебросить", f"{ENC_CB_PREFIX}reroll:{state.encounter_id}"),
            ("⚙ Настройки", f"{ENC_CB_PREFIX}back:{state.encounter_id}"),
        ],
        [
            (join_label, f"{ENC_CB_PREFIX}join:{state.encounter_id}"),
            ("🤖 В мехе", f"{ENC_CB_PREFIX}joinmech:{state.encounter_id}"),
        ],
        [
            ("⚔️ Начать бой", f"{ENC_CB_PREFIX}start:{state.encounter_id}"),
        ],
    ]
    return "\n".join(lines), rows


def _render_hack_view(
    state: EncounterState, char_store: CharacterStore | None
) -> tuple[str, list[list[tuple[str, str]]]]:
    active_tok = _current_turn_token(state)
    uid = int(active_tok[2:]) if active_tok.startswith("p:") else 0
    p = _find_participant(state, uid)
    sel_e = state.enemies[state.selected_idx] if 0 <= state.selected_idx < len(state.enemies) else None
    dist = get_combat_distance(p.position, sel_e.position) if (p and sel_e) else 2
    lines = [
        f"📡 <b>Кибердека и скрипты</b> — {html.escape(p.name) if p else 'Хакер'}",
        f"🧠 RAM: <b>{p.ram if p else 0}/{p.max_ram if p else 0}</b> | 🎯 Цель: <b>{html.escape(sel_e.name) if sel_e else '—'}</b> (📏 {get_distance_label(dist)})",
        "",
    ]
    rows: list[list[tuple[str, str]]] = []
    if p is not None:
        for skey, (stitle, rcost, dmin, dmax, _, _, sdesc) in HACK_SCRIPTS.items():
            lines.append(f"• <b>{stitle}</b> (<code>{rcost} RAM</code>, <code>d{dmin}..d{dmax}</code>): {sdesc}")
            if p.ram >= rcost and dmin <= dist <= dmax:
                rows.append([(f"{stitle} (-{rcost} RAM)", f"{ENC_CB_PREFIX}hack:{state.encounter_id}:{skey}")])
        if not p.deck_reloaded and p.ram < p.max_ram:
            rows.append([("🔄 Перезагрузка деки (+2–3 RAM, 1 раз/бой)", f"{ENC_CB_PREFIX}deckrel:{state.encounter_id}")])
    rows.append([("⬅️ Назад к бою", f"{ENC_CB_PREFIX}view:{state.encounter_id}")])
    return "\n".join(lines), rows


def _render_pouch_view(
    state: EncounterState, char_store: CharacterStore | None
) -> tuple[str, list[list[tuple[str, str]]]]:
    active_tok = _current_turn_token(state)
    uid = int(active_tok[2:]) if active_tok.startswith("p:") else 0
    p = _find_participant(state, uid)
    char = char_store.get_character(uid, p.char_id) if (char_store is not None and p is not None) else None

    lines = [
        f"🎒 <b>Подсумки (Разгрузка)</b> — {html.escape(p.name) if p else 'Игрок'}",
        "<i>Использование предмета из подсумка тратит ход.</i>",
        "",
    ]
    rows: list[list[tuple[str, str]]] = []
    if char is not None:
        rigs = [(i, it) for i, it in enumerate(char.equipment_items) if it.rig_slots > 0]
        if not rigs:
            lines.append("⚠️ На персонаже нет надетой разгрузки.")
        for r_idx, rig in rigs:
            lines.append(f"🦺 <b>{html.escape(rig.name)}</b>:")
            for s_idx in range(rig.rig_slots):
                raw_s = rig.rig_items[s_idx] if s_idx < len(rig.rig_items) else None
                if raw_s is None:
                    lines.append(f"  {s_idx + 1}. <i>[Пусто]</i>")
                else:
                    s_it = InventoryItem.from_dict(raw_s)
                    extra = f" ({s_it.ammo}/{s_it.max_ammo})" if s_it.max_ammo > 0 else ""
                    lines.append(f"  {s_idx + 1}. <b>{html.escape(s_it.name)}</b>{extra}")
                    rows.append(
                        [
                            (
                                f"⚡ Использовать: {s_it.name[:18]}{extra}",
                                f"{ENC_CB_PREFIX}usep:{state.encounter_id}:{r_idx}:{s_idx}",
                            )
                        ]
                    )
    else:
        lines.append("⚠️ Не удалось загрузить данные персонажа.")

    rows.append([("⬅️ Назад к бою", f"{ENC_CB_PREFIX}view:{state.encounter_id}")])
    return "\n".join(lines), rows


def _render_active_view(
    state: EncounterState, char_store: CharacterStore | None
) -> tuple[str, list[list[tuple[str, str]]]]:
    if state.view_mode == "pouch":
        return _render_pouch_view(state, char_store)
    if state.view_mode == "hack":
        return _render_hack_view(state, char_store)

    d_icon, d_name, _, _ = DIFFICULTIES.get(state.difficulty, DIFFICULTIES["medium"])
    f_icon, f_name = FACTIONS.get(state.resolved_faction, FACTIONS["random"])
    active_tok = _current_turn_token(state)

    turn_who = "Ожидание"
    if active_tok.startswith("p:"):
        ap = _find_participant(state, int(active_tok[2:]))
        if ap:
            turn_who = f"🧑 {html.escape(ap.name)}"
    elif active_tok.startswith("e:"):
        ei = int(active_tok[2:])
        if 0 <= ei < len(state.enemies):
            turn_who = f"👾 {html.escape(state.enemies[ei].name)}"

    order_bits: list[str] = []
    for tok in state.turn_order:
        if not _token_is_alive(state, tok):
            continue
        if tok.startswith("p:"):
            pp = _find_participant(state, int(tok[2:]))
            lbl = html.escape(pp.name[:10]) if pp else "Игрок"
        else:
            ei = int(tok[2:])
            lbl = html.escape(state.enemies[ei].name[:10]) if 0 <= ei < len(state.enemies) else "Враг"
        order_bits.append(f"<b>[{lbl}]</b>" if tok == active_tok else lbl)

    lines = [
        f"⚔️ <b>Бой идёт! • 🔔 Раунд {state.round_num}</b> — {d_icon} <b>{d_name}</b> ({f_icon} {f_name})",
        f"▶️ <b>Сейчас ходит:</b> {turn_who}",
    ]
    if order_bits:
        lines.append("📋 <i>Очередь:</i> " + " → ".join(order_bits))
    lines.append("")
    lines.extend(_render_unit_lines(state, active_tok=active_tok))

    if state.combat_log:
        lines.append("")
        lines.append("📜 <b>Журнал раундов:</b>")
        for entry in state.combat_log[-8:]:
            if entry.startswith("═══"):
                lines.append(entry)
            else:
                lines.append(f"• {entry}")

    rows: list[list[tuple[str, str]]] = []
    # Enemy target selectors
    sel_row: list[tuple[str, str]] = []
    for e in state.enemies:
        prefix = "👉 " if e.idx == state.selected_idx else ""
        icon = "💀" if not e.is_alive else "🎯"
        sel_row.append(
            (f"{prefix}{icon} {e.name[:14]} ({e.hp})", f"{ENC_CB_PREFIX}sel:{state.encounter_id}:{e.idx}")
        )
        if len(sel_row) >= 2:
            rows.append(sel_row)
            sel_row = []
    if sel_row:
        rows.append(sel_row)

    # Turn-specific controls
    if active_tok.startswith("p:"):
        uid = int(active_tok[2:])
        ap = _find_participant(state, uid)
        char = char_store.get_character(uid, ap.char_id) if (char_store and ap) else None
        weapons = _get_participant_weapons(char, ap)
        if len(weapons) > 1:
            w_row: list[tuple[str, str]] = []
            for w_pos, (_, wit) in enumerate(weapons[:3]):
                mark = "👉 " if w_pos == state.selected_weapon_idx else ""
                w_row.append((f"{mark}🔫 {wit.name[:12]}", f"{ENC_CB_PREFIX}wpn:{state.encounter_id}:{w_pos}"))
            rows.append(w_row)

        if weapons:
            w_pos = min(state.selected_weapon_idx, len(weapons) - 1)
            cur_eq_idx, cur_w = weapons[w_pos]
            is_jammed = ap is not None and cur_eq_idx in ap.jammed_weapons
            lines.append("")
            ammo_s = f" | 🔫 {cur_w.ammo}/{cur_w.max_ammo}" if cur_w.max_ammo > 0 else ""
            jam_warn = " — 💥 <b>ЗАКЛИНИЛО!</b>" if is_jammed else ""
            sel_e = state.enemies[state.selected_idx] if 0 <= state.selected_idx < len(state.enemies) else None
            dist_note = ""
            if ap is not None and sel_e is not None:
                d_val = get_combat_distance(ap.position, sel_e.position)
                d_mod = get_weapon_distance_mod(cur_w, d_val)
                d_mod_s = f" ({d_mod:+d})" if d_mod != 0 else ""
                dist_note = f" | 📏 {get_distance_label(d_val)}{d_mod_s}"
            lines.append(
                f"🔫 <b>Оружие хода:</b> {html.escape(cur_w.name)} "
                f"({format_weapon_accuracy_display(cur_w.attack_expr, ap.reaction if ap else 0)}, "
                f"🩸 <code>{html.escape(cur_w.damage_expr or '1d6')}</code>{ammo_s}{dist_note}){jam_warn}"
            )
            if is_jammed:
                rows.append([("🔧 Устранить клин", f"{ENC_CB_PREFIX}unjam:{state.encounter_id}")])
            elif cur_w.max_ammo > 0 and cur_w.ammo <= 0:
                lines.append("⚠️ <b>Магазин пуст — нужна 🔄 Перезарядка!</b>")
            else:
                ap_inj = get_injury_debuffs(ap.injuries) if ap is not None else get_injury_debuffs(None)
                mode_row: list[tuple[str, str]] = []
                eff_auto_cost = (
                    (cur_w.auto_cost if is_lmg_weapon(cur_w) else min(cur_w.auto_cost, 6))
                    if cur_w.max_ammo > 0
                    else cur_w.auto_cost
                )
                if cur_w.allow_single and (cur_w.max_ammo <= 0 or cur_w.ammo >= 1):
                    lbl = "🎯 Выстрел (-1)" if cur_w.max_ammo > 0 else "🎯 Удар"
                    mode_row.append((lbl, f"{ENC_CB_PREFIX}atk:{state.encounter_id}:single"))
                    if not ap_inj.block_aim_head and cur_w.max_ammo > 0 and not is_shotgun_weapon(cur_w):
                        mode_row.append(("💀 В голову (-1)", f"{ENC_CB_PREFIX}atk:{state.encounter_id}:head"))
                if cur_w.allow_burst and cur_w.max_ammo > 0 and cur_w.ammo >= cur_w.burst_cost:
                    mode_row.append((f"💥 Очередь (-{cur_w.burst_cost})", f"{ENC_CB_PREFIX}atk:{state.encounter_id}:burst"))
                if cur_w.allow_auto and cur_w.max_ammo > 0 and cur_w.ammo >= eff_auto_cost:
                    mode_row.append((f"🔥 Авто (-{eff_auto_cost})", f"{ENC_CB_PREFIX}atk:{state.encounter_id}:auto"))
                    sel_e = state.enemies[state.selected_idx] if 0 <= state.selected_idx < len(state.enemies) else None
                    if sel_e is not None and any(
                        e.is_alive and e.idx != sel_e.idx and e.position == sel_e.position
                        for e in state.enemies
                    ):
                        mode_row.append((f"🔥 Веер 2ц (-{eff_auto_cost})", f"{ENC_CB_PREFIX}atk:{state.encounter_id}:auto_split"))
                if mode_row:
                    rows.append(mode_row)
            aux_row: list[tuple[str, str]] = []
            if cur_w.max_ammo > 0:
                aux_row.append(("🔄 Перезарядка", f"{ENC_CB_PREFIX}rel:{state.encounter_id}"))
            if not (ap is not None and ap.in_mech and ap.mech_class == "light_mech"):
                aux_row.append(("🧱 Укрытие", f"{ENC_CB_PREFIX}cover:{state.encounter_id}"))
            if ap is not None and ap.max_ram > 0:
                aux_row.append((f"📡 Взлом ({ap.ram})", f"{ENC_CB_PREFIX}hackmenu:{state.encounter_id}"))
            aux_row.append(("🎒 Подсумки", f"{ENC_CB_PREFIX}pouch:{state.encounter_id}"))
            aux_row.append(("⏭ Пасс", f"{ENC_CB_PREFIX}skip:{state.encounter_id}"))
            rows.append(aux_row[:2])
            if len(aux_row) > 2:
                rows.append(aux_row[2:4])
            if len(aux_row) > 4:
                rows.append(aux_row[4:])
            if ap is not None and not ap.moved_this_turn:
                move_row: list[tuple[str, str]] = []
                if ap.position > 0:
                    move_row.append(("⬆️ Вперёд", f"{ENC_CB_PREFIX}move:{state.encounter_id}:-1"))
                if ap.position < 2:
                    move_row.append(("⬇️ Назад", f"{ENC_CB_PREFIX}move:{state.encounter_id}:+1"))
                if move_row:
                    rows.append(move_row)
        else:
            no_wpn_row1: list[tuple[str, str]] = [("🥊 Удар вручную (1d4)", f"{ENC_CB_PREFIX}atk:{state.encounter_id}:single")]
            if not (ap is not None and ap.in_mech and ap.mech_class == "light_mech"):
                no_wpn_row1.append(("🧱 Укрытие", f"{ENC_CB_PREFIX}cover:{state.encounter_id}"))
            rows.append(no_wpn_row1)
            no_wpn_row2: list[tuple[str, str]] = []
            if ap is not None and ap.max_ram > 0:
                no_wpn_row2.append((f"📡 Взлом ({ap.ram})", f"{ENC_CB_PREFIX}hackmenu:{state.encounter_id}"))
            no_wpn_row2.append(("🎒 Подсумки", f"{ENC_CB_PREFIX}pouch:{state.encounter_id}"))
            no_wpn_row2.append(("⏭ Пропустить", f"{ENC_CB_PREFIX}skip:{state.encounter_id}"))
            rows.append(no_wpn_row2)
            if ap is not None and not ap.moved_this_turn:
                move_row_nw: list[tuple[str, str]] = []
                if ap.position > 0:
                    move_row_nw.append(("⬆️ Вперёд", f"{ENC_CB_PREFIX}move:{state.encounter_id}:-1"))
                if ap.position < 2:
                    move_row_nw.append(("⬇️ Назад", f"{ENC_CB_PREFIX}move:{state.encounter_id}:+1"))
                if move_row_nw:
                    rows.append(move_row_nw)
    elif active_tok.startswith("e:"):
        ei = int(active_tok[2:])
        en_name = state.enemies[ei].name if 0 <= ei < len(state.enemies) else "Враг"
        if state.participants:
            rows.append([(f"🎲 Ход врага: {en_name[:18]}", f"{ENC_CB_PREFIX}eturn:{state.encounter_id}")])
        else:
            rows.append(
                [
                    ("🎯 Удар 3", f"{ENC_CB_PREFIX}hit:{state.encounter_id}:3"),
                    ("🎯 Удар 5", f"{ENC_CB_PREFIX}hit:{state.encounter_id}:5"),
                    ("🎯 Удар 8", f"{ENC_CB_PREFIX}hit:{state.encounter_id}:8"),
                    ("🎯 Удар 12", f"{ENC_CB_PREFIX}hit:{state.encounter_id}:12"),
                ]
            )
            rows.append([("🎲 Ход врагов", f"{ENC_CB_PREFIX}turn:{state.encounter_id}")])

    # Manual -1 / +1 HP and Armor adjustment row (does NOT advance turn)
    adj_tok = state.adjust_target or f"e:{state.selected_idx}"
    adj_name = "Цель"
    if adj_tok.startswith("p:") and adj_tok[2:].lstrip("-").isdigit():
        ap2 = _find_participant(state, int(adj_tok[2:]))
        if ap2:
            adj_name = ap2.name[:12]
    elif adj_tok.startswith("e:") and adj_tok[2:].isdigit():
        ei2 = int(adj_tok[2:])
        if 0 <= ei2 < len(state.enemies):
            adj_name = state.enemies[ei2].name[:12]

    adj_row: list[tuple[str, str]] = [
        ("❤️-1", f"{ENC_CB_PREFIX}adj:{state.encounter_id}:hp:-1"),
        ("❤️+1", f"{ENC_CB_PREFIX}adj:{state.encounter_id}:hp:+1"),
        ("🛡-1", f"{ENC_CB_PREFIX}adj:{state.encounter_id}:arm:-1"),
        ("🛡+1", f"{ENC_CB_PREFIX}adj:{state.encounter_id}:arm:+1"),
    ]
    if state.participants:
        adj_row.append((f"🔧 {adj_name}", f"{ENC_CB_PREFIX}adjsw:{state.encounter_id}"))
    rows.append(adj_row)
    return "\n".join(lines), rows


def _append_full_combat_log(
    lines: list[str],
    combat_log: list[str],
    header: str = "📜 <b>Хроника боя:</b>",
    max_chars: int = 3800,
) -> None:
    """Append the full combat log, trimming oldest entries only if needed for Telegram's 4096-char limit."""
    if not combat_log:
        return
    base_len = len("\n".join(lines))
    entries = [f"• {entry}" for entry in combat_log]
    full_block = ["", header, *entries]
    if base_len + 1 + len("\n".join(full_block)) <= max_chars:
        lines.extend(full_block)
        return

    kept: list[str] = []
    reserved = (
        base_len
        + len(f"\n\n{header}\n• <i>… (показаны последние {len(entries)} из {len(entries)} записей)</i>")
        + 20
    )
    running = reserved
    for item in reversed(entries):
        item_len = len(item) + 1
        if running + item_len > max_chars and kept:
            break
        kept.append(item)
        running += item_len
    kept.reverse()
    lines.append("")
    lines.append(header)
    if len(kept) < len(entries):
        lines.append(f"• <i>… (показаны последние {len(kept)} из {len(entries)} записей)</i>")
    lines.extend(kept)


def _render_victory_view(state: EncounterState) -> tuple[str, list[list[tuple[str, str]]]]:
    d_icon, d_name, _, _ = DIFFICULTIES.get(state.difficulty, DIFFICULTIES["medium"])
    f_icon, f_name = FACTIONS.get(state.resolved_faction, FACTIONS["random"])
    lines = [
        f"🏆 <b>Победа! Все враги повержены!</b> — {d_icon} <b>{d_name}</b> ({f_icon} {f_name})",
        "",
    ]
    lines.extend(_render_unit_lines(state, active_tok=""))
    _append_full_combat_log(lines, state.combat_log, header="📜 <b>Хроника боя:</b>")
    lines.append("")
    lines.append("Нажмите <b>🏁 Завершить бой</b>, чтобы открыть трофеи.")
    rows = [[("🏁 Завершить бой", f"{ENC_CB_PREFIX}finish:{state.encounter_id}")]]
    return "\n".join(lines), rows


def _render_finished_view(state: EncounterState) -> tuple[str, list[list[tuple[str, str]]]]:
    d_icon, d_name, _, _ = DIFFICULTIES.get(state.difficulty, DIFFICULTIES["medium"])
    f_icon, f_name = FACTIONS.get(state.resolved_faction, FACTIONS["random"])
    lines = [
        f"🏁 <b>Бой завершён</b> — {d_icon} <b>{d_name}</b> ({f_icon} {f_name})",
        "",
    ]
    lines.extend(_render_unit_lines(state, active_tok=""))
    _append_full_combat_log(lines, state.combat_log, header="📜 <b>Хроника боя:</b>")
    rows: list[list[tuple[str, str]]] = []
    if not state.loot_dropped:
        rows.append([("🎁 Трофеи", f"{ENC_CB_PREFIX}loot:{state.encounter_id}")])
    return "\n".join(lines), rows


def _render_defeat_view(state: EncounterState) -> tuple[str, list[list[tuple[str, str]]]]:
    d_icon, d_name, _, _ = DIFFICULTIES.get(state.difficulty, DIFFICULTIES["medium"])
    f_icon, f_name = FACTIONS.get(state.resolved_faction, FACTIONS["random"])
    lines = [
        f"💀 <b>Поражение! Все бойцы выведены из строя.</b> — {d_icon} <b>{d_name}</b> ({f_icon} {f_name})",
        "",
    ]
    lines.extend(_render_unit_lines(state, active_tok=""))
    _append_full_combat_log(lines, state.combat_log, header="📜 <b>Хроника боя:</b>")
    return "\n".join(lines), [[("🔄 Переиграть заново", f"{ENC_CB_PREFIX}reroll:{state.encounter_id}")]]


def render_encounter_message(
    state: EncounterState,
    char_store: CharacterStore | None = None,
) -> tuple[str, list[list[tuple[str, str]]]]:
    """Render encounter card HTML & buttons according to its current phase."""
    if not any(e.is_alive for e in state.enemies) and state.status == "active":
        state.status = "victory"
    if state.participants and all(not p.is_alive for p in state.participants) and state.status == "active":
        state.status = "defeat"
    if state.status == "lobby":
        return _render_lobby_view(state)
    if state.status == "victory":
        return _render_victory_view(state)
    if state.status == "defeat":
        return _render_defeat_view(state)
    if state.status == "finished":
        return _render_finished_view(state)
    return _render_active_view(state, char_store)


def _trigger_companion_drone(
    state: EncounterState,
    part: EncounterParticipant,
    char_store: CharacterStore | None,
    rng: random.Random | None = None,
) -> int:
    """Trigger equipped companion drone at end of owner's turn; returns kills."""
    if not part.is_alive or part.drone_hp <= 0 or part.drone_charges <= 0 or not part.drone_kind:
        return 0
    if part.drone_kind == "med":
        return 0  # Med-drone triggers at START of owner's turn to clear Suppression / heal before action
    r = rng or _ENC_RNG
    kills = 0

    alive_e = [e for e in state.enemies if e.is_alive]
    if not alive_e:
        return 0
    tgt = state.enemies[state.selected_idx] if (0 <= state.selected_idx < len(state.enemies) and state.enemies[state.selected_idx].is_alive) else alive_e[0]
    if part.drone_kind == "scout":
        if part.attack_buff > 0:
            return 0  # Do not stack or waste scout charge while +1 attack buff is already active
        part.drone_charges -= 1
        part.attack_buff += 1
        state.combat_log.append(
            f"🛸 <b>{html.escape(part.drone_name)}</b> подсвечивает {html.escape(tgt.name)} (+1 к след. атаке, ост. {part.drone_charges})."
        )
        return 0

    # Combat drone: 1d20+2 vs evasion -> -1 PB and 1-2 damage through KZ
    part.drone_charges -= 1
    atk = roll_expression("1d20+2", rng=r)
    if atk.is_d20_crit or (not atk.is_d20_fumble and atk.total >= tgt.evasion):
        dmg = r.randint(1, 2)
        if tgt.armor_durability > 0:
            tgt.armor_durability = max(0, tgt.armor_durability - 1)
        tgt.hp = max(0, tgt.hp - dmg)
        state.combat_log.append(
            f"🛸 <b>{html.escape(part.drone_name)}</b> → {html.escape(tgt.name)}: {atk.total}≥{tgt.evasion}, -{dmg} HP сквозь КЗ, -1 ПБ (ост. {part.drone_charges})."
        )
        if not tgt.is_alive:
            kills += 1
            state.combat_log.append(f"💀 <b>{html.escape(tgt.name)}</b> убит дроном!")
    else:
        state.combat_log.append(
            f"🛸 <b>{html.escape(part.drone_name)}</b> → {html.escape(tgt.name)}: {atk.total}&lt;{tgt.evasion}, промах (ост. {part.drone_charges})."
        )
    return kills


class EncounterStore:
    """SQLite persistence for active combat encounters."""

    def __init__(self, db_path: Path | str = DEFAULT_DB_PATH) -> None:
        self.db_path = Path(db_path)
        self._init_db()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.db_path, isolation_level=None)
        conn.row_factory = sqlite3.Row
        return conn

    def _init_db(self) -> None:
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        with self._connect() as conn:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS encounters (
                    encounter_id TEXT PRIMARY KEY,
                    owner_id INTEGER NOT NULL,
                    difficulty TEXT NOT NULL,
                    party_size INTEGER NOT NULL,
                    faction TEXT NOT NULL,
                    resolved_faction TEXT NOT NULL,
                    composition TEXT NOT NULL,
                    enemies_json TEXT NOT NULL,
                    selected_idx INTEGER NOT NULL DEFAULT 0,
                    combat_log_json TEXT NOT NULL DEFAULT '[]',
                    loot_dropped INTEGER NOT NULL DEFAULT 0,
                    loot_drop_id TEXT NOT NULL DEFAULT '',
                    status TEXT NOT NULL DEFAULT 'lobby',
                    participants_json TEXT NOT NULL DEFAULT '[]',
                    turn_order_json TEXT NOT NULL DEFAULT '[]',
                    turn_pos INTEGER NOT NULL DEFAULT 0,
                    selected_weapon_idx INTEGER NOT NULL DEFAULT 0,
                    adjust_target TEXT NOT NULL DEFAULT '',
                    view_mode TEXT NOT NULL DEFAULT 'main',
                    add_faction TEXT NOT NULL DEFAULT 'mercs',
                    round_num INTEGER NOT NULL DEFAULT 1,
                    created_at TEXT NOT NULL
                )
                """
            )
            cols = {
                row["name"]
                for row in conn.execute("PRAGMA table_info(encounters)").fetchall()
            }
            migrations = (
                ("loot_drop_id", "TEXT NOT NULL DEFAULT ''"),
                ("status", "TEXT NOT NULL DEFAULT 'lobby'"),
                ("participants_json", "TEXT NOT NULL DEFAULT '[]'"),
                ("turn_order_json", "TEXT NOT NULL DEFAULT '[]'"),
                ("turn_pos", "INTEGER NOT NULL DEFAULT 0"),
                ("selected_weapon_idx", "INTEGER NOT NULL DEFAULT 0"),
                ("adjust_target", "TEXT NOT NULL DEFAULT ''"),
                ("view_mode", "TEXT NOT NULL DEFAULT 'main'"),
                ("add_faction", "TEXT NOT NULL DEFAULT 'mercs'"),
                ("round_num", "INTEGER NOT NULL DEFAULT 1"),
                ("enemies_customized", "INTEGER NOT NULL DEFAULT 0"),
                ("applied_mech_bonus", "REAL NOT NULL DEFAULT 0.0"),
            )
            for col_name, col_def in migrations:
                if col_name not in cols:
                    conn.execute(f"ALTER TABLE encounters ADD COLUMN {col_name} {col_def}")

    def _row_to_state(self, row: sqlite3.Row) -> EncounterState:
        raw_enemies = json.loads(row["enemies_json"])
        enemies = [EncounterEnemy.from_dict(x) for x in raw_enemies if isinstance(x, dict)]
        raw_log = json.loads(row["combat_log_json"] or "[]")
        keys = row.keys()  # type: ignore[union-attr]
        raw_parts = json.loads(row["participants_json"] or "[]") if "participants_json" in keys else []
        parts = [EncounterParticipant.from_dict(x) for x in raw_parts if isinstance(x, dict)]
        raw_order = json.loads(row["turn_order_json"] or "[]") if "turn_order_json" in keys else []
        return EncounterState(
            encounter_id=row["encounter_id"],
            owner_id=int(row["owner_id"]),
            difficulty=row["difficulty"],
            party_size=int(row["party_size"]),
            faction=row["faction"],
            resolved_faction=row["resolved_faction"],
            composition=row["composition"],
            enemies=enemies,
            selected_idx=int(row["selected_idx"]),
            combat_log=[str(x) for x in raw_log],
            loot_dropped=bool(row["loot_dropped"]),
            loot_drop_id=str(row["loot_drop_id"] or "") if "loot_drop_id" in keys else "",
            status=str(row["status"] or "lobby") if "status" in keys else "lobby",
            participants=parts,
            turn_order=[str(x) for x in raw_order],
            turn_pos=int(row["turn_pos"] or 0) if "turn_pos" in keys else 0,
            selected_weapon_idx=int(row["selected_weapon_idx"] or 0) if "selected_weapon_idx" in keys else 0,
            adjust_target=str(row["adjust_target"] or "") if "adjust_target" in keys else "",
            view_mode=str(row["view_mode"] or "main") if "view_mode" in keys else "main",
            add_faction=str(row["add_faction"] or "mercs") if "add_faction" in keys else "mercs",
            round_num=max(1, int(row["round_num"] or 1)) if "round_num" in keys else 1,
            enemies_customized=bool(row["enemies_customized"]) if "enemies_customized" in keys else False,
            applied_mech_bonus=float(row["applied_mech_bonus"] or 0.0) if "applied_mech_bonus" in keys else 0.0,
        )

    def _save_state(self, conn: sqlite3.Connection, state: EncounterState) -> None:
        conn.execute(
            """
            UPDATE encounters
            SET difficulty = ?, party_size = ?, faction = ?, resolved_faction = ?,
                composition = ?, enemies_json = ?, selected_idx = ?,
                combat_log_json = ?, loot_dropped = ?, loot_drop_id = ?,
                status = ?, participants_json = ?, turn_order_json = ?,
                turn_pos = ?, selected_weapon_idx = ?, adjust_target = ?,
                view_mode = ?, add_faction = ?, round_num = ?, enemies_customized = ?,
                applied_mech_bonus = ?
            WHERE encounter_id = ?
            """,
            (
                state.difficulty,
                state.party_size,
                state.faction,
                state.resolved_faction,
                state.composition,
                json.dumps([e.to_dict() for e in state.enemies], ensure_ascii=False),
                state.selected_idx,
                json.dumps(state.combat_log, ensure_ascii=False),
                1 if state.loot_dropped else 0,
                state.loot_drop_id,
                state.status,
                json.dumps([p.to_dict() for p in state.participants], ensure_ascii=False),
                json.dumps(state.turn_order, ensure_ascii=False),
                state.turn_pos,
                state.selected_weapon_idx,
                state.adjust_target,
                state.view_mode,
                state.add_faction,
                state.round_num,
                1 if state.enemies_customized else 0,
                float(state.applied_mech_bonus),
                state.encounter_id,
            ),
        )

    def create_encounter(
        self,
        owner_id: int,
        difficulty: str = "medium",
        party_size: int = 1,
        faction: str = "random",
        composition: str = "auto",
        rng: random.Random | None = None,
    ) -> EncounterState:
        enc_id = uuid.uuid4().hex[:8]
        resolved_faction, enemies = generate_encounter(
            difficulty=difficulty,
            party_size=party_size,
            faction=faction,
            composition=composition,
            rng=rng,
        )
        now = datetime.now(timezone.utc).isoformat(timespec="seconds")
        state = EncounterState(
            encounter_id=enc_id,
            owner_id=owner_id,
            difficulty=difficulty if difficulty in DIFFICULTIES else "medium",
            party_size=max(1, min(6, int(party_size))),
            faction=faction if faction in FACTIONS else "random",
            resolved_faction=resolved_faction,
            composition=composition if composition in COMPOSITIONS else "auto",
            enemies=enemies,
            selected_idx=0,
            combat_log=[],
            loot_dropped=False,
        )
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO encounters (
                    encounter_id, owner_id, difficulty, party_size, faction,
                    resolved_faction, composition, enemies_json, selected_idx,
                    combat_log_json, loot_dropped, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    state.encounter_id,
                    state.owner_id,
                    state.difficulty,
                    state.party_size,
                    state.faction,
                    state.resolved_faction,
                    state.composition,
                    json.dumps([e.to_dict() for e in state.enemies], ensure_ascii=False),
                    state.selected_idx,
                    "[]",
                    0,
                    now,
                ),
            )
        return state

    def get_encounter(self, encounter_id: str) -> EncounterState | None:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM encounters WHERE encounter_id = ?", (encounter_id,)
            ).fetchone()
        return self._row_to_state(row) if row is not None else None

    def select_enemy(
        self, encounter_id: str, enemy_idx: int
    ) -> tuple[bool, str, str | None, list[list[tuple[str, str]]] | None]:
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute(
                "SELECT * FROM encounters WHERE encounter_id = ?", (encounter_id,)
            ).fetchone()
            if row is None:
                conn.execute("ROLLBACK")
                return False, "Бой не найден или устарел.", None, None
            state = self._row_to_state(row)
            if enemy_idx < 0 or enemy_idx >= len(state.enemies):
                conn.execute("ROLLBACK")
                return False, "Неверный враг.", None, None
            state.selected_idx = enemy_idx
            self._save_state(conn, state)
            conn.execute("COMMIT")
            text, kb = render_encounter_message(state)
            return True, f"Выбран: {state.enemies[enemy_idx].name}", text, kb
        finally:
            conn.close()

    def damage_enemy(
        self, encounter_id: str, action: str
    ) -> tuple[bool, str, str | None, list[list[tuple[str, str]]] | None]:
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute(
                "SELECT * FROM encounters WHERE encounter_id = ?", (encounter_id,)
            ).fetchone()
            if row is None:
                conn.execute("ROLLBACK")
                return False, "Бой не найден или устарел.", None, None
            state = self._row_to_state(row)
            if not state.enemies:
                conn.execute("ROLLBACK")
                return False, "Список врагов пуст.", None, None

            idx = state.selected_idx
            if idx < 0 or idx >= len(state.enemies) or (not state.enemies[idx].is_alive and action != "+2"):
                alive = [e.idx for e in state.enemies if e.is_alive]
                if not alive:
                    conn.execute("ROLLBACK")
                    return False, "Все враги уже повержены!", None, None
                idx = alive[0]
                state.selected_idx = idx

            target = state.enemies[idx]
            old_hp = target.hp
            if action == "kill":
                target.hp = 0
                alert = f"💀 {target.name} добит!"
            else:
                delta = int(action)
                target.hp = max(0, min(target.max_hp, target.hp + delta))
                if delta < 0:
                    alert = f"💥 {target.name}: {old_hp} → {target.hp}/{target.max_hp} HP"
                else:
                    alert = f"💚 {target.name}: {old_hp} → {target.hp}/{target.max_hp} HP"

            if not target.is_alive:
                state.combat_log.append(f"💀 <b>{html.escape(target.name)}</b> повержен.")
                next_alive = [e.idx for e in state.enemies if e.is_alive]
                if next_alive:
                    state.selected_idx = next_alive[0]

            self._save_state(conn, state)
            conn.execute("COMMIT")
            text, kb = render_encounter_message(state)
            return True, alert, text, kb
        finally:
            conn.close()

    def hit_enemy_with_armor(
        self, encounter_id: str, incoming_dmg: int
    ) -> tuple[bool, str, str | None, list[list[tuple[str, str]]] | None]:
        """Apply incoming weapon damage against the selected enemy's armor threshold and durability."""
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute(
                "SELECT * FROM encounters WHERE encounter_id = ?", (encounter_id,)
            ).fetchone()
            if row is None:
                conn.execute("ROLLBACK")
                return False, "Бой не найден или устарел.", None, None
            state = self._row_to_state(row)
            idx = state.selected_idx
            if idx < 0 or idx >= len(state.enemies) or not state.enemies[idx].is_alive:
                alive = [e.idx for e in state.enemies if e.is_alive]
                if not alive:
                    conn.execute("ROLLBACK")
                    return False, "Все враги уже повержены!", None, None
                idx = alive[0]
                state.selected_idx = idx

            target = state.enemies[idx]
            res = resolve_armor_hit(
                incoming_dmg,
                target.armor_kz,
                target.armor_durability,
                target.max_armor_durability,
            )
            old_hp = target.hp
            old_dur = target.armor_durability
            target.armor_durability = res.new_durability
            target.hp = max(0, target.hp - res.hp_damage)

            if res.ricochet:
                alert = (
                    f"🛡 Рикошет от {target.name}! "
                    f"({incoming_dmg} < КЗ {res.eff_kz}, ПБ {old_dur}→{res.new_durability})"
                )
                state.combat_log.append(
                    f"🛡 <b>{html.escape(target.name)}</b>: рикошет ({incoming_dmg} < КЗ {res.eff_kz}), ПБ {res.new_durability}/{res.max_durability}"
                )
            else:
                alert = (
                    f"💥 Пробитие {target.name}: -{res.hp_damage} HP "
                    f"({old_hp}→{target.hp})"
                )
                state.combat_log.append(
                    f"💥 <b>{html.escape(target.name)}</b>: урон {res.hp_damage} (HP {target.hp}/{target.max_hp})"
                    + (f", ПБ {res.new_durability}/{res.max_durability}" if res.max_durability > 0 else "")
                )

            if not target.is_alive:
                state.combat_log.append(f"💀 <b>{html.escape(target.name)}</b> повержен.")
                next_alive = [e.idx for e in state.enemies if e.is_alive]
                if next_alive:
                    state.selected_idx = next_alive[0]

            self._save_state(conn, state)
            conn.execute("COMMIT")
            text, kb = render_encounter_message(state)
            return True, alert, text, kb
        finally:
            conn.close()

    def roll_initiative(
        self, encounter_id: str, rng: random.Random | None = None
    ) -> tuple[bool, str, str | None, list[list[tuple[str, str]]] | None]:
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute(
                "SELECT * FROM encounters WHERE encounter_id = ?", (encounter_id,)
            ).fetchone()
            if row is None:
                conn.execute("ROLLBACK")
                return False, "Бой не найден или устарел.", None, None
            state = self._row_to_state(row)
            parts: list[str] = []
            for e in state.enemies:
                if not e.is_alive:
                    continue
                mod = e.reaction
                expr = f"1d20+{mod}" if mod > 0 else (f"1d20{mod}" if mod < 0 else "1d20")
                res = roll_expression(expr, rng=rng)
                e.initiative = res.total
                parts.append(f"{html.escape(e.name)}: <b>{res.total}</b>")

            if parts:
                state.combat_log.append("⚡ Инициатива: " + ", ".join(parts))
            self._save_state(conn, state)
            conn.execute("COMMIT")
            text, kb = render_encounter_message(state)
            return True, "⚡ Инициатива врагов брошена!", text, kb
        finally:
            conn.close()

    def roll_enemy_turns(
        self, encounter_id: str, rng: random.Random | None = None
    ) -> tuple[bool, str, str | None, list[list[tuple[str, str]]] | None]:
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute(
                "SELECT * FROM encounters WHERE encounter_id = ?", (encounter_id,)
            ).fetchone()
            if row is None:
                conn.execute("ROLLBACK")
                return False, "Бой не найден или устарел.", None, None
            state = self._row_to_state(row)
            alive = [e for e in state.enemies if e.is_alive]
            if not alive:
                conn.execute("ROLLBACK")
                return False, "Нет живых врагов для хода.", None, None

            turn_lines: list[str] = []
            for e in alive:
                try:
                    atk_res = roll_expression(e.attack_expr, rng=rng)
                    dmg_res = roll_expression(e.damage_expr, rng=rng)
                    atk_note = "💥 Крит!" if atk_res.is_d20_crit else ("💀 Провал" if atk_res.is_d20_fumble else "")
                    note_str = f" ({atk_note})" if atk_note else ""
                    turn_lines.append(
                        f"{html.escape(e.name)}: 🎯 <b>{atk_res.total}</b>{note_str} | 🩸 <b>{dmg_res.total}</b>"
                    )
                except DiceParseError:
                    turn_lines.append(f"{html.escape(e.name)}: ⚠️ ошибка формулы")

            state.combat_log.append("🎲 <b>Ход врагов:</b> " + "; ".join(turn_lines))
            self._save_state(conn, state)
            conn.execute("COMMIT")
            text, kb = render_encounter_message(state)
            return True, "🎲 Враги сделали ход!", text, kb
        finally:
            conn.close()

    def reroll_encounter(
        self, encounter_id: str, rng: random.Random | None = None
    ) -> tuple[bool, str, str | None, list[list[tuple[str, str]]] | None]:
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute(
                "SELECT * FROM encounters WHERE encounter_id = ?", (encounter_id,)
            ).fetchone()
            if row is None:
                conn.execute("ROLLBACK")
                return False, "Бой не найден или устарел.", None, None
            state = self._row_to_state(row)
            mech_bonus = sum(
                (0.3 if p.mech_class == "exo" else (0.5 if p.mech_class == "suit" else 0.8))
                for p in state.participants
                if p.in_mech
            )
            resolved_faction, enemies = generate_encounter(
                difficulty=state.difficulty,
                party_size=state.party_size,
                faction=state.faction,
                composition=state.composition,
                rng=rng,
                mech_budget_bonus=mech_bonus,
            )
            state.resolved_faction = resolved_faction
            state.enemies = enemies
            state.selected_idx = 0
            state.enemies_customized = False
            state.applied_mech_bonus = float(mech_bonus)
            state.combat_log = ["🔄 Состав противников обновлён."]
            state.loot_dropped = False
            state.loot_drop_id = ""
            state.status = "lobby"
            state.turn_order = []
            state.turn_pos = 0
            state.view_mode = "main"
            self._save_state(conn, state)
            conn.execute("COMMIT")
            text, kb = render_encounter_message(state)
            return True, "🔄 Бой переброшен!", text, kb
        finally:
            conn.close()

    def set_view_mode(
        self,
        encounter_id: str,
        view_mode: str,
        add_faction: str | None = None,
        char_store: CharacterStore | None = None,
    ) -> tuple[bool, str, str | None, list[list[tuple[str, str]]] | None]:
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute(
                "SELECT * FROM encounters WHERE encounter_id = ?", (encounter_id,)
            ).fetchone()
            if row is None:
                conn.execute("ROLLBACK")
                return False, "Бой не найден или устарел.", None, None
            state = self._row_to_state(row)
            state.view_mode = view_mode
            if add_faction is not None and add_faction in FACTIONS:
                state.add_faction = add_faction
            self._save_state(conn, state)
            conn.execute("COMMIT")
            text, kb = render_encounter_message(state, char_store)
            return True, "", text, kb
        finally:
            conn.close()

    def add_enemy_template(
        self,
        encounter_id: str,
        template_key: str,
        rng: random.Random | None = None,
    ) -> tuple[bool, str, str | None, list[list[tuple[str, str]]] | None]:
        tmpl = next((t for t in ENEMY_TEMPLATES if t.key == template_key), None)
        if tmpl is None:
            return False, "Шаблон врага не найден.", None, None
        r = rng or _ENC_RNG
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute(
                "SELECT * FROM encounters WHERE encounter_id = ?", (encounter_id,)
            ).fetchone()
            if row is None:
                conn.execute("ROLLBACK")
                return False, "Бой не найден или устарел.", None, None
            state = self._row_to_state(row)
            if state.status != "lobby":
                conn.execute("ROLLBACK")
                return False, "Бой уже начался!", None, None
            if len(state.enemies) >= 8:
                conn.execute("ROLLBACK")
                return False, "Максимум 8 врагов в одном бою.", None, None
            new_idx = len(state.enemies)
            enemy = _instantiate_enemy(tmpl, new_idx, 1.0, r)
            same_count = sum(1 for e in state.enemies if e.name.startswith(tmpl.name))
            if same_count > 0:
                if same_count == 1:
                    for e in state.enemies:
                        if e.name == tmpl.name:
                            e.name = f"{tmpl.name} #1"
                enemy.name = f"{tmpl.name} #{same_count + 1}"
            state.enemies.append(enemy)
            state.enemies_customized = True
            state.combat_log.append(f"➕ Добавлен враг: <b>{html.escape(enemy.name)}</b>")
            self._save_state(conn, state)
            conn.execute("COMMIT")
            text, kb = render_encounter_message(state)
            return True, f"➕ Добавлен {enemy.name}", text, kb
        finally:
            conn.close()

    def remove_last_enemy(
        self, encounter_id: str
    ) -> tuple[bool, str, str | None, list[list[tuple[str, str]]] | None]:
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute(
                "SELECT * FROM encounters WHERE encounter_id = ?", (encounter_id,)
            ).fetchone()
            if row is None:
                conn.execute("ROLLBACK")
                return False, "Бой не найден или устарел.", None, None
            state = self._row_to_state(row)
            if state.status != "lobby":
                conn.execute("ROLLBACK")
                return False, "Бой уже начался!", None, None
            if len(state.enemies) <= 1:
                conn.execute("ROLLBACK")
                return False, "В бою должен остаться хотя бы 1 враг.", None, None
            removed = state.enemies.pop()
            state.enemies_customized = True
            if state.selected_idx >= len(state.enemies):
                state.selected_idx = len(state.enemies) - 1
            state.combat_log.append(f"➖ Убран враг: <b>{html.escape(removed.name)}</b>")
            self._save_state(conn, state)
            conn.execute("COMMIT")
            text, kb = render_encounter_message(state)
            return True, f"➖ Убран {removed.name}", text, kb
        finally:
            conn.close()

    def toggle_participant(
        self, encounter_id: str, user_id: int, char_store: CharacterStore, in_mech: bool = False
    ) -> tuple[bool, str, str | None, list[list[tuple[str, str]]] | None]:
        char = char_store.get_active_character(user_id)
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute(
                "SELECT * FROM encounters WHERE encounter_id = ?", (encounter_id,)
            ).fetchone()
            if row is None:
                conn.execute("ROLLBACK")
                return False, "Бой не найден или устарел.", None, None
            state = self._row_to_state(row)
            if state.status != "lobby":
                conn.execute("ROLLBACK")
                return False, "Нельзя менять состав после старта боя.", None, None

            existing_idx = next(
                (i for i, p in enumerate(state.participants) if p.user_id == user_id), -1
            )
            if existing_idx >= 0 and not in_mech:
                left = state.participants.pop(existing_idx)
                state.combat_log.append(f"🚪 <b>{html.escape(left.name)}</b> вышел из боя.")
                alert = f"🚪 {left.name} вышел из боя"
            else:
                if char is None:
                    conn.execute("ROLLBACK")
                    return False, "Сначала создайте персонажа (/newchar в ЛС)!", None, None
                if char.hp <= 0:
                    conn.execute("ROLLBACK")
                    return False, "⚠️ У персонажа 0 HP! Вылечите его перед входом в бой.", None, None
                if in_mech:
                    eff_mech = get_mech_effective_stats(char)
                    if eff_mech is None or int(eff_mech["hp"]) <= 0:
                        conn.execute("ROLLBACK")
                        return False, "У персонажа нет целого меха/экзоскелета!", None, None
                    if existing_idx >= 0 and state.participants[existing_idx].in_mech:
                        left = state.participants.pop(existing_idx)
                        state.combat_log.append(f"🚪 <b>{html.escape(left.name)}</b> вышел из боя.")
                        alert = f"🚪 {left.name} вышел из боя"
                    else:
                        if existing_idx >= 0:
                            state.participants.pop(existing_idx)
                        part = _participant_from_char(user_id, char, position=0, in_mech=True)
                        state.participants.append(part)
                        state.combat_log.append(
                            f"🤖 <b>{html.escape(part.name)}</b> вступает в бой в «{html.escape(part.mech_name)}»!"
                        )
                        alert = f"🤖 {part.name} в мехе!"
                else:
                    part = _participant_from_char(user_id, char)
                    state.participants.append(part)
                    state.combat_log.append(f"🙋 <b>{html.escape(part.name)}</b> присоединился к бою!")
                    alert = f"✅ {part.name} в бою!"
            self._save_state(conn, state)
            conn.execute("COMMIT")
            text, kb = render_encounter_message(state, char_store)
            return True, alert, text, kb
        finally:
            conn.close()

    def start_combat(
        self,
        encounter_id: str,
        char_store: CharacterStore,
        rng: random.Random | None = None,
    ) -> tuple[bool, str, str | None, list[list[tuple[str, str]]] | None]:
        st_pre = self.get_encounter(encounter_id)
        if st_pre is None:
            return False, "Бой не найден или устарел.", None, None
        refreshed_chars: dict[int, Character] = {}
        for p in st_pre.participants:
            ch_pre = char_store.get_character(p.user_id, p.char_id)
            inj_pre = get_injury_debuffs(ch_pre.injuries if ch_pre is not None else p.injuries)
            ch = char_store.spend_energy(
                p.user_id, p.char_id, ENERGY_COMBAT_COST + inj_pre.combat_energy_extra
            )
            if ch is None:
                ch = ch_pre
            if ch is not None:
                refreshed_chars[p.user_id] = ch

        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute(
                "SELECT * FROM encounters WHERE encounter_id = ?", (encounter_id,)
            ).fetchone()
            if row is None:
                conn.execute("ROLLBACK")
                return False, "Бой не найден или устарел.", None, None
            state = self._row_to_state(row)
            if state.status != "lobby":
                conn.execute("ROLLBACK")
                return False, "Бой уже запущен!", None, None
            if not state.enemies:
                conn.execute("ROLLBACK")
                return False, "Нет врагов для начала боя.", None, None

            r_start = rng or _ENC_RNG
            mech_bonus = sum(
                (0.3 if p.mech_class == "exo" else (0.5 if p.mech_class == "suit" else 0.8))
                for p in state.participants
                if p.in_mech
            )
            mech_delta = max(0.0, float(mech_bonus) - float(state.applied_mech_bonus))
            if not state.enemies_customized and mech_delta >= 0.3 and len(state.enemies) < 8:
                _, f_pool = _pick_faction_pool(state.resolved_faction, r_start)
                rem = mech_delta
                added_names: list[str] = []
                while rem >= 0.3 and len(state.enemies) < 8:
                    cands = [t for t in f_pool if t.power_cost <= rem + 0.35]
                    if not cands and not added_names and f_pool:
                        min_cost = min(t.power_cost for t in f_pool)
                        cands = [t for t in f_pool if t.power_cost <= min_cost + 0.1]
                    if not cands:
                        break
                    pick = r_start.choice(cands)
                    new_e = _instantiate_enemy(pick, len(state.enemies), 1.0, r_start)
                    state.enemies.append(new_e)
                    added_names.append(new_e.name)
                    rem -= pick.power_cost
                    if rem < 0.55:
                        break
                state.applied_mech_bonus = float(mech_bonus)
                if added_names:
                    state.combat_log.append(
                        f"🤖 Подкрепление врагов под технику отряда: {', '.join(html.escape(n) for n in added_names)}."
                    )

            order_entries: list[tuple[int, int, str]] = []
            for p_idx, p in enumerate(state.participants):
                if p.user_id in refreshed_chars:
                    p = _participant_from_char(
                        p.user_id,
                        refreshed_chars[p.user_id],
                        position=p.position,
                        moved_this_turn=False,
                        in_mech=p.in_mech,
                    )
                    state.participants[p_idx] = p
                inj = get_injury_debuffs(p.injuries)
                eff_max_e = max(5, p.max_energy - inj.max_energy_pen)
                _, _, _, en_init_pen = get_energy_debuffs(min(p.energy, eff_max_e), eff_max_e)
                eff_rea = p.mech_rea if (p.in_mech and p.mech_hp > 0) else p.reaction
                init_mod = min(COMBAT_REACTION_CAP, eff_rea) + en_init_pen + p.effect_init + inj.init_pen + p.mech_init_bonus
                expr = (
                    f"1d20+{init_mod}"
                    if init_mod > 0
                    else (f"1d20{init_mod}" if init_mod < 0 else "1d20")
                )
                init_val = roll_expression(expr, rng=rng).total
                p.initiative = init_val
                if p.is_alive:
                    order_entries.append((init_val, p.reaction, f"p:{p.user_id}"))

            for e in state.enemies:
                expr = (
                    f"1d20+{e.reaction}"
                    if e.reaction > 0
                    else (f"1d20{e.reaction}" if e.reaction < 0 else "1d20")
                )
                init_val = roll_expression(expr, rng=rng).total
                e.initiative = init_val
                if e.is_alive:
                    order_entries.append((init_val, e.reaction, f"e:{e.idx}"))

            order_entries.sort(key=lambda x: (x[0], x[1]), reverse=True)
            state.turn_order = [tok for _, _, tok in order_entries]
            state.turn_pos = 0
            state.round_num = 1
            state.status = "active"
            state.view_mode = "main"
            state.selected_weapon_idx = 0
            state.adjust_target = f"e:{state.selected_idx}"
            state.combat_log = ["═══ 🔔 <b>Раунд 1</b> ═══"]
            self._save_state(conn, state)
            conn.execute("COMMIT")
            text, kb = render_encounter_message(state, char_store)
            return True, "⚔️ Бой начался!", text, kb
        finally:
            conn.close()

    def move_participant(
        self,
        encounter_id: str,
        user_id: int,
        delta: int,
        char_store: CharacterStore,
    ) -> tuple[bool, str, str | None, list[list[tuple[str, str]]] | None]:
        """Shift active player's frontline position by 1 step (-1 forward, +1 back) once per turn without ending turn."""
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute(
                "SELECT * FROM encounters WHERE encounter_id = ?", (encounter_id,)
            ).fetchone()
            if row is None:
                conn.execute("ROLLBACK")
                return False, "Бой не найден.", None, None
            state = self._row_to_state(row)
            if state.status != "active":
                conn.execute("ROLLBACK")
                return False, "Бой не активен.", None, None
            if _current_turn_token(state) != f"p:{user_id}":
                conn.execute("ROLLBACK")
                return False, "⏳ Сейчас не ваш ход!", None, None
            p = _find_participant(state, user_id)
            if p is None:
                conn.execute("ROLLBACK")
                return False, "Участник не найден.", None, None
            if p.moved_this_turn:
                conn.execute("ROLLBACK")
                return False, "⚠️ Вы уже сменили линию в этом ходу!", None, None
            new_pos = max(0, min(2, p.position + (-1 if delta < 0 else 1)))
            if new_pos == p.position:
                conn.execute("ROLLBACK")
                return False, "Дальше двигаться некуда.", None, None
            p.position = new_pos
            p.moved_this_turn = True
            ic, lbl = FRONTLINE_META[new_pos]
            state.combat_log.append(
                f"🏃 <b>{html.escape(p.name)}</b> переходит на линию: <b>{ic}{lbl}</b>."
            )
            self._save_state(conn, state)
            conn.execute("COMMIT")
            text, kb = render_encounter_message(state, char_store)
            return True, f"🏃 Позиция: {ic}{lbl}", text, kb
        finally:
            conn.close()

    def select_weapon(
        self, encounter_id: str, user_id: int, wpn_pos: int, char_store: CharacterStore
    ) -> tuple[bool, str, str | None, list[list[tuple[str, str]]] | None]:
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute(
                "SELECT * FROM encounters WHERE encounter_id = ?", (encounter_id,)
            ).fetchone()
            if row is None:
                conn.execute("ROLLBACK")
                return False, "Бой не найден.", None, None
            state = self._row_to_state(row)
            active_tok = _current_turn_token(state)
            if active_tok != f"p:{user_id}":
                conn.execute("ROLLBACK")
                return False, "⏳ Сейчас не ваш ход!", None, None
            state.selected_weapon_idx = max(0, wpn_pos)
            self._save_state(conn, state)
            conn.execute("COMMIT")
            text, kb = render_encounter_message(state, char_store)
            return True, "🔫 Оружие выбрано", text, kb
        finally:
            conn.close()

    def player_weapon_attack(
        self,
        encounter_id: str,
        user_id: int,
        mode: str,
        char_store: CharacterStore,
        rng: random.Random | None = None,
    ) -> tuple[bool, str, str | None, list[list[tuple[str, str]]] | None]:
        state = self.get_encounter(encounter_id)
        if state is None:
            return False, "Бой не найден или устарел.", None, None
        if state.status != "active":
            return False, "Бой не активен.", None, None
        active_tok = _current_turn_token(state)
        if active_tok != f"p:{user_id}":
            return False, "⏳ Сейчас не ваш ход!", None, None

        p = _find_participant(state, user_id)
        if p is None:
            return False, "Участник не найден.", None, None
        char = char_store.get_character(user_id, p.char_id)
        if char is None:
            return False, "Персонаж не найден.", None, None

        weapons = _get_participant_weapons(char, p)
        if weapons:
            w_pos = min(state.selected_weapon_idx, len(weapons) - 1)
            eq_idx, weapon = weapons[w_pos]
            if eq_idx in p.jammed_weapons:
                return False, f"💥 {weapon.name} заклинило! Устраните клин или перезарядитесь.", None, None
            w_name = weapon.name
            raw_dmg_expr = weapon.damage_expr or "1d6"
            m_dmg = re.search(r"\d*d\d+(?:[+-]\d+)?", raw_dmg_expr, flags=re.IGNORECASE)
            base_dmg_expr = m_dmg.group(0) if m_dmg else "1d6"
            parsed_atk = _extract_simple_weapon_bonus(weapon.attack_expr)
            atk_bonus = parsed_atk if parsed_atk is not None else 0
        else:
            eq_idx = -1
            weapon = None
            w_name = "Кулак/подручное"
            base_dmg_expr = "1d4"
            atk_bonus = 0

        is_melee = weapon is None or weapon.max_ammo <= 0
        is_split_auto = mode == "auto_split"
        eff_mode = "auto" if is_split_auto else mode

        inj = get_injury_debuffs(char.injuries)
        if eff_mode == "head":
            if is_melee or is_shotgun_weapon(weapon):
                return False, "⚠️ Прицел в голову недоступен для дробовиков и ближнего боя.", None, None
            if inj.block_aim_head:
                return False, "⚠️ Травма глаз или пальцев не позволяет целиться в голову!", None, None

        if eff_mode == "burst":
            cost = weapon.burst_cost if weapon else 3
            mode_mod = -1
            shots = 1
            dmg_expr = boost_burst_damage_expr(base_dmg_expr)
            mode_name = "Очередь"
        elif eff_mode == "auto":
            is_lmg = is_lmg_weapon(weapon)
            shots = 4 if is_lmg else 3
            cost = (weapon.auto_cost if is_lmg else min(weapon.auto_cost, 6)) if weapon else (8 if is_lmg else 6)
            mode_mod = -2
            dmg_expr = base_dmg_expr
            mode_name = "Авто (2 цели)" if is_split_auto else "Авто"
        elif eff_mode == "head":
            cost = 1 if (weapon and weapon.max_ammo > 0) else 0
            mode_mod = -5
            shots = 1
            dmg_expr = boost_headshot_damage_expr(base_dmg_expr)
            mode_name = "В голову"
        else:
            cost = 1 if (weapon and weapon.max_ammo > 0) else 0
            mode_mod = 0
            shots = 1
            dmg_expr = base_dmg_expr
            mode_name = "Выстрел"

        if weapon is not None and weapon.max_ammo > 0 and cost > 0:
            if weapon.ammo < cost:
                return False, f"⚠️ Недостаточно патронов ({weapon.ammo}/{cost})!", None, None
            if eff_mode != "auto" and eq_idx >= 0:
                ok_ammo, msg_ammo, updated_char, _ = char_store.spend_weapon_ammo(
                    user_id, p.char_id, eq_idx, cost
                )
                if not ok_ammo or updated_char is None:
                    return False, msg_ammo, None, None

        sel_idx_pre = state.selected_idx
        if not (0 <= sel_idx_pre < len(state.enemies)) or not state.enemies[sel_idx_pre].is_alive:
            sel_idx_pre = next((e.idx for e in state.enemies if e.is_alive), sel_idx_pre)
        target_pre = state.enemies[sel_idx_pre] if 0 <= sel_idx_pre < len(state.enemies) else None
        dist_val = get_combat_distance(p.position, target_pre.position if target_pre else 1)
        if is_melee and target_pre is not None:
            enemy_has_front = any(e.is_alive and e.position < target_pre.position for e in state.enemies)
            can_reach_rear = p.position == 0 and not enemy_has_front
            if (target_pre.position > 0 and enemy_has_front) or (dist_val >= 2 and not can_reach_rear):
                return (
                    False,
                    "⚠️ Врага прикрывает Авангард/передняя линия или цель слишком далеко для ближнего боя! Подойдите вперёд.",
                    None,
                    None,
                )
            if can_reach_rear and dist_val >= 2:
                dist_val = 1
        dist_mod = get_weapon_distance_mod(weapon, dist_val)
        if dist_mod < 0 and p.dist_fix > 0:
            dist_mod = min(0, dist_mod + p.dist_fix)
        in_live_mech = p.in_mech and p.mech_hp > 0
        reaction = min(COMBAT_REACTION_CAP, p.mech_rea if in_live_mech else char.stats.get("Реакция", 0))
        strength = p.mech_str if in_live_mech else get_effective_strength(char)
        if is_lmg_weapon(weapon) and strength >= 3 and dist_val == 0:
            dist_mod = -1  # Strong operator controls LMG recoil at point-blank (-1 instead of -2)
        if is_shotgun_weapon(weapon) and dist_val == 0:
            dmg_expr = apply_damage_bonus(dmg_expr, 2)
        elif is_sniper_weapon(weapon) and dist_val <= 1:
            dmg_expr = apply_damage_bonus(dmg_expr, -2)

        if is_melee:
            base_stat_atk = strength if is_heavy_melee_weapon(weapon) else max(reaction, strength)
            base_str = max(0, strength) // 2 if inj.halve_melee_str else max(0, strength)
            melee_dmg_bonus = base_str + inj.melee_dmg_pen
        else:
            base_stat_atk = reaction
            melee_dmg_bonus = 0
        sup_pen = (-2 + inj.suppress_extra_pen) if p.suppressed else 0
        eff_max_e = get_effective_max_energy(char)
        _, en_atk_pen, _, _ = get_energy_debuffs(min(char.energy, eff_max_e), eff_max_e)
        eff_atk, _, _, _ = get_active_effects_totals(char)
        two_hand_pen = (inj.two_handed_atk_pen if is_two_handed_weapon(weapon) else 0) if eq_idx >= 0 else 0
        if eff_mode == "auto" and is_lmg_weapon(weapon):
            heavy_str_pen = -1 if strength <= 0 else 0
        else:
            heavy_str_pen = -1 if (strength < 0 and is_two_handed_weapon(weapon)) else 0
        aim_h_pen = inj.aim_head_pen if eff_mode == "head" else 0
        first_atk_b = p.first_atk_bonus if (p.first_atk_bonus > 0 and p.first_atk_used_round != state.round_num) else 0
        mech_atk_b = p.mech_atk_bonus if in_live_mech else 0
        total_atk_mod = (
            base_stat_atk
            + atk_bonus
            + p.attack_buff
            + mode_mod
            + dist_mod
            + sup_pen
            + en_atk_pen
            + eff_atk
            + inj.atk_pen
            + two_hand_pen
            + heavy_str_pen
            + aim_h_pen
            + first_atk_b
            + mech_atk_b
        )
        atk_expr = (
            f"1d20+{total_atk_mod}"
            if total_atk_mod > 0
            else (f"1d20{total_atk_mod}" if total_atk_mod < 0 else "1d20")
        )

        # Acquire lock and resolve against target enemy
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute(
                "SELECT * FROM encounters WHERE encounter_id = ?", (encounter_id,)
            ).fetchone()
            if row is None:
                conn.execute("ROLLBACK")
                return False, "Бой не найден.", None, None
            state = self._row_to_state(row)
            part = _find_participant(state, user_id)
            if part is None:
                conn.execute("ROLLBACK")
                return False, "Участник не найден.", None, None
            part.attack_buff = 0
            part.suppressed = False

            t_idx = state.selected_idx
            if not (0 <= t_idx < len(state.enemies)) or not state.enemies[t_idx].is_alive:
                alive_e = [e.idx for e in state.enemies if e.is_alive]
                if not alive_e:
                    state.status = "victory"
                    self._save_state(conn, state)
                    conn.execute("COMMIT")
                    text, kb = render_encounter_message(state, char_store)
                    return True, "🏆 Все враги уже повержены!", text, kb
                t_idx = alive_e[0]
                state.selected_idx = t_idx
            target = state.enemies[t_idx]
            second_target = (
                next(
                    (
                        e
                        for e in state.enemies
                        if e.is_alive and e.idx != target.idx and e.position == target.position
                    ),
                    None,
                )
                if is_split_auto
                else None
            )

            shot_notes: list[str] = []
            total_hp_dmg = 0
            total_pb_loss = 0
            hits = 0
            misfired = False
            shots_done = 0
            bullets_fired = 0
            crits_done = 0
            misfires_done = 0
            kills_done = 0
            r_gen = rng or _ENC_RNG
            alive_enemies_cnt = sum(1 for x in state.enemies if x.is_alive)
            shots_by_target: dict[int, int] = {}
            killed_targets: list[EncounterEnemy] = []

            for s_i in range(shots):
                cur_t = target if (second_target is None or s_i % 2 == 0 or not second_target.is_alive) else second_target
                if not cur_t.is_alive:
                    cur_t = second_target if (second_target is not None and second_target.is_alive) else target
                if not cur_t.is_alive:
                    break
                cur_eva = cur_t.evasion + (
                    1 if ("укрытия" in cur_t.trait.lower() and alive_enemies_cnt > 1) else 0
                )
                shots_done += 1
                atk_res = roll_expression(atk_expr, rng=rng)
                hand_jam = (
                    eq_idx >= 0
                    and weapon is not None
                    and weapon.max_ammo > 0
                    and not atk_res.is_d20_crit
                    and not atk_res.is_d20_fumble
                    and inj.jam_chance_pct > 0
                    and r_gen.randint(1, 100) <= inj.jam_chance_pct
                )
                if weapon is not None and weapon.max_ammo > 0 and (atk_res.is_d20_fumble or hand_jam):
                    misfired = True
                    misfires_done += 1
                    if eq_idx not in part.jammed_weapons:
                        part.jammed_weapons = (*part.jammed_weapons, eq_idx)
                    shot_notes.append("💥ОСЕЧКА (травма кисти): клин!" if hand_jam else "💥ОСЕЧКА (1): клин!")
                    break
                bullets_fired += 1
                shots_by_target[cur_t.idx] = shots_by_target.get(cur_t.idx, 0) + 1
                if atk_res.is_d20_crit:
                    crits_done += 1
                hit = atk_res.is_d20_crit or (not atk_res.is_d20_fumble and atk_res.total >= cur_eva)
                t_prefix = f"[{cur_t.name}] " if second_target is not None else ""
                if hit:
                    hits += 1
                    dmg_val = max(1, roll_expression(dmg_expr, rng=rng).total + melee_dmg_bonus)
                    if atk_res.is_d20_crit:
                        dmg_val += 2
                    kz_used = cur_t.effective_kz
                    if eff_mode == "head" and not _is_mechanical_enemy(cur_t):
                        eff_override_kz = max(0, kz_used - 1)
                    elif eq_idx == -2 and part.mech_weapon_key == "mw_emitter":
                        eff_override_kz = max(0, kz_used - 2)
                    elif is_melee:
                        melee_ignore = 2 if is_heavy_melee_weapon(weapon) else 1
                        eff_override_kz = max(0, kz_used - melee_ignore)
                    else:
                        eff_override_kz = kz_used
                    if atk_res.is_d20_crit and eff_override_kz > 0:
                        eff_override_kz = max(1, eff_override_kz // 2)
                    ares = resolve_armor_hit(
                        dmg_val,
                        eff_override_kz,
                        cur_t.armor_durability,
                        cur_t.max_armor_durability,
                    )
                    dur_loss = 0 if (ares.ricochet and "гасит" in cur_t.trait.lower()) else ares.durability_loss
                    pb_loss = dur_loss + (1 if eff_mode == "burst" and cur_t.armor_durability > 0 else 0)
                    cur_t.armor_durability = max(0, cur_t.armor_durability - pb_loss)
                    was_alive = cur_t.is_alive
                    cur_t.hp = max(0, cur_t.hp - ares.hp_damage)
                    if was_alive and not cur_t.is_alive:
                        killed_targets.append(cur_t)
                    total_hp_dmg += ares.hp_damage
                    total_pb_loss += pb_loss
                    crit_tag = "💥КРИТ " if atk_res.is_d20_crit else ""
                    if ares.ricochet:
                        shot_notes.append(f"{t_prefix}{crit_tag}{atk_res.total}≥{cur_eva}: рикошет")
                    else:
                        shot_notes.append(f"{t_prefix}{crit_tag}{atk_res.total}≥{cur_eva}: -{ares.hp_damage}HP")
                else:
                    if eff_mode == "auto" and not atk_res.is_d20_fumble and cur_t.armor_durability > 0:
                        cur_t.armor_durability = max(0, cur_t.armor_durability - 1)
                        total_pb_loss += 1
                    shot_notes.append(f"{t_prefix}{atk_res.total}&lt;{cur_eva}: промах")

            if eff_mode == "auto" and bullets_fired > 0:
                if second_target is None:
                    if target.is_alive:
                        target.suppressed = True
                else:
                    # Main target is suppressed if hit by >=1 shot; LMG (4 shots, 2+2) can suppress both on >=2 shots each
                    if target.is_alive and shots_by_target.get(target.idx, 0) > 0:
                        target.suppressed = True
                    if (
                        is_lmg_weapon(weapon)
                        and second_target.is_alive
                        and shots_by_target.get(second_target.idx, 0) >= 2
                    ):
                        second_target.suppressed = True

            auto_ammo_to_spend = 0
            ammo_note = ""
            if eff_mode == "auto" and weapon is not None and weapon.max_ammo > 0 and cost > 0:
                per_shot = max(1, cost // max(1, shots))
                auto_ammo_to_spend = min(cost, bullets_fired * per_shot + (1 if misfired else 0))
                if auto_ammo_to_spend < cost:
                    ammo_note = f" (патр. -{auto_ammo_to_spend}/{cost})"

            pb_info = f", -ПБ {total_pb_loss}" if total_pb_loss > 0 else ""
            tgt_label = (
                f"{html.escape(target.name)} + {html.escape(second_target.name)}"
                if second_target is not None
                else html.escape(target.name)
            )
            state.combat_log.append(
                f"🔫 <b>{html.escape(part.name)}</b> [{mode_name} • {html.escape(w_name)}] → "
                f"<b>{tgt_label}</b>: " + ", ".join(shot_notes) + pb_info + ammo_note
            )
            for kt in killed_targets:
                kills_done += 1
                state.combat_log.append(f"💀 <b>{html.escape(kt.name)}</b> убит!")
            if eq_idx == -2 and weapon is not None and weapon.max_ammo > 0 and cost > 0:
                spent_m = auto_ammo_to_spend if eff_mode == "auto" else cost
                part.mech_ammo = max(0, part.mech_ammo - spent_m)
            if first_atk_b > 0:
                part.first_atk_used_round = state.round_num
            kills_done += _trigger_companion_drone(state, part, char_store, r_gen)

            bleed_updates = _advance_turn_and_check_victory(state)
            self._save_state(conn, state)
            conn.execute("COMMIT")
            _apply_bleed_updates(char_store, bleed_updates)
            char_store.increment_combat_stats(
                user_id,
                p.char_id,
                shots=shots_done,
                crits=crits_done,
                misfires=misfires_done,
                kills=kills_done,
            )
            text, kb = None, None
        finally:
            conn.close()
        if eff_mode == "auto" and auto_ammo_to_spend > 0 and eq_idx >= 0:
            char_store.spend_weapon_ammo(user_id, p.char_id, eq_idx, auto_ammo_to_spend)
        fresh_state = self.get_encounter(encounter_id) or state
        text, kb = render_encounter_message(fresh_state, char_store)
        alert = (
            f"💥 Осечка! {w_name} заклинило!"
            if misfired
            else (
                f"🎯 {mode_name}: -{total_hp_dmg} HP ({target.name})"
                if hits > 0 and total_hp_dmg > 0
                else (f"🛡 Рикошет / стачивание ПБ ({target.name})" if hits > 0 else f"💨 Промах по {target.name}")
            )
        )
        return True, alert, text, kb

    def reload_active_player_weapon(
        self,
        encounter_id: str,
        user_id: int,
        char_store: CharacterStore,
    ) -> tuple[bool, str, str | None, list[list[tuple[str, str]]] | None]:
        state = self.get_encounter(encounter_id)
        if state is None or state.status != "active":
            return False, "Бой не активен.", None, None
        if _current_turn_token(state) != f"p:{user_id}":
            return False, "⏳ Сейчас не ваш ход!", None, None
        p = _find_participant(state, user_id)
        if p is None:
            return False, "Участник не найден.", None, None
        char = char_store.get_character(user_id, p.char_id)
        if char is None:
            return False, "Персонаж не найден.", None, None
        weapons = _get_participant_weapons(char, p)
        if not weapons:
            return False, "Нет оружия в снаряжении.", None, None
        eq_idx, w = weapons[min(state.selected_weapon_idx, len(weapons) - 1)]
        if eq_idx == -2:
            if p.mech_max_ammo <= 0:
                return False, "Это оружие не требует перезарядки.", None, None
            if p.mech_ammo >= p.mech_max_ammo and eq_idx not in p.jammed_weapons:
                return False, f"{w.name} уже полностью заряжено.", None, None
            msg = f"{w.name}: батарея/лента перезаряжена ({p.mech_max_ammo}/{p.mech_max_ammo})."
        else:
            ok, msg, _ = char_store.reload_weapon_from_rig(user_id, p.char_id, eq_idx)
            if not ok:
                return False, msg, None, None

        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute(
                "SELECT * FROM encounters WHERE encounter_id = ?", (encounter_id,)
            ).fetchone()
            if row is None:
                conn.execute("ROLLBACK")
                return False, "Бой не найден.", None, None
            state = self._row_to_state(row)
            part = _find_participant(state, user_id)
            if part is not None and eq_idx == -2:
                part.mech_ammo = part.mech_max_ammo
            if part is not None and eq_idx in part.jammed_weapons:
                part.jammed_weapons = tuple(j for j in part.jammed_weapons if j != eq_idx)
            if part is not None:
                part.suppressed = False
                _trigger_companion_drone(state, part, char_store, _ENC_RNG)
            state.combat_log.append(f"🔄 <b>{html.escape(p.name)}</b>: {html.escape(msg)}")
            bleed_updates = _advance_turn_and_check_victory(state)
            self._save_state(conn, state)
            conn.execute("COMMIT")
            _apply_bleed_updates(char_store, bleed_updates)
            text, kb = render_encounter_message(state, char_store)
            return True, msg, text, kb
        finally:
            conn.close()

    def take_cover(
        self,
        encounter_id: str,
        user_id: int,
        char_store: CharacterStore,
    ) -> tuple[bool, str, str | None, list[list[tuple[str, str]]] | None]:
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute(
                "SELECT * FROM encounters WHERE encounter_id = ?", (encounter_id,)
            ).fetchone()
            if row is None:
                conn.execute("ROLLBACK")
                return False, "Бой не найден.", None, None
            state = self._row_to_state(row)
            if state.status != "active":
                conn.execute("ROLLBACK")
                return False, "Бой не активен.", None, None
            if _current_turn_token(state) != f"p:{user_id}":
                conn.execute("ROLLBACK")
                return False, "⏳ Сейчас не ваш ход!", None, None
            p = _find_participant(state, user_id)
            if p is None:
                conn.execute("ROLLBACK")
                return False, "Участник не найден.", None, None
            if p.in_mech and p.mech_hp > 0 and p.mech_class == "light_mech":
                conn.execute("ROLLBACK")
                return False, "🤖 Лёгкий мех не может занимать укрытие!", None, None
            cov_bonus = max(0, 2 + get_injury_debuffs(p.injuries).cover_bonus_pen)
            p.in_cover = True
            p.suppressed = False
            state.combat_log.append(
                f"🧱 <b>{html.escape(p.name)}</b> занимает укрытие (+{cov_bonus} к уклонению до след. хода)."
            )
            _trigger_companion_drone(state, p, char_store, _ENC_RNG)
            bleed_updates = _advance_turn_and_check_victory(state)
            self._save_state(conn, state)
            conn.execute("COMMIT")
            _apply_bleed_updates(char_store, bleed_updates)
            text, kb = render_encounter_message(state, char_store)
            return True, f"🧱 Укрытие занято (+{cov_bonus} к уклонению)!", text, kb
        finally:
            conn.close()

    def unjam_weapon(
        self,
        encounter_id: str,
        user_id: int,
        char_store: CharacterStore,
    ) -> tuple[bool, str, str | None, list[list[tuple[str, str]]] | None]:
        state = self.get_encounter(encounter_id)
        if state is None or state.status != "active":
            return False, "Бой не активен.", None, None
        if _current_turn_token(state) != f"p:{user_id}":
            return False, "⏳ Сейчас не ваш ход!", None, None
        p = _find_participant(state, user_id)
        if p is None:
            return False, "Участник не найден.", None, None
        char = char_store.get_character(user_id, p.char_id)
        if char is None:
            return False, "Персонаж не найден.", None, None
        weapons = _get_participant_weapons(char, p)
        if not weapons:
            return False, "Нет оружия.", None, None
        eq_idx, w = weapons[min(state.selected_weapon_idx, len(weapons) - 1)]
        if eq_idx not in p.jammed_weapons:
            return False, "Это оружие не заклинило.", None, None

        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute(
                "SELECT * FROM encounters WHERE encounter_id = ?", (encounter_id,)
            ).fetchone()
            if row is None:
                conn.execute("ROLLBACK")
                return False, "Бой не найден.", None, None
            state = self._row_to_state(row)
            part = _find_participant(state, user_id)
            if part is not None:
                part.jammed_weapons = tuple(j for j in part.jammed_weapons if j != eq_idx)
                part.suppressed = False
                _trigger_companion_drone(state, part, char_store, _ENC_RNG)
                state.combat_log.append(
                    f"🔧 <b>{html.escape(part.name)}</b> устраняет клин ({html.escape(w.name)})."
                )
            bleed_updates = _advance_turn_and_check_victory(state)
            self._save_state(conn, state)
            conn.execute("COMMIT")
            _apply_bleed_updates(char_store, bleed_updates)
            text, kb = render_encounter_message(state, char_store)
            return True, f"🔧 Клин устранён ({w.name})!", text, kb
        finally:
            conn.close()

    def use_pouch_item(
        self,
        encounter_id: str,
        user_id: int,
        rig_idx: int,
        slot_idx: int,
        char_store: CharacterStore,
        rng: random.Random | None = None,
    ) -> tuple[bool, str, str | None, list[list[tuple[str, str]]] | None]:
        state = self.get_encounter(encounter_id)
        if state is None or state.status != "active":
            return False, "Бой не активен.", None, None
        if _current_turn_token(state) != f"p:{user_id}":
            return False, "⏳ Сейчас не ваш ход!", None, None
        p = _find_participant(state, user_id)
        if p is None:
            return False, "Участник не найден.", None, None
        char = char_store.get_character(user_id, p.char_id)
        if char is None or not (0 <= rig_idx < len(char.equipment_items)):
            return False, "Разгрузка не найдена.", None, None
        rig = char.equipment_items[rig_idx]
        if not (0 <= slot_idx < rig.rig_slots) or rig.rig_items[slot_idx] is None:
            return False, "Слот пуст.", None, None

        s_it = InventoryItem.from_dict(rig.rig_items[slot_idx])  # type: ignore[arg-type]
        low_name = s_it.name.lower()

        # Case 1: Magazine -> reload weapon
        if s_it.max_ammo > 0 and s_it.slot != "weapon":
            return self.reload_active_player_weapon(encounter_id, user_id, char_store)

        ok_c, msg_c, used_it, updated_char = char_store.consume_rig_item(
            user_id, p.char_id, rig_idx, slot_idx
        )
        if not ok_c or used_it is None or updated_char is None:
            return False, msg_c, None, None

        inj_before = get_injury_debuffs(char.injuries)
        if inj_before.pouch_energy_extra > 0 and char.energy > 0:
            char_store.spend_energy(user_id, p.char_id, inj_before.pouch_energy_extra)

        is_grenade = used_it.slot == "grenade" or "гранат" in low_name or "взрыв" in low_name
        is_stim = used_it.slot == "stim" or "стим" in low_name or "адренал" in low_name

        log_msg = ""
        alert = ""
        buff_amt = 0
        if not is_grenade:
            new_hp, new_inj, actual_heal, buff_amt, med_summary = resolve_medical_consumable(updated_char, used_it)
            if new_hp != updated_char.hp:
                updated_char = char_store.update_field(user_id, p.char_id, "hp", new_hp) or updated_char
            if new_inj != updated_char.injuries:
                updated_char = char_store.update_field(user_id, p.char_id, "injuries_json", dump_injuries(new_inj)) or updated_char
            icon_m = "💉" if is_stim else "🩹"
            alert = f"{icon_m} {med_summary}"
            log_msg = f"{icon_m} <b>{html.escape(p.name)}</b> использовал «{html.escape(used_it.name)}» ({med_summary})"

        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute(
                "SELECT * FROM encounters WHERE encounter_id = ?", (encounter_id,)
            ).fetchone()
            if row is None:
                conn.execute("ROLLBACK")
                return False, "Бой не найден.", None, None
            state = self._row_to_state(row)
            part_idx = next((i for i, pp in enumerate(state.participants) if pp.user_id == user_id), -1)
            if part_idx >= 0:
                old_p = state.participants[part_idx]
                state.participants[part_idx] = _participant_from_char(
                    user_id,
                    updated_char,
                    initiative=old_p.initiative,
                    attack_buff=old_p.attack_buff + buff_amt,
                    suppressed=old_p.suppressed,
                    in_cover=old_p.in_cover,
                    jammed_weapons=old_p.jammed_weapons,
                    position=old_p.position,
                    moved_this_turn=old_p.moved_this_turn,
                )

            grenade_kills = 0
            if is_grenade:
                dmg_expr = used_it.damage_expr or "2d6"
                is_emp = "эми" in low_name or "emp" in low_name
                alive_targets = [e for e in state.enemies if e.is_alive]
                # Start with selected_idx if alive, hit up to 2 targets
                ordered_targets = [e for e in alive_targets if e.idx == state.selected_idx] + [
                    e for e in alive_targets if e.idx != state.selected_idx
                ]
                aoe_targets = ordered_targets[:2]
                g_notes: list[str] = []
                killed_names: list[str] = []
                for tgt in aoe_targets:
                    g_dmg = max(1, roll_expression(dmg_expr, rng=rng).total)
                    low_t = tgt.name.lower()
                    is_tech = "мех" in low_t or "дрон" in low_t or "турель" in low_t
                    if is_emp and is_tech:
                        emp_bonus = roll_expression("1d4", rng=rng).total
                        total_emp = g_dmg + emp_bonus
                        tgt.hp = max(0, tgt.hp - total_emp)
                        tgt.suppressed = True
                        g_notes.append(f"{html.escape(tgt.name)}: ⚡-{total_emp}HP (сбой систем!)")
                    elif is_emp:
                        emp_human_dmg = max(1, g_dmg // 2)
                        ares = resolve_armor_hit(
                            emp_human_dmg,
                            max(0, tgt.armor_kz - 3),
                            tgt.armor_durability,
                            tgt.max_armor_durability,
                        )
                        tgt.armor_durability = ares.new_durability
                        tgt.hp = max(0, tgt.hp - ares.hp_damage)
                        if ares.hp_damage > 0 and tgt.is_alive:
                            tgt.suppressed = True
                        g_notes.append(
                            f"{html.escape(tgt.name)}: {'рикошет' if ares.ricochet else f'⚡-{ares.hp_damage}HP (шок!)'}"
                        )
                    else:
                        ares = resolve_armor_hit(
                            g_dmg, tgt.armor_kz, tgt.armor_durability, tgt.max_armor_durability
                        )
                        tgt.armor_durability = ares.new_durability
                        tgt.hp = max(0, tgt.hp - ares.hp_damage)
                        res_s = "рикошет" if ares.ricochet else f"-{ares.hp_damage}HP"
                        g_notes.append(f"{html.escape(tgt.name)}: {res_s} (ПБ {tgt.armor_durability})")
                    if not tgt.is_alive:
                        grenade_kills += 1
                        killed_names.append(tgt.name)
                log_msg = f"💣 <b>{html.escape(p.name)}</b> бросил «{html.escape(used_it.name)}»: " + "; ".join(g_notes)
                if killed_names:
                    log_msg += "\n• " + ", ".join(f"💀 <b>{html.escape(kn)}</b> убит!" for kn in killed_names)
                alert = "⚡ ЭМИ-импульс сработал!" if is_emp else "💣 Граната взорвалась!"

            state.combat_log.append(log_msg)
            if part_idx >= 0:
                state.participants[part_idx].suppressed = False
                grenade_kills += _trigger_companion_drone(state, state.participants[part_idx], char_store, rng)
            state.view_mode = "main"
            bleed_updates = _advance_turn_and_check_victory(state)
            self._save_state(conn, state)
            conn.execute("COMMIT")
            _apply_bleed_updates(char_store, bleed_updates)
            if grenade_kills > 0:
                char_store.increment_combat_stats(user_id, p.char_id, kills=grenade_kills)
            text, kb = render_encounter_message(state, char_store)
            return True, alert, text, kb
        finally:
            conn.close()

    def reload_deck(
        self,
        encounter_id: str,
        user_id: int,
        char_store: CharacterStore,
        rng: random.Random | None = None,
    ) -> tuple[bool, str, str | None, list[list[tuple[str, str]]] | None]:
        r = rng or _ENC_RNG
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute(
                "SELECT * FROM encounters WHERE encounter_id = ?", (encounter_id,)
            ).fetchone()
            if row is None:
                conn.execute("ROLLBACK")
                return False, "Бой не найден.", None, None
            state = self._row_to_state(row)
            if state.status != "active":
                conn.execute("ROLLBACK")
                return False, "Бой не активен.", None, None
            if _current_turn_token(state) != f"p:{user_id}":
                conn.execute("ROLLBACK")
                return False, "⏳ Сейчас не ваш ход!", None, None
            p = _find_participant(state, user_id)
            if p is None or p.max_ram <= 0:
                conn.execute("ROLLBACK")
                return False, "У персонажа нет кибердеки.", None, None
            if p.deck_reloaded:
                conn.execute("ROLLBACK")
                return False, "Перезагрузка деки доступна только 1 раз за бой.", None, None
            gain = r.randint(2, 3)
            old_r = p.ram
            p.ram = min(p.max_ram, p.ram + gain)
            p.deck_reloaded = True
            p.suppressed = False
            state.view_mode = "main"
            state.combat_log.append(
                f"🔄 <b>{html.escape(p.name)}</b> перезагружает деку (+{p.ram - old_r} RAM → {p.ram}/{p.max_ram})."
            )
            _trigger_companion_drone(state, p, char_store, r)
            bleed_updates = _advance_turn_and_check_victory(state)
            self._save_state(conn, state)
            conn.execute("COMMIT")
            _apply_bleed_updates(char_store, bleed_updates)
            text, kb = render_encounter_message(state, char_store)
            return True, f"🔄 Дека перезагружена (+{p.ram - old_r} RAM)!", text, kb
        finally:
            conn.close()

    def hack_enemy(
        self,
        encounter_id: str,
        user_id: int,
        script_key: str,
        char_store: CharacterStore,
        rng: random.Random | None = None,
    ) -> tuple[bool, str, str | None, list[list[tuple[str, str]]] | None]:
        meta = HACK_SCRIPTS.get(script_key)
        if meta is None:
            return False, "Неизвестный скрипт.", None, None
        stitle, rcost, dmin, dmax, sl_mod, needs_tech, _ = meta
        r = rng or _ENC_RNG
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute(
                "SELECT * FROM encounters WHERE encounter_id = ?", (encounter_id,)
            ).fetchone()
            if row is None:
                conn.execute("ROLLBACK")
                return False, "Бой не найден.", None, None
            state = self._row_to_state(row)
            if state.status != "active":
                conn.execute("ROLLBACK")
                return False, "Бой не активен.", None, None
            if _current_turn_token(state) != f"p:{user_id}":
                conn.execute("ROLLBACK")
                return False, "⏳ Сейчас не ваш ход!", None, None
            p = _find_participant(state, user_id)
            if p is None or p.max_ram <= 0:
                conn.execute("ROLLBACK")
                return False, "У персонажа нет кибердеки.", None, None
            if p.ram < rcost:
                conn.execute("ROLLBACK")
                return False, f"Недостаточно RAM ({p.ram}/{rcost}).", None, None
            char = char_store.get_character(user_id, p.char_id)
            if char is None:
                conn.execute("ROLLBACK")
                return False, "Персонаж не найден.", None, None
            t_idx = state.selected_idx
            if not (0 <= t_idx < len(state.enemies)) or not state.enemies[t_idx].is_alive:
                conn.execute("ROLLBACK")
                return False, "Выберите живую цель.", None, None
            tgt = state.enemies[t_idx]
            dist = get_combat_distance(p.position, tgt.position)
            if not (dmin <= dist <= dmax):
                conn.execute("ROLLBACK")
                return False, f"Цель вне дистанции скрипта (d{dist}, нужно d{dmin}..d{dmax}).", None, None
            is_tech = _is_mechanical_enemy(tgt)
            is_cyborg = _is_cyborg_enemy(tgt)
            if script_key == "short_circuit":
                if not (is_tech or is_cyborg):
                    conn.execute("ROLLBACK")
                    return False, "Замыкание работает только по технике, дронам, мехам или киборгам.", None, None
            elif needs_tech and not is_tech:
                conn.execute("ROLLBACK")
                return False, "Этот скрипт работает только по технике/дронам/мехам.", None, None
            if script_key == "hijack" and tgt.role == "boss":
                conn.execute("ROLLBACK")
                return False, "Ледокол-защита босса блокирует Перехват!", None, None
            if script_key == "hijack" and tgt.hijack_used:
                conn.execute("ROLLBACK")
                return False, "Перехват уже применялся к этой цели в этом бою.", None, None

            base_sl = 14 if ("мех" in tgt.name.lower() or tgt.role == "boss") else (11 if is_tech else 13)
            sl = base_sl + sl_mod
            h_inj = get_injury_debuffs(char.injuries)
            h_sup = (-2 + h_inj.suppress_extra_pen) if p.suppressed else 0
            int_mod = get_effective_intellect(char) + p.deck_bonus + h_sup
            roll = roll_expression(f"1d20{int_mod:+d}" if int_mod != 0 else "1d20", rng=r)
            p.ram = max(0, p.ram - rcost)
            state.view_mode = "main"

            if roll.is_d20_fumble or (not roll.is_d20_crit and roll.total < sl):
                fb_note = ""
                if roll.is_d20_fumble:
                    p.ram = max(0, p.ram - 1)
                    p.suppressed = True  # Survives until end of hacker's NEXT turn
                    fb_note = " 💥 Обратная связь: -1 RAM и Подавление!"
                else:
                    p.suppressed = False
                state.combat_log.append(
                    f"📡 <b>{html.escape(p.name)}</b> [{stitle}] → {html.escape(tgt.name)}: провал {roll.total}&lt;СЛ {sl}.{fb_note}"
                )
                alert = f"❌ Взлом провален ({roll.total}<СЛ {sl})"
            else:
                p.suppressed = False
                crit = roll.is_d20_crit
                if script_key == "short_circuit":
                    expr = ("3d4" if is_tech else "2d4") if crit else ("2d4" if is_tech else "1d4+1")
                    dmg = roll_expression(expr, rng=r).total
                    tgt.hp = max(0, tgt.hp - dmg)
                    if crit:
                        tgt.suppressed = True
                    eff_msg = f"-{dmg} HP сквозь КЗ" + (" + Подавление" if crit else "")
                elif script_key == "optic_jam":
                    tgt.suppressed = True
                    tgt.optic_jammed = True
                    is_melee_e = _is_melee_enemy_text(tgt.name.lower(), tgt.trait.lower())
                    if crit and not is_melee_e:
                        tgt.jammed = True
                    jam_note = " + 💥 Клин/сбой систем!" if (crit and not is_melee_e) else ""
                    eff_msg = "Подавление (-2 атк), срыв укрытия/уклонения" + jam_note
                elif script_key == "ping_vuln":
                    tgt.ping_vuln_owner_id = p.user_id
                    tgt.ping_vuln_cycles = 2 if crit else 1
                    eff_msg = f"-2 укл, -1 КЗ ({'2 цикла' if crit else 'до след. хода'})"
                else:  # hijack
                    tgt.hijack_used = True
                    tgt.hijacked_turns = 2 if crit else 1
                    eff_msg = f"перехвачен на {tgt.hijacked_turns} ход(а)!"
                state.combat_log.append(
                    f"📡 <b>{html.escape(p.name)}</b> [{stitle}] → <b>{html.escape(tgt.name)}</b> ({roll.total}≥СЛ {sl}): {eff_msg}"
                )
                if not tgt.is_alive:
                    state.combat_log.append(f"💀 <b>{html.escape(tgt.name)}</b> уничтожен взломом!")
                    char_store.increment_combat_stats(user_id, p.char_id, kills=1)
                alert = f"📡 Успех: {eff_msg}"

            kills_d = _trigger_companion_drone(state, p, char_store, r)
            if kills_d > 0:
                char_store.increment_combat_stats(user_id, p.char_id, kills=kills_d)
            bleed_updates = _advance_turn_and_check_victory(state)
            self._save_state(conn, state)
            conn.execute("COMMIT")
            _apply_bleed_updates(char_store, bleed_updates)
            text, kb = render_encounter_message(state, char_store)
            return True, alert, text, kb
        finally:
            conn.close()

    def execute_enemy_turn(
        self,
        encounter_id: str,
        char_store: CharacterStore,
        rng: random.Random | None = None,
    ) -> tuple[bool, str, str | None, list[list[tuple[str, str]]] | None]:
        r = rng or _ENC_RNG
        state = self.get_encounter(encounter_id)
        if state is None or state.status != "active":
            return False, "Бой не активен.", None, None
        tok = _current_turn_token(state)
        if not tok.startswith("e:"):
            text, kb = render_encounter_message(state, char_store)
            return True, "🔄 Ход врага уже выполнен — экран обновлён.", text, kb
        e_idx = int(tok[2:])
        if not (0 <= e_idx < len(state.enemies)) or not state.enemies[e_idx].is_alive:
            return False, "Враг уже повержен.", None, None
        enemy = state.enemies[e_idx]
        alive_players = [p for p in state.participants if p.is_alive]
        if not alive_players:
            return self.skip_turn(encounter_id, None, char_store, force=True)

        low_ename = enemy.name.lower()
        low_trait = enemy.trait.lower()

        # 0. Hijacked enemy attacks a random alive ally instead of players
        if enemy.hijacked_turns > 0:
            allies = [e for e in state.enemies if e.is_alive and e.idx != enemy.idx]
            conn = self._connect()
            try:
                conn.execute("BEGIN IMMEDIATE")
                row = conn.execute("SELECT * FROM encounters WHERE encounter_id = ?", (encounter_id,)).fetchone()
                if row is None:
                    conn.execute("ROLLBACK")
                    return False, "Бой не найден.", None, None
                state = self._row_to_state(row)
                cur_e = state.enemies[e_idx]
                cur_e.hijacked_turns = max(0, cur_e.hijacked_turns - 1)
                cur_e.suppressed = False
                cur_e.optic_jammed = False
                if allies:
                    ally = r.choice(allies)
                    t_ally = state.enemies[ally.idx]
                    atk_r = roll_expression(cur_e.attack_expr, rng=r)
                    if atk_r.is_d20_crit or (not atk_r.is_d20_fumble and atk_r.total >= t_ally.evasion):
                        dmg_v = max(1, roll_expression(cur_e.damage_expr, rng=r).total)
                        ares = resolve_armor_hit(dmg_v, t_ally.effective_kz, t_ally.armor_durability, t_ally.max_armor_durability)
                        t_ally.armor_durability = ares.new_durability
                        t_ally.hp = max(0, t_ally.hp - ares.hp_damage)
                        state.combat_log.append(
                            f"🤖 <b>{html.escape(cur_e.name)}</b> (взломан!) бьёт {html.escape(t_ally.name)}: -{ares.hp_damage} HP!"
                        )
                    else:
                        state.combat_log.append(
                            f"🤖 <b>{html.escape(cur_e.name)}</b> (взломан!) промахивается по {html.escape(t_ally.name)}."
                        )
                else:
                    state.combat_log.append(f"🤖 <b>{html.escape(cur_e.name)}</b> сбоит от перехвата (пропуск хода).")
                bleed_updates = _advance_turn_and_check_victory(state)
                self._save_state(conn, state)
                conn.execute("COMMIT")
                _apply_bleed_updates(char_store, bleed_updates)
                text, kb = render_encounter_message(state, char_store)
                return True, f"🤖 {enemy.name} перехвачен!", text, kb
            finally:
                conn.close()

        # 0a. Jammed enemy spends 1 turn unjamming / clearing critical glitch
        if enemy.jammed:
            conn = self._connect()
            try:
                conn.execute("BEGIN IMMEDIATE")
                row = conn.execute("SELECT * FROM encounters WHERE encounter_id = ?", (encounter_id,)).fetchone()
                if row is None:
                    conn.execute("ROLLBACK")
                    return False, "Бой не найден.", None, None
                state = self._row_to_state(row)
                cur_e = state.enemies[e_idx]
                cur_e.jammed = False
                cur_e.suppressed = False
                cur_e.optic_jammed = False
                state.combat_log.append(
                    f"🔧 <b>{html.escape(cur_e.name)}</b> тратит ход на устранение клина/сбоя систем."
                )
                bleed_updates = _advance_turn_and_check_victory(state)
                self._save_state(conn, state)
                conn.execute("COMMIT")
                _apply_bleed_updates(char_store, bleed_updates)
                text, kb = render_encounter_message(state, char_store)
                return True, f"🔧 {enemy.name} устраняет клин!", text, kb
            finally:
                conn.close()

        # 0b. EW Operator hacking AI (merc_ew)
        if enemy.ram > 0 and ("рэб" in low_ename or "рэб" in low_trait):
            cyborg_or_mech = [p for p in alive_players if (p.in_mech and p.mech_hp > 0) or p.implant_count >= 2]
            use_sc = enemy.ram >= 2 and bool(cyborg_or_mech)
            htgt = r.choice(cyborg_or_mech) if use_sc else r.choice(alive_players)
            new_ew_pos = enemy.position
            if use_sc and get_combat_distance(new_ew_pos, htgt.position) > 3:
                if new_ew_pos > 0:
                    new_ew_pos -= 1
                else:
                    use_sc = False
            in_live_m = htgt.in_mech and htgt.mech_hp > 0
            sl_base = (14 + htgt.mech_hack_sl) if in_live_m else (13 - htgt.implant_count)
            hroll = roll_expression("1d20+3", rng=r)
            conn = self._connect()
            try:
                conn.execute("BEGIN IMMEDIATE")
                row = conn.execute("SELECT * FROM encounters WHERE encounter_id = ?", (encounter_id,)).fetchone()
                if row is None:
                    conn.execute("ROLLBACK")
                    return False, "Бой не найден.", None, None
                state = self._row_to_state(row)
                cur_e = state.enemies[e_idx]
                cur_e.position = new_ew_pos
                cur_e.ram = max(0, cur_e.ram - (2 if use_sc else 1))
                cur_e.suppressed = False
                cur_e.optic_jammed = False
                hp_idx = next((i for i, pp in enumerate(state.participants) if pp.user_id == htgt.user_id), -1)
                if hroll.is_d20_fumble or (not hroll.is_d20_crit and hroll.total < sl_base):
                    state.combat_log.append(
                        f"📡 <b>{html.escape(cur_e.name)}</b> взламывает {html.escape(htgt.name)}: провал ({hroll.total}&lt;СЛ {sl_base})."
                    )
                elif hp_idx >= 0:
                    tp = state.participants[hp_idx]
                    if use_sc:
                        is_m = tp.in_mech and tp.mech_hp > 0
                        hdmg = roll_expression("2d4" if is_m else "1d4+1", rng=r).total
                        if is_m and tp.mech_anti_emp > 0:
                            hdmg = max(1, hdmg // 2)
                        if is_m:
                            tp.mech_hp = max(0, tp.mech_hp - hdmg)
                            if tp.mech_hp <= 0:
                                tp.in_mech = False
                                tp.suppressed = True
                                char_store.set_mech_hp_pb(tp.user_id, tp.char_id, 0, 0)
                            else:
                                char_store.set_mech_hp_pb(tp.user_id, tp.char_id, tp.mech_hp, tp.mech_pb)
                        else:
                            tp.hp = max(0, tp.hp - hdmg)
                            char_store.update_field(tp.user_id, tp.char_id, "hp", tp.hp)
                        state.combat_log.append(
                            f"📡 <b>{html.escape(cur_e.name)}</b> [Замыкание] → <b>{html.escape(tp.name)}</b> ({hroll.total}≥СЛ {sl_base}): -{hdmg} HP сквозь КЗ!"
                        )
                    else:
                        tp.suppressed = True
                        tp.in_cover = False
                        state.combat_log.append(
                            f"📡 <b>{html.escape(cur_e.name)}</b> [Сбой оптики] → <b>{html.escape(tp.name)}</b> ({hroll.total}≥СЛ {sl_base}): Подавление и срыв укрытия!"
                        )
                bleed_updates = _advance_turn_and_check_victory(state)
                self._save_state(conn, state)
                conn.execute("COMMIT")
                _apply_bleed_updates(char_store, bleed_updates)
                text, kb = render_encounter_message(state, char_store)
                return True, f"📡 Ход {enemy.name} выполнен!", text, kb
            finally:
                conn.close()

        # 1. Automated Medic trait: heal most injured alive ally (+4 HP) once per combat
        if not enemy.trait_used and ("медик" in low_ename or "лечит союзника" in low_trait):
            wounded_allies = [e for e in state.enemies if e.is_alive and e.hp < e.max_hp]
            if wounded_allies:
                ally = min(wounded_allies, key=lambda a: a.hp / max(1, a.max_hp))
                conn = self._connect()
                try:
                    conn.execute("BEGIN IMMEDIATE")
                    row = conn.execute(
                        "SELECT * FROM encounters WHERE encounter_id = ?", (encounter_id,)
                    ).fetchone()
                    if row is None:
                        conn.execute("ROLLBACK")
                        return False, "Бой не найден.", None, None
                    state = self._row_to_state(row)
                    state.enemies[e_idx].suppressed = False
                    state.enemies[e_idx].trait_used = True
                    t_ally = state.enemies[ally.idx]
                    old_hp = t_ally.hp
                    t_ally.hp = min(t_ally.max_hp, t_ally.hp + 4)
                    healed = t_ally.hp - old_hp
                    msg_med = f"🩹 <b>{html.escape(enemy.name)}</b> лечит <b>{html.escape(t_ally.name)}</b> (+{healed} HP → {t_ally.hp}/{t_ally.max_hp})!"
                    state.combat_log.append(msg_med)
                    bleed_updates = _advance_turn_and_check_victory(state)
                    self._save_state(conn, state)
                    conn.execute("COMMIT")
                    _apply_bleed_updates(char_store, bleed_updates)
                    text, kb = render_encounter_message(state, char_store)
                    return True, f"🩹 {enemy.name}: +{healed} HP ({t_ally.name})", text, kb
                finally:
                    conn.close()

        # 2. Automated Sapper trait: throws Frag (2d6) or EMP if party has Mech or Cyborg (>=2 implants)
        if not enemy.trait_used and ("сапёр" in low_ename or "гранат" in low_trait):
            g_targets = alive_players[:2]
            use_emp_sapper = any((gp.in_mech and gp.mech_hp > 0) or gp.implant_count >= 2 for gp in alive_players)
            g_results: dict[int, tuple[Character | None, str]] = {}
            emp_notes: dict[int, str] = {}
            if not use_emp_sapper:
                for gp in g_targets:
                    gdmg = max(1, roll_expression("2d6", rng=rng).total)
                    _, amsg, uchar = char_store.apply_incoming_damage_with_armor(
                        gp.user_id, gp.char_id, gdmg, hit_zone="body", damage_source="explosion", rng=r
                    )
                    g_results[gp.user_id] = (uchar, amsg)
            conn = self._connect()
            try:
                conn.execute("BEGIN IMMEDIATE")
                row = conn.execute(
                    "SELECT * FROM encounters WHERE encounter_id = ?", (encounter_id,)
                ).fetchone()
                if row is None:
                    conn.execute("ROLLBACK")
                    return False, "Бой не найден.", None, None
                state = self._row_to_state(row)
                state.enemies[e_idx].suppressed = False
                state.enemies[e_idx].optic_jammed = False
                state.enemies[e_idx].trait_used = True
                g_notes: list[str] = []
                for pi, pp in enumerate(state.participants):
                    if use_emp_sapper and pp.user_id in {gp.user_id for gp in g_targets}:
                        if pp.in_mech and pp.mech_hp > 0:
                            edmg = roll_expression("3d4", rng=r).total
                            if pp.mech_anti_emp > 0:
                                edmg = max(1, edmg // 2)
                            pp.mech_hp = max(0, pp.mech_hp - edmg)
                            pp.suppressed = True
                            if pp.mech_hp <= 0:
                                pp.in_mech = False
                                char_store.set_mech_hp_pb(pp.user_id, pp.char_id, 0, 0)
                                g_notes.append(f"{html.escape(pp.name)}: ⚡-{edmg} меху (РАЗРУШЕН!)")
                            else:
                                char_store.set_mech_hp_pb(pp.user_id, pp.char_id, pp.mech_hp, pp.mech_pb)
                                g_notes.append(f"{html.escape(pp.name)}: ⚡-{edmg} меху")
                        elif pp.implant_count >= 2:
                            edmg = roll_expression("1d6", rng=r).total
                            burn = r.randint(1, 2) if pp.ram > 0 else 0
                            pp.ram = max(0, pp.ram - burn)
                            pp.hp = max(0, pp.hp - edmg)
                            pp.suppressed = True
                            char_store.update_field(pp.user_id, pp.char_id, "hp", pp.hp)
                            burn_s = f", -{burn} RAM" if burn else ""
                            g_notes.append(f"{html.escape(pp.name)}: ⚡-{edmg} HP сквозь КЗ{burn_s}")
                        else:
                            edmg = max(1, roll_expression("2d4", rng=r).total // 2)
                            _, amsg, uchar = char_store.apply_incoming_damage_with_armor(
                                pp.user_id, pp.char_id, edmg, hit_zone="body", damage_source="explosion", rng=r
                            )
                            if uchar is not None:
                                pp.hp = uchar.hp
                                char_store.update_field(pp.user_id, pp.char_id, "hp", pp.hp)
                            g_notes.append(f"{html.escape(pp.name)}: ⚡-{edmg} (шок)")
                    elif pp.user_id in g_results:
                        uchar, amsg = g_results[pp.user_id]
                        if uchar is not None:
                            lost = max(0, pp.hp - uchar.hp)
                            state.participants[pi] = _participant_from_char(
                                pp.user_id,
                                uchar,
                                initiative=pp.initiative,
                                attack_buff=pp.attack_buff,
                                suppressed=pp.suppressed,
                                in_cover=pp.in_cover,
                                jammed_weapons=pp.jammed_weapons,
                                position=pp.position,
                                moved_this_turn=pp.moved_this_turn,
                                knocked_down=pp.knocked_down,
                                in_mech=pp.in_mech,
                                ram=pp.ram,
                                deck_reloaded=pp.deck_reloaded,
                                first_atk_used_round=pp.first_atk_used_round,
                                mech_hp_override=pp.mech_hp if pp.in_mech else None,
                                mech_pb_override=pp.mech_pb if pp.in_mech else None,
                                drone_hp_override=pp.drone_hp,
                                drone_charges_override=pp.drone_charges,
                            )
                            res_lbl = "рикошет" if "Рикошет" in amsg else f"-{lost}HP"
                            g_notes.append(f"{html.escape(pp.name)}: {res_lbl}")
                g_kind = "ЭМИ-гранату" if use_emp_sapper else "гранату"
                state.combat_log.append(
                    f"💣 <b>{html.escape(enemy.name)}</b> бросил {g_kind}: " + "; ".join(g_notes)
                )
                bleed_updates = _advance_turn_and_check_victory(state)
                self._save_state(conn, state)
                conn.execute("COMMIT")
                _apply_bleed_updates(char_store, bleed_updates)
                if state.status == "defeat" and char_store is not None:
                    for pp in state.participants:
                        char_store.increment_combat_stats(pp.user_id, pp.char_id, fights=1)
                text, kb = render_encounter_message(state, char_store)
                return True, f"💣 {enemy.name} бросил гранату!", text, kb
            finally:
                conn.close()

        # Enemy frontline AI positioning & weighted target selection (vanguard tanks more fire)
        enemy_src = "melee" if _is_melee_enemy_text(low_ename, low_trait) else "ranged"
        new_enemy_pos = enemy.position
        if enemy_src == "melee" or any(kw in low_ename for kw in ("разведчик", "дробовик", "мех")):
            if new_enemy_pos > 0:
                new_enemy_pos -= 1
        elif "снайпер" in low_ename:
            if new_enemy_pos < 2 and any(p.position == 0 for p in alive_players):
                new_enemy_pos += 1
        enemy.position = new_enemy_pos

        if enemy_src == "melee":
            has_p_vanguard = any(p.position == 0 for p in alive_players)
            melee_pool = [
                p
                for p in alive_players
                if get_combat_distance(enemy.position, p.position) <= 1
                and (not has_p_vanguard or p.position == 0)
            ]
            if not melee_pool:
                conn = self._connect()
                try:
                    conn.execute("BEGIN IMMEDIATE")
                    row = conn.execute(
                        "SELECT * FROM encounters WHERE encounter_id = ?", (encounter_id,)
                    ).fetchone()
                    if row is None:
                        conn.execute("ROLLBACK")
                        return False, "Бой не найден.", None, None
                    state = self._row_to_state(row)
                    state.enemies[e_idx].suppressed = False
                    state.enemies[e_idx].position = enemy.position
                    state.combat_log.append(
                        f"🏃 <b>{html.escape(enemy.name)}</b> сближается в Авангард (цель вне дистанции ближнего боя)."
                    )
                    bleed_updates = _advance_turn_and_check_victory(state)
                    self._save_state(conn, state)
                    conn.execute("COMMIT")
                    _apply_bleed_updates(char_store, bleed_updates)
                    text, kb = render_encounter_message(state, char_store)
                    return True, f"🏃 {enemy.name} сближается!", text, kb
                finally:
                    conn.close()
            p_pool = melee_pool
        else:
            p_pool = alive_players

        # Target weights: 5 for Mech in Vanguard, 3 for Vanguard, 2 for Center, 1 for Rear, 1 for Drone
        target_candidates: list[tuple[str, EncounterParticipant]] = []
        target_weights: list[int] = []
        for p in p_pool:
            w = 5 if (p.in_mech and p.mech_hp > 0 and p.mech_class in ("suit", "light_mech") and p.position == 0) else (3 if p.position == 0 else (2 if p.position == 1 else 1))
            target_candidates.append(("player", p))
            target_weights.append(w)
        if enemy_src != "melee":
            for p in alive_players:
                if p.drone_hp > 0:
                    target_candidates.append(("drone", p))
                    target_weights.append(1)
        tgt_kind, target_p = r.choices(target_candidates, weights=target_weights, k=1)[0]
        e_dist = get_combat_distance(enemy.position, target_p.position)
        e_dist_mod = _get_enemy_distance_mod(enemy, e_dist)
        has_commander = any(
            al.is_alive and al.idx != enemy.idx and "координирует" in al.trait.lower()
            for al in state.enemies
        )
        atk_mod = enemy.total_attack_mod + e_dist_mod + (1 if has_commander else 0) - (2 if enemy.suppressed else 0)
        atk_expr = f"1d20+{atk_mod}" if atk_mod > 0 else (f"1d20{atk_mod}" if atk_mod < 0 else "1d20")
        atk_res = roll_expression(atk_expr, rng=rng)

        if tgt_kind == "drone":
            drone_eva = 13
            hit_d = atk_res.is_d20_crit or (not atk_res.is_d20_fumble and atk_res.total >= drone_eva)
            dmg_d = max(1, roll_expression(enemy.damage_expr, rng=r).total) if hit_d else 0
            conn = self._connect()
            try:
                conn.execute("BEGIN IMMEDIATE")
                row = conn.execute("SELECT * FROM encounters WHERE encounter_id = ?", (encounter_id,)).fetchone()
                if row is None:
                    conn.execute("ROLLBACK")
                    return False, "Бой не найден.", None, None
                state = self._row_to_state(row)
                state.enemies[e_idx].suppressed = False
                state.enemies[e_idx].optic_jammed = False
                state.enemies[e_idx].position = enemy.position
                dp = _find_participant(state, target_p.user_id)
                if dp is not None and hit_d:
                    dp.drone_hp = max(0, dp.drone_hp - dmg_d)
                    ds = f"💥 {atk_res.total}≥{drone_eva}: -{dmg_d} HP дрону ({dp.drone_hp}/{dp.drone_max_hp})" + (" 💀 СБИТ!" if dp.drone_hp <= 0 else "")
                else:
                    ds = f"💨 {atk_res.total}&lt;{drone_eva}: промах по дрону!"
                state.combat_log.append(f"👾 <b>{html.escape(enemy.name)}</b> → 🛸 <b>{html.escape(target_p.drone_name)}</b>: {ds}")
                bleed_updates = _advance_turn_and_check_victory(state)
                self._save_state(conn, state)
                conn.execute("COMMIT")
                _apply_bleed_updates(char_store, bleed_updates)
                text, kb = render_encounter_message(state, char_store)
                return True, f"👾 {enemy.name} атакует дрона!", text, kb
            finally:
                conn.close()

        has_vanguard_mech = any(
            ap.is_alive and ap.in_mech and ap.mech_hp > 0 and ap.mech_class in ("suit", "light_mech") and ap.position == 0 and ap.user_id != target_p.user_id
            for ap in alive_players
        )
        behind_mech_bonus = 1 if (has_vanguard_mech and target_p.position > 0) else 0
        eff_target_eva = target_p.evasion + behind_mech_bonus
        hit = atk_res.is_d20_crit or (not atk_res.is_d20_fumble and atk_res.total >= eff_target_eva)
        applies_suppression = (
            not atk_res.is_d20_fumble
            and ("пулемёт" in low_ename or "турель" in low_ename or "подавл" in low_trait)
        )

        updated_char = None
        hit_summary = ""
        knockdown_cover = False
        mech_ejected = False
        new_mech_hp = target_p.mech_hp
        new_mech_pb = target_p.mech_pb
        target_inj = get_injury_debuffs(target_p.injuries)

        if hit and target_p.in_mech and target_p.mech_hp > 0:
            dmg_val = max(1, roll_expression(enemy.damage_expr, rng=rng).total)
            if atk_res.is_d20_crit:
                dmg_val += 2
            ares_m = resolve_armor_hit(dmg_val, target_p.mech_kz, target_p.mech_pb, target_p.mech_max_pb)
            new_mech_pb = ares_m.new_durability
            if ares_m.ricochet:
                hit_summary = f"🛡 {atk_res.total}≥{eff_target_eva} [Мех]: рикошет (0 HP, урон {dmg_val}, ПБ {new_mech_pb})!"
                char_store.set_mech_hp_pb(target_p.user_id, target_p.char_id, new_mech_hp, new_mech_pb)
            else:
                raw_m_dmg = ares_m.hp_damage
                if raw_m_dmg >= target_p.mech_hp:
                    excess = raw_m_dmg - target_p.mech_hp
                    new_mech_hp = 0
                    new_mech_pb = 0
                    mech_ejected = True
                    pilot_spill = min(4, excess // 2)
                    applies_suppression = True
                    char_store.set_mech_hp_pb(target_p.user_id, target_p.char_id, 0, 0)
                    if pilot_spill > 0:
                        new_p_hp = max(0, target_p.hp - pilot_spill)
                        updated_char = char_store.update_field(target_p.user_id, target_p.char_id, "hp", new_p_hp)
                    hit_summary = f"💥 {atk_res.total}≥{eff_target_eva} [Мех]: -{target_p.mech_hp} HP — 🤖 МЕХ РАЗРУШЕН! Катапульта (-{pilot_spill} HP пилоту)!"
                else:
                    new_mech_hp = target_p.mech_hp - raw_m_dmg
                    char_store.set_mech_hp_pb(target_p.user_id, target_p.char_id, new_mech_hp, new_mech_pb)
                    hit_summary = f"💥 {atk_res.total}≥{eff_target_eva} [Мех]: -{raw_m_dmg} HP меху ({new_mech_hp}/{target_p.mech_max_hp}, ПБ {new_mech_pb})!"
        elif hit:
            dmg_val = max(1, roll_expression(enemy.damage_expr, rng=rng).total)
            if atk_res.is_d20_crit:
                dmg_val += 2
            head_chance = 0.20
            hit_zone = "head" if (atk_res.is_d20_crit or r.random() < head_chance) else "body"
            _, armor_msg, updated_char = char_store.apply_incoming_damage_with_armor(
                target_p.user_id,
                target_p.char_id,
                dmg_val,
                hit_zone=hit_zone,
                damage_source=enemy_src,
                is_crit=atk_res.is_d20_crit,
                rng=r,
            )
            zone_note = " 🪖 (в голову)" if hit_zone == "head" else ""
            lost_hp = 0
            if "Рикошет" in armor_msg:
                hit_summary = f"🛡 {atk_res.total}≥{eff_target_eva}{zone_note}: рикошет (0 HP, урон {dmg_val})!"
            else:
                lost_hp = max(0, target_p.hp - (updated_char.hp if updated_char is not None else target_p.hp))
                hit_summary = f"💥 {atk_res.total}≥{eff_target_eva}{zone_note}: -{lost_hp} HP (бросок {dmg_val})!"
            if hit_zone == "head" and target_inj.auto_suppress_head_hit:
                applies_suppression = True
            if target_inj.knockdown_on_big_miss and lost_hp >= 5 and updated_char is not None:
                str_mod = updated_char.stats.get("Сила", 0) + target_inj.str_save_pen
                kd_roll = roll_expression(f"1d20{str_mod:+d}" if str_mod != 0 else "1d20", rng=r)
                if kd_roll.is_d20_fumble or (not kd_roll.is_d20_crit and kd_roll.total < 12):
                    knockdown_cover = True
                    hit_summary += f" 🦶 Сбит с ног (Сил {kd_roll.total}&lt;12)!"
            if "\n• 🩻" in armor_msg:
                inj_line = armor_msg.split("\n• ", 1)[1]
                hit_summary += f"\n    {inj_line}"
        else:
            hit_summary = f"💨 {atk_res.total}&lt;{eff_target_eva}: промах!"
        if applies_suppression:
            hit_summary += " ⚠️ Подавление!"

        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute(
                "SELECT * FROM encounters WHERE encounter_id = ?", (encounter_id,)
            ).fetchone()
            if row is None:
                conn.execute("ROLLBACK")
                return False, "Бой не найден.", None, None
            state = self._row_to_state(row)
            state.enemies[e_idx].suppressed = False
            state.enemies[e_idx].optic_jammed = False
            state.enemies[e_idx].position = enemy.position
            for pi, pp in enumerate(state.participants):
                if pp.user_id == target_p.user_id:
                    new_sup = pp.suppressed or applies_suppression
                    new_cov = False if knockdown_cover else pp.in_cover
                    new_kd = pp.knocked_down or knockdown_cover
                    new_in_mech = False if mech_ejected else pp.in_mech
                    if updated_char is not None:
                        state.participants[pi] = _participant_from_char(
                            pp.user_id,
                            updated_char,
                            initiative=pp.initiative,
                            attack_buff=pp.attack_buff,
                            suppressed=new_sup,
                            in_cover=new_cov,
                            jammed_weapons=pp.jammed_weapons,
                            position=pp.position,
                            moved_this_turn=pp.moved_this_turn,
                            knocked_down=new_kd,
                            in_mech=new_in_mech,
                            ram=pp.ram,
                            deck_reloaded=pp.deck_reloaded,
                            first_atk_used_round=pp.first_atk_used_round,
                            mech_hp_override=new_mech_hp if new_in_mech else 0,
                            mech_pb_override=new_mech_pb if new_in_mech else 0,
                            drone_hp_override=pp.drone_hp,
                            drone_charges_override=pp.drone_charges,
                        )
                        hit_summary += f" (HP {updated_char.hp}/{updated_char.max_hp})"
                    else:
                        pp.suppressed = new_sup
                        pp.knocked_down = new_kd
                        pp.in_mech = new_in_mech
                        pp.mech_hp = new_mech_hp
                        pp.mech_pb = new_mech_pb
                        if knockdown_cover:
                            pp.in_cover = False
                    break
            state.combat_log.append(
                f"👾 <b>{html.escape(enemy.name)}</b> → <b>{html.escape(target_p.name)}</b>: {hit_summary}"
            )
            bleed_updates = _advance_turn_and_check_victory(state)
            self._save_state(conn, state)
            conn.execute("COMMIT")
            _apply_bleed_updates(char_store, bleed_updates)
            if state.status == "defeat" and char_store is not None:
                for pp in state.participants:
                    char_store.increment_combat_stats(pp.user_id, pp.char_id, fights=1)
                    char_store.clear_active_effects(pp.user_id, pp.char_id)
            text, kb = render_encounter_message(state, char_store)
            return True, f"👾 {enemy.name}: {hit_summary}".replace("&lt;", "<"), text, kb
        finally:
            conn.close()

    def skip_turn(
        self,
        encounter_id: str,
        user_id: int | None,
        char_store: CharacterStore | None,
        force: bool = False,
    ) -> tuple[bool, str, str | None, list[list[tuple[str, str]]] | None]:
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute(
                "SELECT * FROM encounters WHERE encounter_id = ?", (encounter_id,)
            ).fetchone()
            if row is None:
                conn.execute("ROLLBACK")
                return False, "Бой не найден.", None, None
            state = self._row_to_state(row)
            tok = _current_turn_token(state)
            if not force and tok.startswith("p:") and user_id is not None and tok != f"p:{user_id}":
                conn.execute("ROLLBACK")
                return False, "⏳ Сейчас не ваш ход!", None, None
            state.view_mode = "main"
            if tok.startswith("p:"):
                sp = _find_participant(state, int(tok[2:]))
                if sp is not None:
                    sp.suppressed = False
                    _trigger_companion_drone(state, sp, char_store, _ENC_RNG)
            state.combat_log.append("⏭ Ход передан далее.")
            bleed_updates = _advance_turn_and_check_victory(state)
            self._save_state(conn, state)
            conn.execute("COMMIT")
            _apply_bleed_updates(char_store, bleed_updates)
            text, kb = render_encounter_message(state, char_store)
            return True, "⏭ Следующий ход", text, kb
        finally:
            conn.close()

    def cycle_adjust_target(
        self, encounter_id: str, char_store: CharacterStore | None
    ) -> tuple[bool, str, str | None, list[list[tuple[str, str]]] | None]:
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute(
                "SELECT * FROM encounters WHERE encounter_id = ?", (encounter_id,)
            ).fetchone()
            if row is None:
                conn.execute("ROLLBACK")
                return False, "Бой не найден.", None, None
            state = self._row_to_state(row)
            tokens = [f"e:{e.idx}" for e in state.enemies] + [f"p:{p.user_id}" for p in state.participants]
            if not tokens:
                conn.execute("ROLLBACK")
                return False, "Нет целей.", None, None
            cur = state.adjust_target or f"e:{state.selected_idx}"
            next_idx = (tokens.index(cur) + 1) % len(tokens) if cur in tokens else 0
            state.adjust_target = tokens[next_idx]
            self._save_state(conn, state)
            conn.execute("COMMIT")
            text, kb = render_encounter_message(state, char_store)
            return True, "🔧 Цель правки переключена", text, kb
        finally:
            conn.close()

    def adjust_selected_unit(
        self,
        encounter_id: str,
        field: str,
        delta: int,
        char_store: CharacterStore,
    ) -> tuple[bool, str, str | None, list[list[tuple[str, str]]] | None]:
        state = self.get_encounter(encounter_id)
        if state is None:
            return False, "Бой не найден.", None, None
        tok = state.adjust_target or f"e:{state.selected_idx}"

        updated_char: Character | None = None
        part_uid = 0
        if tok.startswith("p:") and tok[2:].lstrip("-").isdigit():
            part_uid = int(tok[2:])
            p = _find_participant(state, part_uid)
            if p is None:
                return False, "Игрок не найден.", None, None
            if field == "hp":
                ch_cur = char_store.get_character(part_uid, p.char_id)
                if ch_cur is None:
                    return False, "Персонаж не найден.", None, None
                new_hp = max(0, min(ch_cur.max_hp, ch_cur.hp + delta))
                updated_char = char_store.update_field(part_uid, p.char_id, "hp", new_hp)
                alert = f"❤️ {p.name}: {ch_cur.hp} → {new_hp}/{ch_cur.max_hp} HP"
            else:
                ok_a, alert, updated_char = char_store.adjust_armor_durability(part_uid, p.char_id, delta)
                if not ok_a:
                    return False, alert, None, None
        else:
            alert = ""

        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute(
                "SELECT * FROM encounters WHERE encounter_id = ?", (encounter_id,)
            ).fetchone()
            if row is None:
                conn.execute("ROLLBACK")
                return False, "Бой не найден.", None, None
            state = self._row_to_state(row)
            if updated_char is not None:
                for pi, pp in enumerate(state.participants):
                    if pp.user_id == part_uid:
                        state.participants[pi] = _participant_from_char(
                            pp.user_id,
                            updated_char,
                            initiative=pp.initiative,
                            attack_buff=pp.attack_buff,
                            suppressed=pp.suppressed,
                            in_cover=pp.in_cover,
                            jammed_weapons=pp.jammed_weapons,
                            position=pp.position,
                            moved_this_turn=pp.moved_this_turn,
                        )
                        break
            elif tok.startswith("e:") and tok[2:].isdigit():
                ei = int(tok[2:])
                if not (0 <= ei < len(state.enemies)):
                    conn.execute("ROLLBACK")
                    return False, "Враг не найден.", None, None
                en = state.enemies[ei]
                if field == "hp":
                    old_v = en.hp
                    en.hp = max(0, min(en.max_hp, en.hp + delta))
                    alert = f"❤️ {en.name}: {old_v} → {en.hp}/{en.max_hp} HP"
                else:
                    if en.max_armor_durability <= 0:
                        conn.execute("ROLLBACK")
                        return False, "У врага нет прочной брони.", None, None
                    old_d = en.armor_durability
                    en.armor_durability = max(0, min(en.max_armor_durability, en.armor_durability + delta))
                    alert = f"🛡 {en.name}: ПБ {old_d} → {en.armor_durability}/{en.max_armor_durability}"
                if not any(e.is_alive for e in state.enemies) and state.status == "active":
                    state.status = "victory"
                    state.combat_log.append("🏆 <b>Все враги повержены! Нажмите «🏁 Завершить бой».</b>")

            self._save_state(conn, state)
            conn.execute("COMMIT")
            text, kb = render_encounter_message(state, char_store)
            return True, alert, text, kb
        finally:
            conn.close()

    def finish_combat(
        self, encounter_id: str, char_store: CharacterStore | None = None
    ) -> tuple[bool, str, str | None, list[list[tuple[str, str]]] | None]:
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute(
                "SELECT * FROM encounters WHERE encounter_id = ?", (encounter_id,)
            ).fetchone()
            if row is None:
                conn.execute("ROLLBACK")
                return False, "Бой не найден.", None, None
            state = self._row_to_state(row)
            if any(e.is_alive for e in state.enemies):
                conn.execute("ROLLBACK")
                return False, "Сначала победите всех врагов!", None, None
            state.status = "finished"
            state.view_mode = "main"
            state.combat_log.append("🏁 <b>Бой официально завершён.</b>")
            self._save_state(conn, state)
            conn.execute("COMMIT")
            if char_store is not None:
                for pp in state.participants:
                    char_store.increment_combat_stats(pp.user_id, pp.char_id, fights=1)
                    char_store.clear_active_effects(pp.user_id, pp.char_id)
            text, kb = render_encounter_message(state, char_store)
            return True, "🏁 Бой завершён! Можно забрать трофеи.", text, kb
        finally:
            conn.close()

    def spawn_loot_drop(
        self,
        encounter_id: str,
        drop_store: LootDropStore,
        rng: random.Random | None = None,
    ) -> tuple[bool, str, str | None, list[list[tuple[str, str]]] | None, str | None, list[list[tuple[str, str]]] | None]:
        """Create a one-time clickable LootDropStore entry for this encounter.

        Uses enemy-specific trophy pools (without location attachment).
        """
        r = rng or _ENC_RNG
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute(
                "SELECT * FROM encounters WHERE encounter_id = ?", (encounter_id,)
            ).fetchone()
            if row is None:
                conn.execute("ROLLBACK")
                return False, "Бой не найден или устарел.", None, None, None, None
            state = self._row_to_state(row)
            if state.loot_dropped:
                conn.execute("ROLLBACK")
                return False, "🎁 Трофеи за этот бой уже выданы!", None, None, None, None
            state.loot_dropped = True
            state.combat_log.append("🎁 <b>Трофеи сгенерированы.</b>")
            self._save_state(conn, state)
            conn.execute("COMMIT")
        finally:
            conn.close()

        d_icon, d_name, _, loot_mod = DIFFICULTIES.get(state.difficulty, DIFFICULTIES["medium"])
        f_icon, f_name = FACTIONS.get(state.resolved_faction, FACTIONS["random"])
        base_count = {"easy": 2, "medium": 3, "hard": 4, "deadly": 5}.get(state.difficulty, 3)
        count = min(8, base_count + max(0, (state.party_size - 1) // 2))

        if state.resolved_faction == "mixed":
            pool: list[tuple[str, Rarity, str, int, tuple[str, ...], dict[str, object]]] = []
            for fk in ("mercs", "drones", "mechs"):
                pool.extend(_ENEMY_TROPHY_POOLS[fk])
        else:
            pool = list(_ENEMY_TROPHY_POOLS.get(state.resolved_faction, _ENEMY_TROPHY_POOLS["mercs"]))

        tier_weights = {
            Rarity.COMMON: max(10, 50 - loot_mod * 12),
            Rarity.RARE: max(15, 32 + loot_mod * 5),
            Rarity.EPIC: max(4, 14 + loot_mod * 6),
            Rarity.LEGENDARY: max(1, 4 + max(0, loot_mod) * 3),
        }
        weighted_items: list[tuple[str, Rarity, str, int, tuple[str, ...], dict[str, object]]] = []
        for _ in range(count):
            available_tiers = list({it[1] for it in pool})
            w_list = [tier_weights.get(t, 10) for t in available_tiers]
            chosen_tier = r.choices(available_tiers, weights=w_list, k=1)[0]
            tier_pool = [it for it in pool if it[1] == chosen_tier]
            weighted_items.append(r.choice(tier_pool))

        header_html = (
            f"🎁 <b>Трофеи с противников</b> — {d_icon} <b>{d_name}</b> • {f_icon} <b>{f_name}</b>"
        )
        item_dicts = [
            {
                **it_extra,
                "name": it_name,
                "rarity": it_rarity.value,
                "condition": it_cond,
                "price": it_price,
                "tags": list(it_tags),
            }
            for it_name, it_rarity, it_cond, it_price, it_tags, it_extra in weighted_items
        ]
        drop_id = drop_store.create_drop(header_html, item_dicts)

        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute(
                "SELECT * FROM encounters WHERE encounter_id = ?", (encounter_id,)
            ).fetchone()
            if row is not None:
                state = self._row_to_state(row)
                state.loot_drop_id = drop_id
                self._save_state(conn, state)
            conn.execute("COMMIT")
        finally:
            conn.close()

        loot_html, loot_kb = render_loot_drop_message(drop_id, header_html, item_dicts)
        enc_text, enc_kb = render_encounter_message(state)
        return True, "🎁 Трофеи сгенерированы!", enc_text, enc_kb, loot_html, loot_kb


@dataclass(frozen=True)
class EncounterCallbackOutcome:
    ok: bool
    alert_text: str
    edit_text: str | None = None
    edit_kb: list[list[tuple[str, str]]] | None = None
    extra_msg_text: str | None = None
    extra_msg_kb: list[list[tuple[str, str]]] | None = None
    notify_user_id: int | None = None
    notify_text: str | None = None


def build_encounter_inline_entries(
    enc_store: EncounterStore, owner_id: int, raw_args: str = ""
) -> list[tuple[str, str, str, list[list[tuple[str, str]]]]]:
    """Build inline query articles for encounter presets or a custom query."""
    entries: list[tuple[str, str, str, list[list[tuple[str, str]]]]] = []
    if raw_args.strip():
        diff, party, faction, comp = parse_encounter_query(raw_args)
        st = enc_store.create_encounter(owner_id, diff, party, faction, comp)
        text, kb = render_encounter_message(st)
        d_icon, d_name, _, _ = DIFFICULTIES[st.difficulty]
        f_icon, f_name = FACTIONS[st.resolved_faction]
        entries.append(
            (
                f"⚔️ Бой: {d_icon} {d_name} ({f_icon} {f_name}, отряд {st.party_size})",
                ", ".join(f"{e.name} ({e.hp} HP)" for e in st.enemies),
                text,
                kb,
            )
        )
        return entries

    # Default presets + interactive constructor
    cfg_text, cfg_kb = render_constructor_message()
    entries.append(
        (
            "⚙️ Конструктор боевого столкновения",
            "Выбрать сложность, отряд, фракцию и формат в 2 клика",
            cfg_text,
            cfg_kb,
        )
    )
    presets = (
        ("easy", 1, "random", "auto", "🟢 Лёгкая стычка (1 иг.)"),
        ("medium", 1, "random", "auto", "🟡 Средний бой (1 иг.)"),
        ("hard", 2, "random", "auto", "🔴 Тяжёлый бой (2 иг.)"),
        ("deadly", 2, "random", "boss_guards", "💀 Босс с охраной (2 иг.)"),
    )
    for diff, party, faction, comp, title in presets:
        st = enc_store.create_encounter(owner_id, diff, party, faction, comp)
        text, kb = render_encounter_message(st)
        f_icon, f_name = FACTIONS[st.resolved_faction]
        entries.append(
            (
                title,
                f"{f_icon} {f_name}: " + ", ".join(e.name for e in st.enemies[:3]),
                text,
                kb,
            )
        )
    return entries


def handle_encounter_callback(
    data: str,
    user_id: int,
    enc_store: EncounterStore,
    drop_store: LootDropStore,
    char_store: CharacterStore | None = None,
    can_send_message: bool = True,
) -> EncounterCallbackOutcome:
    """Process any callback starting with ENC_CB_PREFIX ('enc:')."""
    active_cstore = char_store if char_store is not None else CharacterStore(enc_store.db_path)
    payload = data[len(ENC_CB_PREFIX) :]
    parts = payload.split(":")
    action = parts[0] if parts else ""

    def _turn_outcome(
        eid: str,
        ok: bool,
        alert: str,
        text: str | None,
        kb: list[list[tuple[str, str]]] | None,
    ) -> EncounterCallbackOutcome:
        n_uid: int | None = None
        n_txt: str | None = None
        if ok:
            st_now = enc_store.get_encounter(eid)
            if st_now is not None and st_now.status == "active":
                cur_tok = _current_turn_token(st_now)
                if cur_tok.startswith("p:"):
                    cand_uid = int(cur_tok[2:])
                    if cand_uid != user_id:
                        ap = _find_participant(st_now, cand_uid)
                        if ap is not None:
                            n_uid = cand_uid
                            n_txt = (
                                f"⚔️ <b>Твой ход в бою!</b> (🔔 Раунд {st_now.round_num})\n"
                                f"🧑 <b>{html.escape(ap.name)}</b> — ❤️ {ap.hp}/{ap.max_hp} HP"
                            )
        return EncounterCallbackOutcome(
            ok, alert, edit_text=text, edit_kb=kb, notify_user_id=n_uid, notify_text=n_txt
        )

    if action == "cfg" and len(parts) == 5:
        _, diff, party_s, faction, comp = parts
        party = int(party_s) if party_s.isdigit() else 1
        text, kb = render_constructor_message(diff, party, faction, comp)
        return EncounterCallbackOutcome(True, "", edit_text=text, edit_kb=kb)

    if action == "go" and len(parts) == 5:
        _, diff, party_s, faction, comp = parts
        party = int(party_s) if party_s.isdigit() else 1
        st = enc_store.create_encounter(user_id, diff, party, faction, comp)
        text, kb = render_encounter_message(st, active_cstore)
        return EncounterCallbackOutcome(True, "⚔️ Столкновение создано!", edit_text=text, edit_kb=kb)

    if action == "addmenu" and len(parts) == 2:
        ok, alert, text, kb = enc_store.set_view_mode(parts[1], "add_enemy", char_store=active_cstore)
        return EncounterCallbackOutcome(ok, alert, edit_text=text, edit_kb=kb)

    if action == "addf" and len(parts) == 3:
        ok, alert, text, kb = enc_store.set_view_mode(
            parts[1], "add_enemy", add_faction=parts[2], char_store=active_cstore
        )
        return EncounterCallbackOutcome(ok, alert, edit_text=text, edit_kb=kb)

    if action == "adde" and len(parts) == 3:
        ok, alert, text, kb = enc_store.add_enemy_template(parts[1], parts[2])
        return EncounterCallbackOutcome(ok, alert, edit_text=text, edit_kb=kb)

    if action == "reme" and len(parts) == 2:
        ok, alert, text, kb = enc_store.remove_last_enemy(parts[1])
        return EncounterCallbackOutcome(ok, alert, edit_text=text, edit_kb=kb)

    if action == "join" and len(parts) == 2:
        ok, alert, text, kb = enc_store.toggle_participant(parts[1], user_id, active_cstore, in_mech=False)
        return EncounterCallbackOutcome(ok, alert, edit_text=text, edit_kb=kb)

    if action == "joinmech" and len(parts) == 2:
        ok, alert, text, kb = enc_store.toggle_participant(parts[1], user_id, active_cstore, in_mech=True)
        return EncounterCallbackOutcome(ok, alert, edit_text=text, edit_kb=kb)

    if action == "hackmenu" and len(parts) == 2:
        st_cur = enc_store.get_encounter(parts[1])
        if st_cur is None:
            return EncounterCallbackOutcome(False, "Бой не найден.")
        if _current_turn_token(st_cur) != f"p:{user_id}":
            return EncounterCallbackOutcome(False, "⏳ Сейчас не ваш ход!")
        ok, alert, text, kb = enc_store.set_view_mode(parts[1], "hack", char_store=active_cstore)
        return EncounterCallbackOutcome(ok, alert, edit_text=text, edit_kb=kb)

    if action == "hack" and len(parts) == 3:
        ok, alert, text, kb = enc_store.hack_enemy(parts[1], user_id, parts[2], active_cstore)
        return _turn_outcome(parts[1], ok, alert, text, kb)

    if action == "deckrel" and len(parts) == 2:
        ok, alert, text, kb = enc_store.reload_deck(parts[1], user_id, active_cstore)
        return _turn_outcome(parts[1], ok, alert, text, kb)

    if action == "start" and len(parts) == 2:
        ok, alert, text, kb = enc_store.start_combat(parts[1], active_cstore)
        return _turn_outcome(parts[1], ok, alert, text, kb)

    if action == "wpn" and len(parts) == 3 and parts[2].isdigit():
        ok, alert, text, kb = enc_store.select_weapon(parts[1], user_id, int(parts[2]), active_cstore)
        return EncounterCallbackOutcome(ok, alert, edit_text=text, edit_kb=kb)

    if action == "move" and len(parts) == 3 and parts[2].lstrip("+-").isdigit():
        ok, alert, text, kb = enc_store.move_participant(parts[1], user_id, int(parts[2]), active_cstore)
        return EncounterCallbackOutcome(ok, alert, edit_text=text, edit_kb=kb)

    if action == "atk" and len(parts) == 3:
        ok, alert, text, kb = enc_store.player_weapon_attack(parts[1], user_id, parts[2], active_cstore)
        return _turn_outcome(parts[1], ok, alert, text, kb)

    if action == "rel" and len(parts) == 2:
        ok, alert, text, kb = enc_store.reload_active_player_weapon(parts[1], user_id, active_cstore)
        return _turn_outcome(parts[1], ok, alert, text, kb)

    if action == "cover" and len(parts) == 2:
        ok, alert, text, kb = enc_store.take_cover(parts[1], user_id, active_cstore)
        return _turn_outcome(parts[1], ok, alert, text, kb)

    if action == "unjam" and len(parts) == 2:
        ok, alert, text, kb = enc_store.unjam_weapon(parts[1], user_id, active_cstore)
        return _turn_outcome(parts[1], ok, alert, text, kb)

    if action == "pouch" and len(parts) == 2:
        st_cur = enc_store.get_encounter(parts[1])
        if st_cur is None:
            return EncounterCallbackOutcome(False, "Бой не найден.")
        if _current_turn_token(st_cur) != f"p:{user_id}":
            return EncounterCallbackOutcome(False, "⏳ Сейчас не ваш ход!")
        ok, alert, text, kb = enc_store.set_view_mode(parts[1], "pouch", char_store=active_cstore)
        return EncounterCallbackOutcome(ok, alert, edit_text=text, edit_kb=kb)

    if action == "usep" and len(parts) == 4 and parts[2].isdigit() and parts[3].isdigit():
        ok, alert, text, kb = enc_store.use_pouch_item(
            parts[1], user_id, int(parts[2]), int(parts[3]), active_cstore
        )
        return _turn_outcome(parts[1], ok, alert, text, kb)

    if action == "eturn" and len(parts) == 2:
        ok, alert, text, kb = enc_store.execute_enemy_turn(parts[1], active_cstore)
        return _turn_outcome(parts[1], ok, alert, text, kb)

    if action == "skip" and len(parts) == 2:
        ok, alert, text, kb = enc_store.skip_turn(parts[1], user_id, active_cstore)
        return _turn_outcome(parts[1], ok, alert, text, kb)

    if action == "adj" and len(parts) == 4 and parts[3].lstrip("+-").isdigit():
        ok, alert, text, kb = enc_store.adjust_selected_unit(
            parts[1], parts[2], int(parts[3]), active_cstore
        )
        return EncounterCallbackOutcome(ok, alert, edit_text=text, edit_kb=kb)

    if action == "adjsw" and len(parts) == 2:
        ok, alert, text, kb = enc_store.cycle_adjust_target(parts[1], active_cstore)
        return EncounterCallbackOutcome(ok, alert, edit_text=text, edit_kb=kb)

    if action == "finish" and len(parts) == 2:
        ok, alert, text, kb = enc_store.finish_combat(parts[1], active_cstore)
        return EncounterCallbackOutcome(ok, alert, edit_text=text, edit_kb=kb)

    if action == "sel" and len(parts) == 3 and parts[2].lstrip("-").isdigit():
        ok, alert, text, kb = enc_store.select_enemy(parts[1], int(parts[2]))
        if ok:
            st_cur = enc_store.get_encounter(parts[1])
            if st_cur is not None:
                text, kb = render_encounter_message(st_cur, active_cstore)
        return EncounterCallbackOutcome(ok, alert, edit_text=text, edit_kb=kb)

    if action == "hp" and len(parts) == 3:
        ok, alert, text, kb = enc_store.damage_enemy(parts[1], parts[2])
        return EncounterCallbackOutcome(ok, alert, edit_text=text, edit_kb=kb)

    if action == "hit" and len(parts) == 3 and parts[2].isdigit():
        ok, alert, text, kb = enc_store.hit_enemy_with_armor(parts[1], int(parts[2]))
        return EncounterCallbackOutcome(ok, alert, edit_text=text, edit_kb=kb)

    if action == "turn" and len(parts) == 2:
        ok, alert, text, kb = enc_store.roll_enemy_turns(parts[1])
        return EncounterCallbackOutcome(ok, alert, edit_text=text, edit_kb=kb)

    if action == "init" and len(parts) == 2:
        ok, alert, text, kb = enc_store.roll_initiative(parts[1])
        return EncounterCallbackOutcome(ok, alert, edit_text=text, edit_kb=kb)

    if action == "reroll" and len(parts) == 2:
        ok, alert, text, kb = enc_store.reroll_encounter(parts[1])
        return EncounterCallbackOutcome(ok, alert, edit_text=text, edit_kb=kb)

    if action == "view" and len(parts) == 2:
        ok, alert, text, kb = enc_store.set_view_mode(parts[1], "main", char_store=active_cstore)
        return EncounterCallbackOutcome(ok, alert, edit_text=text, edit_kb=kb)

    if action == "back" and len(parts) == 2:
        st = enc_store.get_encounter(parts[1])
        if st is None:
            return EncounterCallbackOutcome(False, "Бой не найден или устарел.")
        if st.status != "lobby":
            return EncounterCallbackOutcome(False, "Нельзя менять настройки после старта боя!")
        text, kb = render_constructor_message(st.difficulty, st.party_size, st.faction, st.composition)
        return EncounterCallbackOutcome(True, "⚙ Настройки", edit_text=text, edit_kb=kb)

    if action == "loot" and len(parts) == 2:
        ok, alert, enc_text, enc_kb, loot_html, loot_kb = enc_store.spawn_loot_drop(
            parts[1], drop_store
        )
        if ok and not can_send_message and loot_html is not None:
            inline_loot_kb = list(loot_kb or [])
            inline_loot_kb.append([("⚔️ К бою", f"{ENC_CB_PREFIX}view:{parts[1]}")])
            return EncounterCallbackOutcome(
                True,
                alert,
                edit_text=loot_html,
                edit_kb=inline_loot_kb,
            )
        return EncounterCallbackOutcome(
            ok,
            alert,
            edit_text=enc_text,
            edit_kb=enc_kb,
            extra_msg_text=loot_html,
            extra_msg_kb=loot_kb,
        )

    return EncounterCallbackOutcome(False, "Некорректная кнопка боя.")
