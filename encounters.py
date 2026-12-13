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
    boost_burst_damage_expr,
    boost_headshot_damage_expr,
    calc_evasion,
    dump_injuries,
    effective_armor_kz,
    format_injuries_compact,
    format_weapon_accuracy_display,
    get_active_effects_totals,
    get_effective_max_energy,
    get_energy_debuffs,
    get_injury_debuffs,
    has_heavy_armor_equipped,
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
    if tmpl.key == "merc_sniper":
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


def _get_enemy_distance_mod(enemy: "EncounterEnemy", dist: int) -> int:
    low_name = enemy.name.lower()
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
        "Осколочная граната 1 раз за бой (2d6 по зоне)",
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
_ENEMY_TROPHY_POOLS: dict[str, tuple[tuple[str, Rarity, str, int, tuple[str, ...]], ...]] = {
    "mercs": (
        ("Потрёпанный магазин 5.45/5.56", Rarity.COMMON, "Б/у", 35, ("сталь", "оружейный_узел")),
        ("Индивидуальный перевязочный пакет", Rarity.COMMON, "Целое", 40, ("медицина", "ткань")),
        ("Тактические перчатки и подсумок", Rarity.COMMON, "Б/у", 45, ("кевлар", "ткань")),
        ("Кевларовая бронепластина (целая)", Rarity.RARE, "Целое", 140, ("кевлар", "броня")),
        ("Полевая аптечка ЧВК", Rarity.RARE, "Целое", 125, ("медицина", "стимулятор")),
        ("Коллиматорный прицел ЧВК", Rarity.RARE, "Б/у", 155, ("оптика", "оружейный_узел")),
        ("Штурмовой жилет ЧВК (КЗ 4)", Rarity.EPIC, "Б/у", 380, ("кевлар", "титан", "броня")),
        ("Зашифрованный тактический планшет", Rarity.EPIC, "Рабочее", 340, ("электроника", "память")),
        ("Глушитель и ЛЦУ спецназа", Rarity.LEGENDARY, "Отличное", 780, ("титан", "оптика", "оружейный_узел")),
    ),
    "clones": (
        ("Магазин STANAG 5.56 (30 патр.)", Rarity.COMMON, "Стандарт", 40, ("сталь", "оружейный_узел")),
        ("Штатный ИПП Виши", Rarity.COMMON, "Целое", 38, ("медицина", "ткань")),
        ("Тактическая гарнитура Виши", Rarity.COMMON, "Б/у", 50, ("электроника", "пластик")),
        ("Карабин AR-15 (5.56, стандарт Виши)", Rarity.RARE, "Рабочее", 240, ("оружейный_узел", "сталь")),
        ("Унифицированный жилет Виши (КЗ 3)", Rarity.RARE, "Б/у", 175, ("кевлар", "броня")),
        ("Биометрический жетон Клона Виши", Rarity.RARE, "Целое", 110, ("электроника", "память")),
        ("Прицел ACOG 4x (стандарт Виши)", Rarity.EPIC, "Отличное", 360, ("оптика", "оружейный_узел")),
    ),
    "drones": (
        ("Повреждённый сервопривод", Rarity.COMMON, "Под разбор", 42, ("сталь", "механика")),
        ("Промышленная аккумуляторная ячейка", Rarity.COMMON, "Б/у", 48, ("электроника", "энергия")),
        ("Оптический сенсор дрона", Rarity.RARE, "Целое", 135, ("оптика", "электроника")),
        ("Гиростабилизатор турели", Rarity.RARE, "Б/у", 150, ("механика", "сталь")),
        ("Модуль наведения авто-бота", Rarity.EPIC, "Рабочее", 410, ("электроника", "нейрочип")),
        ("Титановая пластина шасси", Rarity.EPIC, "Целое", 430, ("титан", "броня")),
    ),
    "mechs": (
        ("Оплавленный силовой кабель", Rarity.COMMON, "Под разбор", 38, ("медь", "проводка")),
        ("Титановый крепёж сервопривода", Rarity.COMMON, "Целое", 44, ("титан", "крепёж")),
        ("Осколок титановой брони меха", Rarity.RARE, "Под разбор", 160, ("титан", "сталь")),
        ("Силовой гидравлический цилиндр", Rarity.RARE, "Б/у", 190, ("механика", "титан")),
        ("Блок управления автопушкой", Rarity.EPIC, "Рабочее", 460, ("оружейный_узел", "электроника")),
        ("Титановая бронеплита «Голиаф»", Rarity.EPIC, "Целое", 520, ("титан", "броня")),
        ("Ядро микрореактора меха", Rarity.LEGENDARY, "Целое", 950, ("энергия", "титан", "электроника")),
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

    @property
    def evasion(self) -> int:
        bonus = 1 if "уклонению" in self.trait else 0
        return 10 + self.reaction + bonus

    @property
    def effective_kz(self) -> int:
        return effective_armor_kz(
            self.armor_kz, self.armor_durability, self.max_armor_durability
        )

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

    @property
    def is_alive(self) -> bool:
        return self.hp > 0

    @property
    def evasion(self) -> int:
        inj = get_injury_debuffs(self.injuries)
        eff_max_e = max(5, self.max_energy - inj.max_energy_pen)
        _, _, en_eva_pen, _ = get_energy_debuffs(min(self.energy, eff_max_e), eff_max_e)
        heavy_pen = inj.heavy_armor_eva_pen if self.armor_heavy else 0
        cover_bonus = max(0, 3 + inj.cover_bonus_pen) if self.in_cover else 0
        return calc_evasion(self.reaction) + en_eva_pen + self.effect_eva + inj.eva_pen + heavy_pen + cover_bonus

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
        elif it.slot == "armor" or it.armor_kz > 0:
            eff = effective_armor_kz(it.armor_kz, it.durability, it.max_durability)
            if eff > best_eff or (best_eff <= 0 and it.armor_kz > best_kz):
                best_eff = eff
                best_kz = it.armor_kz
                best_dur = it.durability
                best_max = it.max_durability
    eff_atk, eff_eva, eff_init, _ = get_active_effects_totals(char)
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
        effect_atk=eff_atk,
        effect_eva=eff_eva,
        effect_init=eff_init,
        injuries=parse_injuries(char.injuries),
        armor_heavy=has_heavy_armor_equipped(char),
        position=position,
        moved_this_turn=moved_this_turn,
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
    view_mode: str = "main"  # main | add_enemy | pouch
    add_faction: str = "mercs"
    round_num: int = 1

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
    )


def generate_encounter(
    difficulty: str = "medium",
    party_size: int = 1,
    faction: str = "random",
    composition: str = "auto",
    rng: random.Random | None = None,
) -> tuple[str, list[EncounterEnemy]]:
    """Generate a balanced list of enemies for the requested parameters."""
    r = rng or _ENC_RNG
    diff = difficulty if difficulty in DIFFICULTIES else "medium"
    p_size = max(1, min(6, int(party_size)))
    comp = composition if composition in COMPOSITIONS else "auto"

    _, _, diff_mult, _ = DIFFICULTIES[diff]
    # Sub-linear scaling for larger parties so groups stay punchy without turning into 20-enemy slog
    budget = max(0.6, diff_mult * (1.0 + 0.85 * (p_size - 1)))

    resolved_faction, pool = _pick_faction_pool(faction, r)
    minions = [t for t in pool if t.role == "minion"] or pool
    regulars = [t for t in pool if t.role == "regular"] or pool
    elites = [t for t in pool if t.role == "elite"] or regulars
    bosses = [t for t in pool if t.role == "boss"] or elites

    if comp == "auto":
        if diff == "deadly":
            comp = r.choice(["boss_guards", "solo", "squad"])
        elif diff == "easy":
            comp = r.choice(["squad", "horde"]) if p_size > 1 else r.choice(["solo", "squad"])
        else:
            comp = r.choice(["squad", "horde", "boss_guards"])

    chosen_templates: list[EnemyTemplate] = []
    hp_scale = 1.0

    if comp == "solo":
        boss_pool = bosses if diff in ("hard", "deadly") or p_size >= 2 else (elites + regulars)
        if p_size == 1 and diff == "easy":
            boss_pool = minions + regulars
        boss = r.choice(boss_pool)
        chosen_templates.append(boss)
        hp_scale = max(0.75, min(2.5, budget / max(0.5, boss.power_cost)))
    elif comp == "boss_guards":
        boss = r.choice(bosses if diff in ("hard", "deadly") or p_size >= 2 else elites)
        chosen_templates.append(boss)
        remaining = budget - boss.power_cost
        guard_pool = minions + regulars
        while remaining >= 0.45 and len(chosen_templates) < 6:
            affordable = [g for g in guard_pool if g.power_cost <= remaining + 0.15]
            if not affordable:
                break
            pick = r.choice(affordable)
            chosen_templates.append(pick)
            remaining -= pick.power_cost
    elif comp == "horde":
        horde_pool = minions + [t for t in regulars if t.power_cost <= 1.05]
        remaining = budget
        while remaining >= 0.45 and len(chosen_templates) < 6:
            affordable = [t for t in (horde_pool or pool) if t.power_cost <= remaining + 0.15]
            if not affordable:
                break
            pick = r.choice(affordable)
            chosen_templates.append(pick)
            remaining -= pick.power_cost
        min_horde = 2 if budget < 1.3 else 3
        if len(chosen_templates) < min_horde:
            while len(chosen_templates) < min_horde:
                chosen_templates.append(r.choice(minions))
            hp_scale = 0.8
    else:  # squad
        target_count = 1 if (p_size == 1 and budget < 1.1) else max(2, min(6, 1 + p_size))
        remaining = budget
        while len(chosen_templates) < target_count and len(chosen_templates) < 6:
            affordable = [t for t in (regulars + elites + minions) if t.power_cost <= remaining + 0.15]
            if not affordable:
                if not chosen_templates:
                    chosen_templates.append(r.choice(minions))
                break
            pick = r.choice(affordable)
            chosen_templates.append(pick)
            remaining -= pick.power_cost
            if remaining < 0.35 and len(chosen_templates) >= 1:
                break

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
            state.turn_pos = cand_pos
            new_tok = state.turn_order[cand_pos]
            if new_tok.startswith("p:"):
                np = _find_participant(state, int(new_tok[2:]))
                if np is not None:
                    np.in_cover = False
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
            cov_bonus = max(0, 3 + inj.cover_bonus_pen)
            init_s = f" | ⚡ {p.initiative}" if p.initiative is not None else ""
            buff_s = f" | 💉 +{p.attack_buff} атк" if p.attack_buff else ""
            sup_s = " | ⚠️ Подавл." if p.suppressed else ""
            cov_s = f" | 🧱 Укрытие (+{cov_bonus})" if p.in_cover else ""
            jam_s = " | 💥 Клин" if p.jammed_weapons else ""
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
                f"{_format_part_armor_str(p)} | 🎯 Укл <b>{p.evasion}</b>{init_s}{buff_s}{sup_s}{cov_s}{jam_s}{en_s}{eff_s}{inj_s}"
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
            ("⚔️ Начать бой", f"{ENC_CB_PREFIX}start:{state.encounter_id}"),
        ],
    ]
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
        weapons = [
            (eq_i, it)
            for eq_i, it in (enumerate(char.equipment_items) if char else ())
            if it.slot == "weapon"
        ]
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
                if cur_w.allow_single and (cur_w.max_ammo <= 0 or cur_w.ammo >= 1):
                    lbl = "🎯 Выстрел (-1)" if cur_w.max_ammo > 0 else "🎯 Удар"
                    mode_row.append((lbl, f"{ENC_CB_PREFIX}atk:{state.encounter_id}:single"))
                    if not ap_inj.block_aim_head:
                        h_lbl = "💀 В голову (-1)" if cur_w.max_ammo > 0 else "💀 В голову"
                        mode_row.append((h_lbl, f"{ENC_CB_PREFIX}atk:{state.encounter_id}:head"))
                if cur_w.allow_burst and cur_w.max_ammo > 0 and cur_w.ammo >= cur_w.burst_cost:
                    mode_row.append((f"💥 Очередь (-{cur_w.burst_cost})", f"{ENC_CB_PREFIX}atk:{state.encounter_id}:burst"))
                if cur_w.allow_auto and cur_w.max_ammo > 0 and cur_w.ammo >= cur_w.auto_cost:
                    mode_row.append((f"🔥 Авто (-{cur_w.auto_cost})", f"{ENC_CB_PREFIX}atk:{state.encounter_id}:auto"))
                if mode_row:
                    rows.append(mode_row)
            aux_row: list[tuple[str, str]] = []
            if cur_w.max_ammo > 0:
                aux_row.append(("🔄 Перезарядка", f"{ENC_CB_PREFIX}rel:{state.encounter_id}"))
            aux_row.append(("🧱 Укрытие", f"{ENC_CB_PREFIX}cover:{state.encounter_id}"))
            aux_row.append(("🎒 Подсумки", f"{ENC_CB_PREFIX}pouch:{state.encounter_id}"))
            aux_row.append(("⏭ Пасс", f"{ENC_CB_PREFIX}skip:{state.encounter_id}"))
            rows.append(aux_row[:2])
            if len(aux_row) > 2:
                rows.append(aux_row[2:])
            if ap is not None and not ap.moved_this_turn:
                move_row: list[tuple[str, str]] = []
                if ap.position > 0:
                    move_row.append(("⬆️ Вперёд", f"{ENC_CB_PREFIX}move:{state.encounter_id}:-1"))
                if ap.position < 2:
                    move_row.append(("⬇️ Назад", f"{ENC_CB_PREFIX}move:{state.encounter_id}:+1"))
                if move_row:
                    rows.append(move_row)
        else:
            rows.append(
                [
                    ("🥊 Удар вручную (1d4)", f"{ENC_CB_PREFIX}atk:{state.encounter_id}:single"),
                    ("🧱 Укрытие", f"{ENC_CB_PREFIX}cover:{state.encounter_id}"),
                ]
            )
            rows.append(
                [
                    ("🎒 Подсумки", f"{ENC_CB_PREFIX}pouch:{state.encounter_id}"),
                    ("⏭ Пропустить", f"{ENC_CB_PREFIX}skip:{state.encounter_id}"),
                ]
            )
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
                view_mode = ?, add_faction = ?, round_num = ?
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
            resolved_faction, enemies = generate_encounter(
                difficulty=state.difficulty,
                party_size=state.party_size,
                faction=state.faction,
                composition=state.composition,
                rng=rng,
            )
            state.resolved_faction = resolved_faction
            state.enemies = enemies
            state.selected_idx = 0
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
        self, encounter_id: str, user_id: int, char_store: CharacterStore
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
            if existing_idx >= 0:
                left = state.participants.pop(existing_idx)
                state.combat_log.append(f"🚪 <b>{html.escape(left.name)}</b> вышел из боя.")
                alert = f"🚪 {left.name} вышел из боя"
            else:
                if char is None:
                    conn.execute("ROLLBACK")
                    return False, "Сначала создайте персонажа (/newchar в ЛС)!", None, None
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

            order_entries: list[tuple[int, int, str]] = []
            for p_idx, p in enumerate(state.participants):
                if p.user_id in refreshed_chars:
                    p = _participant_from_char(
                        p.user_id,
                        refreshed_chars[p.user_id],
                        position=p.position,
                        moved_this_turn=False,
                    )
                    state.participants[p_idx] = p
                inj = get_injury_debuffs(p.injuries)
                eff_max_e = max(5, p.max_energy - inj.max_energy_pen)
                _, _, _, en_init_pen = get_energy_debuffs(min(p.energy, eff_max_e), eff_max_e)
                init_mod = p.reaction + en_init_pen + p.effect_init + inj.init_pen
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

        weapons = [(i, it) for i, it in enumerate(char.equipment_items) if it.slot == "weapon"]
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

        inj = get_injury_debuffs(char.injuries)
        if mode == "head" and inj.block_aim_head:
            return False, "⚠️ Травма глаз или пальцев не позволяет целиться в голову!", None, None

        if mode == "burst":
            cost = weapon.burst_cost if weapon else 3
            mode_mod = -1
            shots = 1
            dmg_expr = boost_burst_damage_expr(base_dmg_expr)
            mode_name = "Очередь"
        elif mode == "auto":
            cost = weapon.auto_cost if weapon else 8
            mode_mod = -2
            shots = 4
            dmg_expr = base_dmg_expr
            mode_name = "Авто"
        elif mode == "head":
            cost = 1 if (weapon and weapon.max_ammo > 0) else 0
            mode_mod = -4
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
            ok_ammo, msg_ammo, updated_char, _ = char_store.spend_weapon_ammo(
                user_id, p.char_id, eq_idx, cost
            )
            if not ok_ammo or updated_char is None:
                return False, msg_ammo, None, None

        is_melee = weapon is None or weapon.max_ammo <= 0
        sel_idx_pre = state.selected_idx
        if not (0 <= sel_idx_pre < len(state.enemies)) or not state.enemies[sel_idx_pre].is_alive:
            sel_idx_pre = next((e.idx for e in state.enemies if e.is_alive), sel_idx_pre)
        target_pre = state.enemies[sel_idx_pre] if 0 <= sel_idx_pre < len(state.enemies) else None
        dist_val = get_combat_distance(p.position, target_pre.position if target_pre else 1)
        if is_melee and target_pre is not None:
            enemy_has_vanguard = any(e.is_alive and e.position == 0 for e in state.enemies)
            if (target_pre.position > 0 and enemy_has_vanguard) or dist_val >= 3:
                return (
                    False,
                    "⚠️ Врага прикрывает Авангард или цель слишком далеко для ближнего боя! Подойдите вперёд.",
                    None,
                    None,
                )
        dist_mod = get_weapon_distance_mod(weapon, dist_val)
        reaction = char.stats.get("Реакция", 0)
        strength = char.stats.get("Сила", 0)
        base_stat_atk = max(reaction, strength) if is_melee else reaction
        if is_melee:
            base_str = max(0, strength) // 2 if inj.halve_melee_str else max(0, strength)
            melee_dmg_bonus = base_str + inj.melee_dmg_pen
        else:
            melee_dmg_bonus = 0
        sup_pen = (-2 + inj.suppress_extra_pen) if p.suppressed else 0
        eff_max_e = get_effective_max_energy(char)
        _, en_atk_pen, _, _ = get_energy_debuffs(min(char.energy, eff_max_e), eff_max_e)
        eff_atk, _, _, _ = get_active_effects_totals(char)
        two_hand_pen = inj.two_handed_atk_pen if is_two_handed_weapon(weapon) else 0
        heavy_str_pen = -1 if (strength < 0 and is_two_handed_weapon(weapon)) else 0
        aim_h_pen = inj.aim_head_pen if mode == "head" else 0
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

            shot_notes: list[str] = []
            total_hp_dmg = 0
            total_pb_loss = 0
            hits = 0
            misfired = False
            shots_done = 0
            crits_done = 0
            misfires_done = 0
            kills_done = 0
            r_gen = rng or _ENC_RNG
            target_eva = target.evasion + (
                1
                if ("укрытия" in target.trait.lower() and sum(1 for x in state.enemies if x.is_alive) > 1)
                else 0
            )
            for _ in range(shots):
                if not target.is_alive:
                    break
                shots_done += 1
                atk_res = roll_expression(atk_expr, rng=rng)
                hand_jam = (
                    weapon is not None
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
                if atk_res.is_d20_crit:
                    crits_done += 1
                hit = atk_res.is_d20_crit or (not atk_res.is_d20_fumble and atk_res.total >= target_eva)
                if hit:
                    hits += 1
                    dmg_val = max(1, roll_expression(dmg_expr, rng=rng).total + melee_dmg_bonus)
                    if atk_res.is_d20_crit:
                        dmg_val += 2
                    kz_used = target.armor_kz
                    if mode == "head" and not (target.role == "boss" and "Мех" in target.name):
                        # Infantry heads are slightly less protected than torso armor
                        eff_override_kz = max(0, kz_used - 1)
                    else:
                        eff_override_kz = kz_used
                    if atk_res.is_d20_crit and eff_override_kz > 0:
                        eff_override_kz = max(1, eff_override_kz // 2)
                    ares = resolve_armor_hit(
                        dmg_val,
                        eff_override_kz,
                        target.armor_durability,
                        target.max_armor_durability,
                    )
                    dur_loss = 0 if (ares.ricochet and "гасит" in target.trait.lower()) else ares.durability_loss
                    pb_loss = dur_loss + (1 if mode == "burst" and target.armor_durability > 0 else 0)
                    target.armor_durability = max(0, target.armor_durability - pb_loss)
                    target.hp = max(0, target.hp - ares.hp_damage)
                    total_hp_dmg += ares.hp_damage
                    total_pb_loss += pb_loss
                    crit_tag = "💥КРИТ " if atk_res.is_d20_crit else ""
                    if ares.ricochet:
                        shot_notes.append(f"{crit_tag}{atk_res.total}≥{target_eva}: рикошет")
                    else:
                        shot_notes.append(f"{crit_tag}{atk_res.total}≥{target_eva}: -{ares.hp_damage}HP")
                else:
                    if mode == "auto" and not atk_res.is_d20_fumble and target.armor_durability > 0:
                        target.armor_durability = max(0, target.armor_durability - 1)
                        total_pb_loss += 1
                    shot_notes.append(f"{atk_res.total}&lt;{target_eva}: промах")

            if mode == "auto" and target.is_alive:
                target.suppressed = True

            pb_info = f", -ПБ {total_pb_loss}" if total_pb_loss > 0 else ""
            state.combat_log.append(
                f"🔫 <b>{html.escape(part.name)}</b> [{mode_name} • {html.escape(w_name)}] → "
                f"<b>{html.escape(target.name)}</b>: " + ", ".join(shot_notes) + pb_info
            )
            if not target.is_alive:
                kills_done += 1
                state.combat_log.append(f"💀 <b>{html.escape(target.name)}</b> убит!")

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
            text, kb = render_encounter_message(state, char_store)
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
        finally:
            conn.close()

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
        weapons = [(i, it) for i, it in enumerate(char.equipment_items) if it.slot == "weapon"]
        if not weapons:
            return False, "Нет оружия в снаряжении.", None, None
        eq_idx, w = weapons[min(state.selected_weapon_idx, len(weapons) - 1)]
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
            if part is not None and eq_idx in part.jammed_weapons:
                part.jammed_weapons = tuple(j for j in part.jammed_weapons if j != eq_idx)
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
            cov_bonus = max(0, 3 + get_injury_debuffs(p.injuries).cover_bonus_pen)
            p.in_cover = True
            state.combat_log.append(
                f"🧱 <b>{html.escape(p.name)}</b> занимает укрытие (+{cov_bonus} к уклонению до след. хода)."
            )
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
        weapons = [(i, it) for i, it in enumerate(char.equipment_items) if it.slot == "weapon"]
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

        # 2. Automated Sapper trait: once per combat throws 2d6 frag grenade at up to 2 alive players
        if not enemy.trait_used and ("сапёр" in low_ename or "гранат" in low_trait):
            g_targets = alive_players[:2]
            g_results: dict[int, tuple[Character | None, str]] = {}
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
                state.enemies[e_idx].trait_used = True
                g_notes: list[str] = []
                for pi, pp in enumerate(state.participants):
                    if pp.user_id in g_results:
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
                            )
                            res_lbl = "рикошет" if "Рикошет" in amsg else f"-{lost}HP"
                            g_notes.append(f"{html.escape(pp.name)}: {res_lbl}")
                state.combat_log.append(
                    f"💣 <b>{html.escape(enemy.name)}</b> бросил гранату: " + "; ".join(g_notes)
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
        new_enemy_pos = enemy.position
        if any(kw in low_ename for kw in ("разведчик", "дробовик", "мех")):
            if new_enemy_pos > 0:
                new_enemy_pos -= 1
        elif "снайпер" in low_ename:
            if new_enemy_pos < 2 and any(p.position == 0 for p in alive_players):
                new_enemy_pos += 1
        enemy.position = new_enemy_pos

        p_weights = [3 if p.position == 0 else (2 if p.position == 1 else 1) for p in alive_players]
        target_p = r.choices(alive_players, weights=p_weights, k=1)[0]
        e_dist = get_combat_distance(enemy.position, target_p.position)
        e_dist_mod = _get_enemy_distance_mod(enemy, e_dist)
        has_commander = any(
            al.is_alive and al.idx != enemy.idx and "координирует" in al.trait.lower()
            for al in state.enemies
        )
        atk_mod = enemy.total_attack_mod + e_dist_mod + (1 if has_commander else 0) - (2 if enemy.suppressed else 0)
        atk_expr = f"1d20+{atk_mod}" if atk_mod > 0 else (f"1d20{atk_mod}" if atk_mod < 0 else "1d20")
        atk_res = roll_expression(atk_expr, rng=rng)
        hit = atk_res.is_d20_crit or (not atk_res.is_d20_fumble and atk_res.total >= target_p.evasion)
        applies_suppression = (
            not atk_res.is_d20_fumble
            and ("пулемёт" in low_ename or "турель" in low_ename or "подавл" in low_trait)
        )

        updated_char = None
        hit_summary = ""
        knockdown_cover = False
        target_inj = get_injury_debuffs(target_p.injuries)
        enemy_src = (
            "melee"
            if any(
                kw in low_ename or kw in low_trait
                for kw in ("клинок", "когт", "дубин", "кулак", "рукопаш", "меч", "топор", "ближн")
            )
            else "ranged"
        )
        if hit:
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
            if "Рикошет" in armor_msg:
                hit_summary = f"🛡 {atk_res.total}≥{target_p.evasion}{zone_note}: рикошет (0 HP, урон {dmg_val})!"
            else:
                lost_hp = max(0, target_p.hp - (updated_char.hp if updated_char is not None else target_p.hp))
                hit_summary = f"💥 {atk_res.total}≥{target_p.evasion}{zone_note}: -{lost_hp} HP (бросок {dmg_val})!"
            if hit_zone == "head" and target_inj.auto_suppress_head_hit:
                applies_suppression = True
            if target_p.in_cover and target_inj.knockdown_on_big_miss and (atk_res.is_d20_crit or atk_res.total - target_p.evasion >= 5):
                knockdown_cover = True
                hit_summary += " 🦶 Сбит с ног!"
            if "\n• 🩻" in armor_msg:
                inj_line = armor_msg.split("\n• ", 1)[1]
                hit_summary += f"\n    {inj_line}"
        else:
            hit_summary = f"💨 {atk_res.total}&lt;{target_p.evasion}: промах!"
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
            state.enemies[e_idx].position = enemy.position
            for pi, pp in enumerate(state.participants):
                if pp.user_id == target_p.user_id:
                    new_sup = pp.suppressed or applies_suppression
                    new_cov = False if knockdown_cover else pp.in_cover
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
                        )
                        hit_summary += f" (HP {updated_char.hp}/{updated_char.max_hp})"
                    elif applies_suppression:
                        pp.suppressed = True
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
            pool: list[tuple[str, Rarity, str, int, tuple[str, ...]]] = []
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
        weighted_items: list[tuple[str, Rarity, str, int, tuple[str, ...]]] = []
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
                "name": it_name,
                "rarity": it_rarity.value,
                "condition": it_cond,
                "price": it_price,
                "tags": list(it_tags),
            }
            for it_name, it_rarity, it_cond, it_price, it_tags in weighted_items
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
        ok, alert, text, kb = enc_store.toggle_participant(parts[1], user_id, active_cstore)
        return EncounterCallbackOutcome(ok, alert, edit_text=text, edit_kb=kb)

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
