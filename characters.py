"""SQLite-backed character sheets, stat point-buy validation, and HTML formatting."""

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

from dice import DiceParseError, format_roll_html, parse_dice_expression, roll_expression

STAT_NAMES: tuple[str, ...] = (
    "Сила",
    "Реакция",
    "Интеллект",
    "Харизма",
    "Телосложение",
)
STAT_MIN = -2
STAT_MAX = 4
STAT_POINTS_LIMIT = 5
CAPTION_MAX_LEN = 1024
BACKPACK_SOFT_LIMIT = 15

COMBAT_REACTION_CAP = 5
INFANTRY_STRENGTH_CAP = 6
MECH_STRENGTH_CAP = 7
CON_CAP = 6
INT_CAP = 6
SHOP_CHA_CAP = 4
INFANTRY_KZ_CAP = 7
UPGRADE_MAX_PER_ITEM = 2

DEFAULT_DB_PATH = Path(__file__).resolve().parent / "bot_data.db"
_CHAR_RNG = random.SystemRandom()

_INT_TOKEN_RE = re.compile(r"^[+-]?\d+$")
_DELTA_OR_ABS_RE = re.compile(r"^(?P<sign>[+-])?(?P<val>\d+)$")

class CharacterError(ValueError):
    """Raised on invalid character input or missing character."""


@dataclass(frozen=True)
class InventoryItem:
    name: str
    qty: int = 1
    price: int = 0
    rarity: str = ""
    condition: str = ""
    tags: tuple[str, ...] = ()
    note: str = ""
    slot: str = ""  # "weapon", "armor", "clothing", or ""
    attack_expr: str = ""
    damage_expr: str = ""
    ammo: int = 0
    max_ammo: int = 0
    ammo_type: str = ""
    burst_cost: int = 3
    auto_cost: int = 6
    allow_single: bool = True
    allow_burst: bool = True
    allow_auto: bool = True
    armor_def: str = ""
    armor_kz: int = 0
    durability: int = 0
    max_durability: int = 0
    rig_slots: int = 0
    rig_items: tuple[dict[str, object] | None, ...] = ()
    upgrades: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, object]:
        return {
            "name": self.name,
            "qty": self.qty,
            "price": self.price,
            "rarity": self.rarity,
            "condition": self.condition,
            "tags": list(self.tags),
            "note": self.note,
            "slot": self.slot,
            "attack_expr": self.attack_expr,
            "damage_expr": self.damage_expr,
            "ammo": self.ammo,
            "max_ammo": self.max_ammo,
            "ammo_type": self.ammo_type,
            "burst_cost": self.burst_cost,
            "auto_cost": self.auto_cost,
            "allow_single": self.allow_single,
            "allow_burst": self.allow_burst,
            "allow_auto": self.allow_auto,
            "armor_def": self.armor_def,
            "armor_kz": self.armor_kz,
            "durability": self.durability,
            "max_durability": self.max_durability,
            "rig_slots": self.rig_slots,
            "rig_items": list(self.rig_items),
            "upgrades": list(self.upgrades),
        }

    @classmethod
    def from_dict(cls, data: dict[str, object]) -> InventoryItem:
        rig_slots = max(0, int(data.get("rig_slots", 0) or 0))
        raw_rig = data.get("rig_items") or ()
        rig_list: list[dict[str, object] | None] = [
            dict(x) if isinstance(x, dict) else None for x in raw_rig
        ]
        if rig_slots > 0:
            while len(rig_list) < rig_slots:
                rig_list.append(None)
            rig_list = rig_list[:rig_slots]
        slot_val = str(data.get("slot", ""))
        armor_def = str(data.get("armor_def", ""))
        if slot_val == "clothing" or rig_slots > 0:
            armor_kz = 0
            max_dur = 0
            dur = 0
        else:
            armor_kz = max(0, int(data.get("armor_kz", 0) or 0))
            if armor_kz == 0 and armor_def:
                armor_kz = parse_armor_kz(armor_def)
            if "max_durability" in data:
                max_dur = max(0, int(data.get("max_durability", 0) or 0))
                dur = max(0, min(max_dur, int(data.get("durability", 0) or 0)))
            elif armor_kz > 0:
                max_dur = armor_kz * 3
                dur = max_dur
            else:
                max_dur = 0
                dur = 0
        return cls(
            name=str(data.get("name", "Предмет")),
            qty=max(1, int(data.get("qty", 1) or 1)),
            price=max(0, int(data.get("price", 0) or 0)),
            rarity=str(data.get("rarity", "")),
            condition=str(data.get("condition", "")),
            tags=tuple(str(t) for t in (data.get("tags") or ())),
            note=str(data.get("note", "")),
            slot=str(data.get("slot", "")),
            attack_expr=str(data.get("attack_expr", "")),
            damage_expr=str(data.get("damage_expr", "")),
            ammo=max(0, int(data.get("ammo", 0) or 0)),
            max_ammo=max(0, int(data.get("max_ammo", 0) or 0)),
            ammo_type=str(data.get("ammo_type", "")),
            burst_cost=max(1, int(data.get("burst_cost", 3) or 3)),
            auto_cost=max(1, int(data.get("auto_cost", 6) or 6)),
            allow_single=bool(data.get("allow_single", True)),
            allow_burst=bool(data.get("allow_burst", True)),
            allow_auto=bool(data.get("allow_auto", True)),
            armor_def=armor_def,
            armor_kz=armor_kz,
            durability=dur,
            max_durability=max_dur,
            rig_slots=rig_slots,
            rig_items=tuple(rig_list),
            upgrades=tuple(str(u) for u in (data.get("upgrades") or ())),
        )


SHOP_CATEGORIES: tuple[tuple[str, str], ...] = (
    ("armor", "🛡 Броня"),
    ("gear", "🦺 Экипировка"),
    ("ammo", "🔫 Патроны"),
    ("meds", "💊 Мед и стим"),
    ("food", "🍻 Еда и химия"),
)

SHOP_CATALOG: dict[str, tuple[tuple[str, str, InventoryItem], ...]] = {
    "armor": (
        (
            "arm_light",
            "КЗ 3 • ПБ 9/9",
            InventoryItem(
                name="Кевларовая куртка",
                price=110,
                slot="armor",
                armor_def="КЗ 3",
                armor_kz=3,
                durability=9,
                max_durability=9,
                tags=("кевлар", "ткань"),
            ),
        ),
        (
            "arm_covert",
            "КЗ 4 • ПБ 12/12",
            InventoryItem(
                name="Бронежилет скрытый",
                price=180,
                slot="armor",
                armor_def="КЗ 4",
                armor_kz=4,
                durability=12,
                max_durability=12,
                tags=("кевлар", "броня"),
            ),
        ),
        (
            "arm_pmc",
            "КЗ 5 • ПБ 15/15",
            InventoryItem(
                name="Бронежилет ЧВК",
                price=290,
                slot="armor",
                armor_def="КЗ 5",
                armor_kz=5,
                durability=15,
                max_durability=15,
                tags=("кевлар", "сталь", "броня"),
            ),
        ),
        (
            "arm_heavy",
            "КЗ 6 • ПБ 18/18",
            InventoryItem(
                name="Тяжёлый штурм-жилет",
                price=450,
                slot="armor",
                armor_def="КЗ 6",
                armor_kz=6,
                durability=18,
                max_durability=18,
                tags=("титан", "кевлар", "броня"),
            ),
        ),
        (
            "arm_titan",
            "КЗ 7 • ПБ 21/21",
            InventoryItem(
                name="Титан-броня спецназа",
                price=680,
                slot="armor",
                armor_def="КЗ 7",
                armor_kz=7,
                durability=21,
                max_durability=21,
                tags=("титан", "броня"),
            ),
        ),
        (
            "hlm_infantry",
            "🪖 Шлем | КЗ 3 • ПБ 9/9",
            InventoryItem(
                name="Каска пехотная",
                price=85,
                slot="helmet",
                armor_def="КЗ 3",
                armor_kz=3,
                durability=9,
                max_durability=9,
                tags=("сталь", "броня"),
            ),
        ),
        (
            "hlm_pmc",
            "🪖 Шлем | КЗ 4 • ПБ 12/12",
            InventoryItem(
                name="Тактический шлем ЧВК",
                price=155,
                slot="helmet",
                armor_def="КЗ 4",
                armor_kz=4,
                durability=12,
                max_durability=12,
                tags=("кевлар", "броня"),
            ),
        ),
        (
            "hlm_assault",
            "🪖 Шлем | КЗ 5 • ПБ 15/15",
            InventoryItem(
                name="Штурм-шлем с забралом",
                price=260,
                slot="helmet",
                armor_def="КЗ 5",
                armor_kz=5,
                durability=15,
                max_durability=15,
                tags=("титан", "кевлар", "броня"),
            ),
        ),
        (
            "hlm_titan",
            "🪖 Шлем | КЗ 6 • ПБ 18/18",
            InventoryItem(
                name="Титановый шлем спецназа",
                price=410,
                slot="helmet",
                armor_def="КЗ 6",
                armor_kz=6,
                durability=18,
                max_durability=18,
                tags=("титан", "броня"),
            ),
        ),
    ),
    "gear": (
        (
            "wpn_knife",
            "+1 | 1d4+1",
            InventoryItem(
                name="Боевой нож",
                price=40,
                slot="weapon",
                attack_expr="+1",
                damage_expr="1d4+1",
                tags=("сталь",),
            ),
        ),
        (
            "wpn_cleaver",
            "+1 | 1d8+1 | Тяж. ближ.",
            InventoryItem(
                name="Силовой тесак",
                price=145,
                slot="weapon",
                attack_expr="+1",
                damage_expr="1d8+1",
                tags=("металл", "инструмент", "тяжёлое_холодное"),
            ),
        ),
        (
            "wpn_energy_blade",
            "+1 | 1d10+1 | -2 КЗ",
            InventoryItem(
                name="Энергоклинок",
                price=310,
                slot="weapon",
                attack_expr="+1",
                damage_expr="1d10+1",
                tags=("титан", "энергия", "тяжёлое_холодное"),
            ),
        ),
        (
            "wpn_pistol",
            "+1 | 1d6+1 | 9x19 (12)",
            InventoryItem(
                name="Лёгкий пистолет",
                price=115,
                slot="weapon",
                attack_expr="+1",
                damage_expr="1d6+1",
                ammo=12,
                max_ammo=12,
                ammo_type="9x19",
                allow_single=True,
                allow_burst=False,
                allow_auto=False,
                tags=("сталь", "оружейный_узел"),
            ),
        ),
        (
            "wpn_revolver",
            "0 | 1d8+2 | .357 (6)",
            InventoryItem(
                name="Тяжёлый револьвер",
                price=175,
                slot="weapon",
                attack_expr="0",
                damage_expr="1d8+2",
                ammo=6,
                max_ammo=6,
                ammo_type=".357",
                allow_single=True,
                allow_burst=False,
                allow_auto=False,
                tags=("сталь", "оружейный_узел"),
            ),
        ),
        (
            "wpn_shotgun",
            "+1 | 2d6 | 12к (6)",
            InventoryItem(
                name="Дробовик",
                price=200,
                slot="weapon",
                attack_expr="+1",
                damage_expr="2d6",
                ammo=6,
                max_ammo=6,
                ammo_type="12к",
                allow_single=True,
                allow_burst=False,
                allow_auto=False,
                tags=("сталь", "оружейный_узел"),
            ),
        ),
        (
            "wpn_rifle",
            "+1 | 1d8+1 | 5.56 (30)",
            InventoryItem(
                name="Штурмовая винтовка",
                price=300,
                slot="weapon",
                attack_expr="+1",
                damage_expr="1d8+1",
                ammo=30,
                max_ammo=30,
                ammo_type="5.56",
                auto_cost=6,
                allow_single=True,
                allow_burst=True,
                allow_auto=True,
                tags=("сталь", "оружейный_узел", "пластик"),
            ),
        ),
        (
            "wpn_sniper",
            "+2 | 2d6+3 | .308 (5)",
            InventoryItem(
                name="Снайперская винтовка",
                price=450,
                slot="weapon",
                attack_expr="+2",
                damage_expr="2d6+3",
                ammo=5,
                max_ammo=5,
                ammo_type=".308",
                allow_single=True,
                allow_burst=False,
                allow_auto=False,
                tags=("оптика", "сталь", "оружейный_узел"),
            ),
        ),
        (
            "wpn_lmg",
            "0 | 1d10+1 | 7.62 (80)",
            InventoryItem(
                name="Ручной пулемёт",
                price=480,
                slot="weapon",
                attack_expr="0",
                damage_expr="1d10+1",
                ammo=80,
                max_ammo=80,
                ammo_type="7.62",
                auto_cost=8,
                allow_single=False,
                allow_burst=True,
                allow_auto=True,
                tags=("сталь", "оружейный_узел"),
            ),
        ),
        (
            "rig_1",
            "Разгрузка 1 слот",
            InventoryItem(
                name="Поясной подсумок",
                price=45,
                slot="clothing",
                armor_def="1 подсумок",
                rig_slots=1,
                rig_items=(None,),
                tags=("ткань",),
            ),
        ),
        (
            "rig_2",
            "Разгрузка 2 слота",
            InventoryItem(
                name="Поясная разгрузка",
                price=85,
                slot="clothing",
                armor_def="2 подсумка",
                rig_slots=2,
                rig_items=(None, None),
                tags=("ткань",),
            ),
        ),
        (
            "rig_3",
            "Разгрузка 3 слота",
            InventoryItem(
                name="Тактическая разгрузка",
                price=140,
                slot="clothing",
                armor_def="3 подсумка",
                rig_slots=3,
                rig_items=(None, None, None),
                tags=("ткань", "кевлар"),
            ),
        ),
        (
            "rig_4",
            "Разгрузка 4 слота",
            InventoryItem(
                name="Усиленная разгрузка",
                price=240,
                slot="clothing",
                armor_def="4 подсумка",
                rig_slots=4,
                rig_items=(None, None, None, None),
                tags=("кевлар", "ткань"),
            ),
        ),
        (
            "rig_5",
            "Разгрузка 5 слотов",
            InventoryItem(
                name="Штурмовая разгрузка",
                price=360,
                slot="clothing",
                armor_def="5 подсумков",
                rig_slots=5,
                rig_items=(None, None, None, None, None),
                tags=("кевлар", "ткань", "пластик"),
            ),
        ),
        (
            "rig_6",
            "Разгрузка 6 слотов",
            InventoryItem(
                name="Разгрузка спецназа",
                price=520,
                slot="clothing",
                armor_def="6 подсумков",
                rig_slots=6,
                rig_items=(None, None, None, None, None, None),
                tags=("кевлар", "титан", "ткань"),
            ),
        ),
        (
            "eq_grenade",
            "2d6 по 2 целям",
            InventoryItem(
                name="Осколочная граната",
                price=90,
                slot="grenade",
                damage_expr="2d6",
                note="2d6 по 2 целям",
                tags=("взрывчатка", "сталь"),
            ),
        ),
        (
            "deck_basic",
            "RAM 4 | Взлом +0",
            InventoryItem(
                name="Кибердека «Спарк»",
                price=180,
                slot="deck",
                attack_expr="+0",
                rig_slots=4,
                note="RAM 4 • Взлом +0",
                tags=("электроника", "память"),
            ),
        ),
        (
            "deck_pro",
            "RAM 6 | Взлом +2",
            InventoryItem(
                name="Кибердека «Фантом»",
                price=420,
                slot="deck",
                attack_expr="+2",
                rig_slots=6,
                note="RAM 6 • Взлом +2",
                tags=("электроника", "нейрочип", "титан"),
            ),
        ),
        (
            "drone_combat",
            "Дрон (4 заряда | 1d20+2, -1 ПБ)",
            InventoryItem(
                name="Боевой дрон «Оса»",
                price=280,
                slot="drone",
                rig_slots=4,
                note="combat | 4 заряда • 1d20+2, -1 ПБ, 1-2 урон сквозь КЗ",
                tags=("электроника", "металл", "оружейный_узел"),
            ),
        ),
        (
            "drone_scout",
            "Дрон (4 заряда | +1 точность)",
            InventoryItem(
                name="Дрон-разведчик «Сова»",
                price=240,
                slot="drone",
                rig_slots=4,
                note="scout | 4 заряда • +1 точность по цели владельца",
                tags=("электроника", "оптика", "металл"),
            ),
        ),
        (
            "drone_med",
            "Дрон (2 заряда | +3 HP / снятие подавл.)",
            InventoryItem(
                name="Мед-дрон «Пчела»",
                price=300,
                slot="drone",
                rig_slots=2,
                note="med | 2 заряда • +3 HP или снятие Подавления",
                tags=("электроника", "медицина", "пластик"),
            ),
        ),
    ),
    "ammo": (
        (
            "mag_pistol",
            "Пустой магазин 0/12 (9x19)",
            InventoryItem(name="Магазин 9x19 (12)", price=20, slot="mag", ammo=0, max_ammo=12, ammo_type="9x19", tags=("сталь",)),
        ),
        (
            "mag_rev",
            "Пустой спидлоадер 0/6 (.357)",
            InventoryItem(name="Спидлоадер .357 (6)", price=18, slot="mag", ammo=0, max_ammo=6, ammo_type=".357", tags=("сталь",)),
        ),
        (
            "mag_shotgun",
            "Патронташ 0/6 (12к)",
            InventoryItem(name="Спидлоадер 12к (6)", price=18, slot="mag", ammo=0, max_ammo=6, ammo_type="12к", tags=("сталь",)),
        ),
        (
            "mag_rifle",
            "Пустой магазин 0/30 (5.56)",
            InventoryItem(name="Магазин 5.56 (30)", price=35, slot="mag", ammo=0, max_ammo=30, ammo_type="5.56", tags=("сталь", "оружейный_узел")),
        ),
        (
            "mag_sniper",
            "Пустой магазин 0/5 (.308)",
            InventoryItem(name="Магазин .308 (5)", price=30, slot="mag", ammo=0, max_ammo=5, ammo_type=".308", tags=("сталь",)),
        ),
        (
            "mag_lmg",
            "Пустой короб 0/80 (7.62)",
            InventoryItem(name="Короб 7.62 (80)", price=70, slot="mag", ammo=0, max_ammo=80, ammo_type="7.62", tags=("сталь", "оружейный_узел")),
        ),
        (
            "bul_9x19",
            "Пачка 12 патр. (9x19)",
            InventoryItem(name="Патроны 9x19", qty=12, price=2, slot="bullets", ammo_type="9x19", tags=("сталь",)),
        ),
        (
            "bul_357",
            "Пачка 6 патр. (.357)",
            InventoryItem(name="Патроны .357", qty=6, price=3, slot="bullets", ammo_type=".357", tags=("сталь",)),
        ),
        (
            "bul_12g",
            "Пачка 6 патр. (12к)",
            InventoryItem(name="Картечь 12к", qty=6, price=3, slot="bullets", ammo_type="12к", tags=("сталь",)),
        ),
        (
            "bul_556",
            "Пачка 30 патр. (5.56)",
            InventoryItem(name="Патроны 5.56", qty=30, price=2, slot="bullets", ammo_type="5.56", tags=("сталь",)),
        ),
        (
            "bul_308",
            "Пачка 5 патр. (.308)",
            InventoryItem(name="Патроны .308", qty=5, price=6, slot="bullets", ammo_type=".308", tags=("сталь",)),
        ),
        (
            "bul_762",
            "Пачка 40 патр. (7.62)",
            InventoryItem(name="Патроны 7.62", qty=40, price=3, slot="bullets", ammo_type="7.62", tags=("сталь",)),
        ),
    ),
    "meds": (
        (
            "med_ipp",
            "+4 HP | Стабилизирует тяж. / лечит лёгк. конечность",
            InventoryItem(name="ИПП / Бинт", price=45, slot="medkit", note="+4 HP | Стаб. тяжёлую травму", tags=("медицина", "ткань")),
        ),
        (
            "med_kit",
            "+6 HP | Лечит 1 лёгкую + стаб. 1 тяжёлую травму",
            InventoryItem(name="Полевая аптечка", price=85, slot="medkit", note="+6 HP | Лечит 1 лёгкую травму", tags=("медицина",)),
        ),
        (
            "med_splint",
            "+2 HP | Лечит лёгкие травмы рук/ног, стаб. тяжёлые",
            InventoryItem(name="Шина / Фиксатор", price=50, slot="medkit", note="+2 HP | Лечение травм рук и ног", tags=("медицина", "ткань", "пластик")),
        ),
        (
            "med_neuro",
            "+2 HP | Лечит лёгкие травмы головы, стаб. тяжёлые",
            InventoryItem(name="Офтальмо-гель / Нейро-спрей", price=75, slot="medkit", note="+2 HP | Лечение травм головы и глаз", tags=("медицина", "химия")),
        ),
        (
            "med_pneumo",
            "+3 HP | Лечит лёгкие травмы торса/лёгких, стаб. тяжёлые",
            InventoryItem(name="Пневмопластырь", price=85, slot="medkit", note="+3 HP | Лечение травм торса и лёгких", tags=("медицина", "химия", "ткань")),
        ),
        (
            "med_surg",
            "+4 HP | Полностью лечит 1 тяжёлую травму",
            InventoryItem(name="Полевой хирургический набор", price=190, slot="medkit", note="+4 HP | Лечит тяжёлые травмы", tags=("медицина", "инструмент", "металл")),
        ),
        (
            "stim_std",
            "+4 HP, +2 к атаке и стаб. 1 тяж. травмы",
            InventoryItem(name="Боевой стимулятор", price=110, slot="stim", note="+4 HP, +2 к след. атаке и стаб. шока", tags=("медицина", "стимулятор")),
        ),
        (
            "stim_pro",
            "+8 HP, +2 к атаке и стаб. 1 тяж. травмы",
            InventoryItem(name="Супер-стимулятор", price=180, slot="stim", note="+8 HP, +2 к след. атаке и стаб. шока", tags=("медицина", "стимулятор")),
        ),
        (
            "med_repair",
            "Восстанавливает ПБ брони",
            InventoryItem(name="Ремнабор брони", price=75, slot="misc", note="Инструмент для починки брони", tags=("металл", "инструмент")),
        ),
    ),
    "food": (
        (
            "food_noodles",
            "+3 HP, +4 ⚡ | Базовый перекус",
            InventoryItem(name="Упаковка лапши / сухих галет", price=15, note="+3 HP, +4 ⚡", tags=("еда",)),
        ),
        (
            "food_water",
            "+2 HP, +3 ⚡ | Чистая вода",
            InventoryItem(name="Бутылка питьевой воды (1.5 л)", price=14, note="+2 HP, +3 ⚡", tags=("вода",)),
        ),
        (
            "food_irp",
            "+4 HP, +6 ⚡ | Плотный сухпаёк",
            InventoryItem(name="Армейский сухпаёк (ИРП)", price=40, note="+4 HP, +6 ⚡", tags=("еда", "вода")),
        ),
        (
            "alc_beer",
            "+1 HP, +2 ⚡ | Хмель: +1 хар, -1 укл",
            InventoryItem(name="Пиво «Ржавый болт»", price=16, note="+1 HP, +2 ⚡ | Хмель (+1 хар, -1 укл)", tags=("еда", "спирт")),
        ),
        (
            "alc_moonshine",
            "+3 ⚡ | Градус: +1 атк, -2 укл, -1 иниц",
            InventoryItem(name="Самогон «Первач»", price=25, note="+3 ⚡ | Градус (+1 атк, -2 укл, -1 иниц)", tags=("еда", "спирт")),
        ),
        (
            "alc_whiskey",
            "+2 HP, +4 ⚡ | Выдержка: +2 хар, +1 атк, -1 укл",
            InventoryItem(name="Виски «Космодром»", price=75, note="+2 HP, +4 ⚡ | Выдержка (+2 хар, +1 атк, -1 укл)", tags=("еда", "спирт")),
        ),
        (
            "alc_absinthe",
            "+1 HP, +3 ⚡ | Драйв: +2 атк, +1 хар, -2 укл, -1 иниц",
            InventoryItem(name="Абсент «Зелёная пыль»", price=140, note="+1 HP, +3 ⚡ | Драйв (+2 атк, +1 хар, -2 укл, -1 иниц)", tags=("еда", "спирт")),
        ),
        (
            "cig_cheap",
            "+1 ⚡ | Никотин: +1 иниц, -1 укл",
            InventoryItem(name="Пачка сигарет «Дым-9»", price=18, note="+1 ⚡ | Никотин (+1 иниц, -1 укл)", tags=("еда", "химия")),
        ),
        (
            "cig_cigar",
            "+2 ⚡ | Сигарный дым: +1 хар, +1 иниц, -1 укл",
            InventoryItem(name="Сигара «Командор»", price=45, note="+2 ⚡ | Сигарный дым (+1 хар, +1 иниц, -1 укл)", tags=("еда", "химия")),
        ),
        (
            "cig_menthol",
            "+1 HP, +2 ⚡ | Холодный фокус: +2 иниц, -1 хар",
            InventoryItem(name="Ментоловые стики «Крио»", price=85, note="+1 HP, +2 ⚡ | Холодный фокус (+2 иниц, -1 хар)", tags=("еда", "химия")),
        ),
        (
            "tinc_herb",
            "+3 HP, +3 ⚡ | Покой: +1 укл, -1 иниц",
            InventoryItem(name="Травяная настойка на спирту", price=40, note="+3 HP, +3 ⚡ | Травяной покой (+1 укл, -1 иниц)", tags=("еда", "спирт", "медицина")),
        ),
        (
            "tinc_pepper",
            "+2 HP, +4 ⚡ | Прогрев: +1 атк, -1 укл",
            InventoryItem(name="Перцовка «Сталкер»", price=50, note="+2 HP, +4 ⚡ | Огненный прогрев (+1 атк, -1 укл)", tags=("еда", "спирт", "медицина")),
        ),
        (
            "tinc_ginseng",
            "+3 HP, +5 ⚡ | Тонус: +1 атк, +1 иниц, -1 хар",
            InventoryItem(name="Настойка «Бодряк»", price=95, note="+3 HP, +5 ⚡ | Женьшеневый тонус (+1 атк, +1 иниц, -1 хар)", tags=("еда", "спирт", "медицина")),
        ),
        (
            "drug_joint",
            "+1 HP, +3 ⚡ | Релакс: +2 хар, -2 иниц, -1 атк",
            InventoryItem(name="Косяк «Зелёный луг»", price=35, note="+1 HP, +3 ⚡ | Расслабление (+2 хар, -2 иниц, -1 атк)", tags=("еда", "химия", "стимулятор")),
        ),
        (
            "drug_spark",
            "+5 ⚡ | Разгон: +2 иниц, +1 атк, -2 укл",
            InventoryItem(name="Таблетки «Искра»", price=90, note="+5 ⚡ | Разгон (+2 иниц, +1 атк, -2 укл)", tags=("еда", "химия", "стимулятор")),
        ),
        (
            "drug_breeze",
            "+2 HP, +4 ⚡ | Эйфория: +2 укл, +1 хар, -1 атк",
            InventoryItem(name="Ингалятор «Лёгкий бриз»", price=120, note="+2 HP, +4 ⚡ | Эйфория (+2 укл, +1 хар, -1 атк)", tags=("еда", "химия", "стимулятор")),
        ),
        (
            "drug_neuro",
            "+2 HP, +6 ⚡ | Гиперфокус: +2 атк, +2 иниц, -2 хар",
            InventoryItem(name="Капсулы «Нейро-Фокус»", price=260, note="+2 HP, +6 ⚡ | Гиперфокус (+2 атк, +2 иниц, -2 хар)", tags=("еда", "химия", "стимулятор")),
        ),
    ),
}


_MATERIAL_ALIASES: dict[str, str] = {
    "сталь": "металл",
    "кевлар": "ткань",
}

def get_charisma_shop_rates(charisma: int) -> tuple[float, float]:
    """Return (buy_multiplier, sell_multiplier) for a character's Charisma (-2..+4).

    Buy: 100% - 4% per CHA (108% at -2 .. 84% at +4).
    Sell: 55% + 3% per CHA (49% at -2 .. 67% at +4), strictly below buy to prevent arbitrage.
    """
    cha = max(STAT_MIN, min(SHOP_CHA_CAP, int(charisma)))
    buy_mult = round(1.0 - cha * 0.04, 2)
    sell_mult = round(0.55 + cha * 0.03, 2)
    return buy_mult, sell_mult


def calc_shop_buy_price(base_price: int, charisma: int) -> int:
    """Compute final purchase price adjusted by Charisma."""
    base = max(0, int(base_price))
    if base == 0:
        return 0
    buy_mult, _ = get_charisma_shop_rates(charisma)
    return max(1, round(base * buy_mult))


def calc_shop_sell_price(base_price: int, charisma: int) -> int:
    """Compute final unit sell payout adjusted by Charisma."""
    base = max(0, int(base_price))
    if base == 0:
        return 0
    _, sell_mult = get_charisma_shop_rates(charisma)
    return max(1, round(base * sell_mult))


CRAFT_DIFFICULTIES: dict[str, int] = {
    "craft_ipp": 7,
    "craft_splint": 7,
    "craft_neuro": 10,
    "craft_pneumo": 10,
    "craft_medkit": 10,
    "craft_stim": 13,
    "craft_surg": 15,
    "craft_frag": 10,
    "craft_emp": 15,
    "craft_vest": 7,
    "craft_plate": 13,
    "craft_helmet": 10,
    "craft_rig": 10,
    "craft_deck": 13,
    "craft_knife": 7,
    "craft_cleaver": 10,
    "craft_pipe_pistol": 10,
    "craft_shotgun": 15,
    "craft_ammo_9x19": 7,
    "craft_ammo_556": 10,
    "craft_ammo_762": 13,
    "craft_repair_kit": 10,
    "craft_imp_neuro_coproc": 13,
    "craft_imp_myomer_frame": 13,
    "craft_imp_cyber_optics": 10,
    "craft_imp_synapse_booster": 15,
    "craft_imp_kevlar_mesh": 13,
}


def get_craft_difficulty(recipe_key: str) -> int:
    """Return skill check DC for a crafting recipe (default 10)."""
    return CRAFT_DIFFICULTIES.get(recipe_key, 10)


def craft_difficulty_label(dc: int) -> str:
    """Return human-readable difficulty tier for a crafting DC."""
    if dc <= 7:
        return "Лёгкий"
    if dc <= 10:
        return "Средний"
    if dc <= 13:
        return "Сложный"
    return "Эксперт"


CRAFT_CATEGORIES: tuple[tuple[str, str], ...] = (
    ("meds", "💊 Медицина и гранаты"),
    ("armor", "🛡 Броня и разгрузки"),
    ("weapons", "🔫 Оружие и патроны"),
    ("implants", "🧬 Импланты"),
)

CRAFT_RECIPES: dict[
    str, tuple[tuple[str, str, dict[str, int], InventoryItem], ...]
] = {
    "meds": (
        (
            "craft_ipp",
            "+4 HP | Стаб. тяжёлой / лёгк. конечности",
            {"ткань": 2, "медицина": 1},
            InventoryItem(
                name="ИПП / Бинт",
                price=45,
                slot="medkit",
                note="+4 HP | Стаб. тяжёлую травму",
                tags=("медицина", "ткань"),
            ),
        ),
        (
            "craft_splint",
            "+2 HP | Лечит лёгкие травмы рук/ног",
            {"ткань": 1, "пластик": 1, "медицина": 1},
            InventoryItem(
                name="Шина / Фиксатор",
                price=50,
                slot="medkit",
                note="+2 HP | Лечение травм рук и ног",
                tags=("медицина", "ткань", "пластик"),
            ),
        ),
        (
            "craft_neuro",
            "+2 HP | Лечит лёгкие травмы головы",
            {"медицина": 2, "химия": 1},
            InventoryItem(
                name="Офтальмо-гель / Нейро-спрей",
                price=75,
                slot="medkit",
                note="+2 HP | Лечение травм головы и глаз",
                tags=("медицина", "химия"),
            ),
        ),
        (
            "craft_pneumo",
            "+3 HP | Лечит лёгкие травмы торса",
            {"медицина": 2, "химия": 1, "ткань": 1},
            InventoryItem(
                name="Пневмопластырь",
                price=85,
                slot="medkit",
                note="+3 HP | Лечение травм торса и лёгких",
                tags=("медицина", "химия", "ткань"),
            ),
        ),
        (
            "craft_medkit",
            "+6 HP | Лечит 1 лёгкую травму",
            {"медицина": 2, "пластик": 1, "ткань": 1},
            InventoryItem(
                name="Полевая аптечка",
                price=85,
                slot="medkit",
                note="+6 HP | Лечит 1 лёгкую травму",
                tags=("медицина",),
            ),
        ),
        (
            "craft_stim",
            "+4 HP и +2 к атаке",
            {"медицина": 2, "химия": 2},
            InventoryItem(
                name="Боевой стимулятор",
                price=110,
                slot="stim",
                note="+4 HP, +2 к след. атаке и стаб. шока",
                tags=("медицина", "стимулятор"),
            ),
        ),
        (
            "craft_surg",
            "+4 HP | Лечит 1 тяжёлую травму",
            {"медицина": 3, "инструмент": 1, "металл": 1},
            InventoryItem(
                name="Полевой хирургический набор",
                price=190,
                slot="medkit",
                note="+4 HP | Лечит тяжёлые травмы",
                tags=("медицина", "инструмент", "металл"),
            ),
        ),
        (
            "craft_frag",
            "Взрыв 2d6 (в слот)",
            {"металл": 2, "химия": 2, "крепёж": 1},
            InventoryItem(
                name="Осколочная граната",
                price=90,
                slot="grenade",
                damage_expr="2d6",
                note="Взрыв 2d6 урона по цели/группе",
                tags=("взрывчатка", "металл"),
            ),
        ),
        (
            "craft_emp",
            "ЭМИ 2d4 по технике",
            {"электроника": 2, "аккумулятор": 1, "металл": 1},
            InventoryItem(
                name="ЭМИ-граната",
                price=120,
                slot="grenade",
                damage_expr="2d4",
                note="ЭМИ-импульс против дронов и мехов",
                tags=("электроника", "взрывчатка"),
            ),
        ),
    ),
    "armor": (
        (
            "craft_vest",
            "Броня | КЗ 2 • ПБ 8/8",
            {"ткань": 3, "резина": 1},
            InventoryItem(
                name="Самодельный бронежилет",
                price=65,
                slot="armor",
                armor_def="КЗ 2",
                armor_kz=2,
                durability=8,
                max_durability=8,
                tags=("ткань", "броня"),
            ),
        ),
        (
            "craft_plate",
            "Броня | КЗ 4 • ПБ 14/14",
            {"металл": 3, "ткань": 3, "крепёж": 2},
            InventoryItem(
                name="Усиленный бронежилет",
                price=175,
                slot="armor",
                armor_def="КЗ 4",
                armor_kz=4,
                durability=14,
                max_durability=14,
                tags=("сталь", "кевлар", "броня"),
            ),
        ),
        (
            "craft_helmet",
            "Шлем | КЗ 3 • ПБ 9/9",
            {"металл": 2, "пластик": 1, "резина": 1},
            InventoryItem(
                name="Кустарный шлем",
                price=85,
                slot="helmet",
                armor_def="КЗ 3",
                armor_kz=3,
                durability=9,
                max_durability=9,
                tags=("сталь", "броня"),
            ),
        ),
        (
            "craft_rig",
            "Разгрузка (3 слота)",
            {"ткань": 3, "пластик": 1, "крепёж": 1},
            InventoryItem(
                name="Тактическая разгрузка",
                price=100,
                slot="clothing",
                rig_slots=3,
                rig_items=(None, None, None),
                note="3 слота подсумков",
                tags=("ткань", "пластик"),
            ),
        ),
        (
            "craft_deck",
            "Кибердека (RAM 5, +1)",
            {"электроника": 3, "память": 1, "аккумулятор": 1},
            InventoryItem(
                name="Полевая кибердека",
                price=290,
                slot="deck",
                attack_expr="+1",
                rig_slots=5,
                note="RAM 5 • Взлом +1",
                tags=("электроника", "память"),
            ),
        ),
    ),
    "weapons": (
        (
            "craft_knife",
            "+1 | 1d4+1",
            {"металл": 2, "резина": 1},
            InventoryItem(
                name="Боевой нож",
                price=40,
                slot="weapon",
                attack_expr="+1",
                damage_expr="1d4+1",
                tags=("сталь",),
            ),
        ),
        (
            "craft_cleaver",
            "+1 | 1d8+1 | Тяж. ближ.",
            {"металл": 3, "титан": 1, "инструмент": 1},
            InventoryItem(
                name="Силовой тесак",
                price=145,
                slot="weapon",
                attack_expr="+1",
                damage_expr="1d8+1",
                tags=("металл", "инструмент", "тяжёлое_холодное"),
            ),
        ),
        (
            "craft_pipe_pistol",
            "+1 | 1d6+1 | 9x19 (12)",
            {"металл": 3, "крепёж": 2, "инструмент": 1},
            InventoryItem(
                name="Самодельный пистолет",
                price=110,
                slot="weapon",
                attack_expr="+1",
                damage_expr="1d6+1",
                ammo=12,
                max_ammo=12,
                ammo_type="9x19",
                allow_single=True,
                allow_burst=False,
                allow_auto=False,
                tags=("сталь", "оружейный_узел"),
            ),
        ),
        (
            "craft_shotgun",
            "+2 | 2d6 | 12к (6)",
            {"металл": 4, "крепёж": 2, "пластик": 1, "инструмент": 1},
            InventoryItem(
                name="Полевой дробовик",
                price=195,
                slot="weapon",
                attack_expr="+2",
                damage_expr="2d6",
                ammo=6,
                max_ammo=6,
                ammo_type="12к",
                allow_single=True,
                allow_burst=False,
                allow_auto=False,
                tags=("сталь", "оружейный_узел"),
            ),
        ),
        (
            "craft_ammo_9x19",
            "Пачка 15 патр. (9x19)",
            {"металл": 1, "химия": 1},
            InventoryItem(
                name="Патроны 9x19",
                qty=15,
                price=2,
                slot="bullets",
                ammo_type="9x19",
                tags=("сталь",),
            ),
        ),
        (
            "craft_ammo_556",
            "Пачка 20 патр. (5.56)",
            {"металл": 2, "химия": 1},
            InventoryItem(
                name="Патроны 5.56",
                qty=20,
                price=2,
                slot="bullets",
                ammo_type="5.56",
                tags=("сталь",),
            ),
        ),
        (
            "craft_ammo_762",
            "Пачка 30 патр. (7.62)",
            {"металл": 3, "химия": 2},
            InventoryItem(
                name="Патроны 7.62",
                qty=30,
                price=2,
                slot="bullets",
                ammo_type="7.62",
                tags=("сталь",),
            ),
        ),
        (
            "craft_repair_kit",
            "Ремнабор брони",
            {"металл": 2, "ткань": 2, "инструмент": 1},
            InventoryItem(
                name="Ремнабор брони",
                price=75,
                slot="misc",
                note="Инструмент для починки брони",
                tags=("металл", "инструмент"),
            ),
        ),
    ),
    "implants": (
        (
            "craft_imp_neuro_coproc",
            "🧠 Нейро | +1 Интеллект (до +6), +1 max RAM, +1 к крафту",
            {"электроника": 3, "медь": 2, "медицина": 2},
            InventoryItem(
                name="Нейро-сопроцессор",
                price=220,
                slot="implant",
                note="🧠 Нейро | +1 Интеллект (до +6), +1 max RAM, +1 к крафту",
                tags=("электроника", "медь", "медицина"),
            ),
        ),
        (
            "craft_imp_myomer_frame",
            "🦴 Скелет | +1 Сила (до +6), без штрафов тяж. брони, +3 рюкзак",
            {"титан": 2, "металл": 3, "медицина": 2, "крепёж": 2},
            InventoryItem(
                name="Миомерный каркас",
                price=250,
                slot="implant",
                note="🦴 Скелет | +1 Сила (до +6), нет штрафов тяж. брони/двуруч., +3 рюкзак",
                tags=("титан", "металл", "медицина"),
            ),
        ),
        (
            "craft_imp_cyber_optics",
            "👁 Рефлексы | +1 к отриц. моду дистанции, -2 DC травм глаз",
            {"оптика": 2, "электроника": 2, "медицина": 1},
            InventoryItem(
                name="Кибер-оптика",
                price=200,
                slot="implant",
                note="👁 Рефлексы/Оптика | +1 к отриц. моду дистанции (не выше 0), -2 DC травм глаз",
                tags=("оптика", "электроника", "медицина"),
            ),
        ),
        (
            "craft_imp_synapse_booster",
            "👁 Рефлексы | +2 инициатива, +1 точность 1-й атаки раунда",
            {"электроника": 3, "аккумулятор": 2, "медицина": 2, "оптика": 1},
            InventoryItem(
                name="Бустер синапсов",
                price=280,
                slot="implant",
                note="👁 Рефлексы/Оптика | +2 инициатива, +1 к точности первой атаки каждого раунда",
                tags=("электроника", "аккумулятор", "медицина"),
            ),
        ),
        (
            "craft_imp_kevlar_mesh",
            "🛡 Подкожный | +1 КЗ тела (до КЗ 7), +2 max HP",
            {"ткань": 3, "титан": 2, "медицина": 2},
            InventoryItem(
                name="Подкожная кевлар-сетка",
                price=240,
                slot="implant",
                note="🛡 Подкожный слой | +1 КЗ тела (не головы, до КЗ 7), +2 max HP",
                tags=("ткань", "титан", "медицина"),
            ),
        ),
    ),
}


def get_item_material_units(it: InventoryItem) -> dict[str, int]:
    """Return per-unit crafting material yields for an InventoryItem (with aliases)."""
    if not it.tags or it.slot == "bullets":
        return {}
    low_tags = {str(t).strip().lstrip("#").lower() for t in it.tags}
    is_consumable_tag = bool(low_tags & {"еда", "вода", "спирт", "стимулятор"}) or (
        it.slot in ("medkit", "stim") and "инструмент" not in low_tags
    )
    if is_consumable_tag and it.slot not in ("weapon", "armor", "helmet") and "инструмент" not in low_tags:
        mult = 1
    else:
        mult = material_yield_multiplier(rarity=it.rarity, price=it.price)
    units: dict[str, int] = {}
    for raw_tag in it.tags:
        clean = str(raw_tag).strip().lstrip("#")
        if not clean:
            continue
        m = re.match(r"^(.*?)X(\d+)$", clean)
        if m:
            base = m.group(1).strip().lower()
            amt = max(1, int(m.group(2)))
        else:
            base = clean.lower()
            amt = mult
        if not base:
            continue
        canonical = _MATERIAL_ALIASES.get(base, base)
        units[canonical] = units.get(canonical, 0) + amt
    return units


def get_stash_materials(char: Character) -> dict[str, int]:
    """Aggregate total available crafting materials from the character's stash only."""
    totals: dict[str, int] = {}
    for it in char.stash_items:
        qty = max(1, it.qty)
        for mat, amt in get_item_material_units(it).items():
            totals[mat] = totals.get(mat, 0) + amt * qty
    return totals


UPGRADE_OPTIONS: dict[str, tuple[tuple[str, str, dict[str, int]], ...]] = {
    "weapon": (
        ("up_sight", "🎯 Коллиматор (+1 атака)", {"оптика": 1, "металл": 1, "крепёж": 1}),
        ("up_barrel", "💥 Усиленный ствол (+1 урон)", {"металл": 3, "титан": 1, "инструмент": 1}),
        ("up_mag", "🔋 Расширенный магазин (+50% П.)", {"пластик": 2, "металл": 1, "крепёж": 1}),
    ),
    "armor": (
        ("up_plates", "🛡 Титановые пластины (+1 КЗ, +4 ПБ)", {"титан": 2, "металл": 2, "ткань": 1}),
        ("up_lining", "🧵 Усиленная подкладка (+5 ПБ)", {"ткань": 3, "резина": 1, "крепёж": 1}),
    ),
}


SHIP_MAX_SLOTS = 5
SHIP_HULL_LEVELS: dict[int, dict[str, object]] = {
    1: {"slots": 3, "armor": 100, "shield": 50, "credits": 0, "mats": {}},
    2: {
        "slots": 4,
        "armor": 160,
        "shield": 90,
        "credits": 300,
        "mats": {"металл": 4, "титан": 2, "электроника": 2},
    },
    3: {
        "slots": 5,
        "armor": 240,
        "shield": 150,
        "credits": 600,
        "mats": {"титан": 5, "металл": 5, "электроника": 3, "аккумулятор": 2},
    },
}

# (key, short_3char_tag, title, description, base_credits, base_materials)
SHIP_MODULES: tuple[tuple[str, str, str, str, int, dict[str, int]], ...] = (
    (
        "workshop",
        "Мас",
        "🔧 Мастерская",
        "Верстак на борту; на Ур.2+ чинит броню за #металл ×1",
        120,
        {"металл": 3, "инструмент": 1, "крепёж": 2},
    ),
    (
        "medbay",
        "Мед",
        "🏥 Медблок",
        "Лечит HP на борту (+6 / +12 / фулл HP)",
        140,
        {"медицина": 3, "электроника": 1, "пластик": 2},
    ),
    (
        "armory",
        "Ору",
        "🔫 Оружейная",
        "Обслуживание оружия и снаряжения на борту",
        130,
        {"металл": 3, "крепёж": 2, "пластик": 1},
    ),
    (
        "cargo",
        "Трю",
        "📦 Грузовой трюм",
        "Хранилище и доступ к Схрону корвета",
        110,
        {"металл": 3, "ткань": 2, "крепёж": 2},
    ),
    (
        "reactor",
        "Реа",
        "⚡ Реактор",
        "Усиливает щиты корвета (+30 / +60 / +100)",
        160,
        {"электроника": 2, "аккумулятор": 2, "медь": 2},
    ),
    (
        "bridge",
        "Мос",
        "🧭 Капитанский мостик",
        "Головной отсек управления корветом и навигации",
        150,
        {"электроника": 2, "оптика": 1, "металл": 2},
    ),
    (
        "hangar",
        "Анг",
        "🤖 Ангар",
        "Отсек для хранения и обслуживания техники и мехов",
        150,
        {"металл": 4, "титан": 1, "электроника": 2},
    ),
    (
        "scanner",
        "Сен",
        "📡 Сенсорный отсек",
        "Дальняя разведка и навигация",
        150,
        {"оптика": 2, "электроника": 2, "титан": 1},
    ),
    (
        "palimpsest",
        "Пал",
        "📜 Палимпсест",
        "Древний аномальный отсек корвета",
        0,
        {"транс_материя": 1},
    ),
)
_SHIP_MOD_MAP = {m[0]: m for m in SHIP_MODULES}
_SHIP_NON_BUILDABLE_MODS = {"bridge", "palimpsest"}


def parse_ship_data(raw: str | dict[str, object] | None) -> dict[str, object]:
    """Normalize corvette state JSON."""
    data: dict[str, object] = {}
    if isinstance(raw, dict):
        data = raw
    elif isinstance(raw, str) and raw.strip():
        try:
            parsed = json.loads(raw)
            if isinstance(parsed, dict):
                data = parsed
        except json.JSONDecodeError:
            data = {}
    name = str(data.get("name") or "Корвет «Стрела»").strip() or "Корвет «Стрела»"
    hull = max(1, min(3, int(data.get("hull_level", 1) or 1)))
    raw_slots = data.get("slots")
    slots: list[dict[str, object] | None] = []
    if isinstance(raw_slots, list):
        for entry in raw_slots[:SHIP_MAX_SLOTS]:
            if isinstance(entry, dict) and entry.get("key") in _SHIP_MOD_MAP:
                slot_obj: dict[str, object] = {
                    "key": str(entry["key"]),
                    "level": max(1, min(3, int(entry.get("level", 1) or 1))),
                }
                if entry.get("broken"):
                    slot_obj["broken"] = True
                slots.append(slot_obj)
            else:
                slots.append(None)
    while len(slots) < SHIP_MAX_SLOTS:
        slots.append(None)
    # Slot 0 (head compartment) always holds the captain's bridge.
    if not (isinstance(slots[0], dict) and slots[0].get("key") == "bridge"):
        slots[0] = {"key": "bridge", "level": 1}
    return {"name": name, "hull_level": hull, "slots": slots}


def render_corvette_ascii(ship: dict[str, object]) -> str:
    """Render an arrow-shaped corvette ASCII schematic with the 5 module slots inside."""
    hull = int(ship.get("hull_level", 1))
    unlocked = int(SHIP_HULL_LEVELS[hull]["slots"])
    slots = list(ship.get("slots") or [None] * SHIP_MAX_SLOTS)

    def _lbl(idx: int) -> str:
        if idx >= unlocked:
            return f"{idx + 1}:🔒 "
        s = slots[idx] if idx < len(slots) else None
        if not s:
            return f"{idx + 1}:Пус"
        mod = _SHIP_MOD_MAP.get(str(s.get("key")))
        tag = mod[1] if mod else "Отс"
        return f"{idx + 1}:{tag}"

    s1, s2, s3, s4, s5 = (_lbl(i) for i in range(5))
    lines = [
        "                       ^",
        "                      /|\\",
        "                     / | \\",
        "                    /  |  \\",
        "                   /  /_\\  \\",
        "                  /  /   \\  \\",
        f"                 /  |{s1}|  \\",
        "                /   |_____|   \\",
        "               /   /       \\   \\",
        f"              /   |  {s2}  |   \\",
        "             /____|_________|____\\",
        "            /|                   |\\",
        "           / |  ┌─────┐ ┌─────┐  | \\",
        f"          /  |  │{s3}│ │{s4}│  |  \\",
        "         /  /|  └─────┘ └─────┘  |\\  \\",
        "        /  / |        | |        | \\  \\",
        "       /__/  |    ┌─────────┐    |  \\__\\",
        f"      /|  |  |    │  {s5}  │    |  |  |\\",
        "     / |  |  |    └─────────┘    |  |  | \\",
        "    /  |__|__|___________________|__|__|  \\",
        "   /____/   \\____/   \\___/   \\____/   \\____\\",
        "   |  |      /||\\     /|\\     /||\\      |  |",
        "   \\__/      \\||/     \\|/     \\||/      \\__/",
        "             (  )     ( )     (  )",
        "              \\/       v       \\/",
    ]
    return "\n".join(lines)


def parse_armor_kz(armor_def: str) -> int:
    """Extract numeric armor threshold (КЗ) from text like 'КЗ 4' or '4'."""
    m = re.search(r"\d+", armor_def or "")
    return max(0, int(m.group(0))) if m else 0


def effective_armor_kz(kz: int, durability: int, max_durability: int) -> int:
    """Compute effective armor threshold factoring in durability degradation."""
    if kz <= 0:
        return 0
    if max_durability <= 0:
        return kz
    if durability <= 0:
        return 0
    if durability * 2 <= max_durability:
        return max(1, (kz + 1) // 2)
    return kz


@dataclass(frozen=True)
class ArmorHitResult:
    incoming_dmg: int
    eff_kz: int
    new_eff_kz: int
    ricochet: bool
    penetrated: bool
    hp_damage: int
    durability_loss: int
    new_durability: int
    max_durability: int


def resolve_armor_hit(
    incoming_dmg: int,
    kz: int,
    durability: int,
    max_durability: int,
) -> ArmorHitResult:
    """Resolve an incoming hit against armor threshold (КЗ) and durability (ПБ)."""
    dmg = max(0, int(incoming_dmg))
    eff_kz = effective_armor_kz(kz, durability, max_durability)
    if eff_kz <= 0:
        return ArmorHitResult(
            incoming_dmg=dmg,
            eff_kz=0,
            new_eff_kz=0,
            ricochet=False,
            penetrated=True,
            hp_damage=dmg,
            durability_loss=0,
            new_durability=max(0, durability),
            max_durability=max(0, max_durability),
        )

    if dmg < eff_kz:
        loss = 1 if (durability > 0 and dmg >= max(2, eff_kz // 2)) else 0
        new_dur = max(0, durability - loss)
        return ArmorHitResult(
            incoming_dmg=dmg,
            eff_kz=eff_kz,
            new_eff_kz=effective_armor_kz(kz, new_dur, max_durability),
            ricochet=True,
            penetrated=False,
            hp_damage=0,
            durability_loss=loss,
            new_durability=new_dur,
            max_durability=max_durability,
        )

    hp_dmg = max(1, dmg - eff_kz) if dmg > 0 else 0
    loss = (3 if dmg >= eff_kz + 4 else 2) if durability > 0 else 0
    new_dur = max(0, durability - loss)
    return ArmorHitResult(
        incoming_dmg=dmg,
        eff_kz=eff_kz,
        new_eff_kz=effective_armor_kz(kz, new_dur, max_durability),
        ricochet=False,
        penetrated=True,
        hp_damage=hp_dmg,
        durability_loss=loss,
        new_durability=new_dur,
        max_durability=max_durability,
    )


def boost_burst_damage_expr(damage_expr: str) -> str:
    """Boost single-die weapon damage (+1 die) for armor-piercing burst fire."""
    expr = (damage_expr or "").strip()
    m = re.match(r"^(\d*)d(\d+)(.*)$", expr, flags=re.IGNORECASE)
    if not m:
        return expr
    count = int(m.group(1) or "1")
    sides = m.group(2)
    tail = m.group(3)
    return f"{count + 1}d{sides}{tail}"


def boost_headshot_damage_expr(damage_expr: str) -> str:
    """Add +1 precision damage bonus for aimed headshots (paired with -1 КЗ on infantry)."""
    return apply_damage_bonus(damage_expr, 1)


def apply_damage_bonus(damage_expr: str, bonus: int) -> str:
    """Add flat numeric bonus to a weapon damage expression like '1d8+1' -> '1d8+2'."""
    expr = (damage_expr or "").strip() or "1d6"
    m = re.match(r"^(\d*d\d+)([+-]\d+)?(.*)$", expr, flags=re.IGNORECASE)
    if not m:
        return f"{expr}+{bonus}" if bonus >= 0 else f"{expr}{bonus}"
    dice_part = m.group(1)
    cur_mod = int(m.group(2)) if m.group(2) else 0
    tail = m.group(3) or ""
    new_mod = cur_mod + bonus
    if new_mod > 0:
        return f"{dice_part}+{new_mod}{tail}"
    if new_mod < 0:
        return f"{dice_part}{new_mod}{tail}"
    return f"{dice_part}{tail}"


def parse_inventory_data(raw: str) -> list[InventoryItem]:
    """Parse inventory from JSON list or migrate legacy plain-text lines."""
    text = (raw or "").strip()
    if not text:
        return []
    if text.startswith("["):
        try:
            loaded = json.loads(text)
            if isinstance(loaded, list):
                return [InventoryItem.from_dict(x) for x in loaded if isinstance(x, dict)]
        except json.JSONDecodeError:
            pass
    # Legacy plain-text fallback
    items: list[InventoryItem] = []
    for line in text.splitlines():
        clean = line.strip().lstrip("•-*").strip()
        if clean:
            items.append(InventoryItem(name=clean))
    return items


def dump_inventory_data(items: list[InventoryItem] | tuple[InventoryItem, ...]) -> str:
    return json.dumps([item.to_dict() for item in items], ensure_ascii=False)


def format_inventory_summary_text(items: tuple[InventoryItem, ...]) -> str:
    lines: list[str] = []
    for it in items:
        qty_s = f" ×{it.qty}" if it.qty > 1 else ""
        price_s = f" ({it.price} кр.)" if it.price > 0 else ""
        lines.append(f"• {it.name}{qty_s}{price_s}")
    return "\n".join(lines)


INVENTORY_BUCKETS: tuple[str, ...] = ("backpack", "stash", "equipment")
BUCKET_META: dict[str, tuple[str, str, str]] = {
    "backpack": ("🎒", "Рюкзак", "inventory"),
    "stash": ("📦", "Схрон", "stash"),
    "equipment": ("⚔️", "Снаряжение", "equipment"),
}


@dataclass(frozen=True)
class Character:
    id: int
    user_id: int
    is_active: bool
    name: str
    age: str
    height: str
    summary: str
    stats: dict[str, int]
    hp: int
    max_hp: int
    credits: int
    inventory_items: tuple[InventoryItem, ...]
    stash_items: tuple[InventoryItem, ...]
    equipment_items: tuple[InventoryItem, ...]
    photo_file_id: str | None
    updated_at: str
    combat_stats: dict[str, int] = field(default_factory=dict)
    has_ship: bool = False
    ship_data: dict[str, object] = field(default_factory=lambda: parse_ship_data(None))
    energy: int = 10
    max_energy: int = 10
    active_effects: tuple[dict[str, object], ...] = ()
    injuries: dict[str, dict[str, object]] = field(default_factory=dict)
    implants: tuple[str, ...] = ()
    mech_data: dict[str, object] = field(default_factory=lambda: parse_mech_data(None))

    def get_bucket_items(self, bucket: str) -> tuple[InventoryItem, ...]:
        if bucket == "stash":
            return self.stash_items
        if bucket == "equipment":
            return self.equipment_items
        return self.inventory_items

    @property
    def inventory(self) -> str:
        return format_inventory_summary_text(self.inventory_items)


def default_stats() -> dict[str, int]:
    return {name: 0 for name in STAT_NAMES}


def calc_base_hp(constitution: int) -> int:
    return max(8, 16 + constitution * 2)


def calc_base_max_energy(constitution: int) -> int:
    return max(6, DEFAULT_MAX_ENERGY + constitution)


def calc_evasion(reaction: int) -> int:
    return 10 + min(COMBAT_REACTION_CAP, reaction)


def get_backpack_soft_limit(char: Character) -> int:
    """Return backpack soft capacity scaled by Strength and Myomer implant."""
    imp = get_implant_totals(char.implants)
    eff_str = min(INFANTRY_STRENGTH_CAP, char.stats.get("Сила", 0) + imp["str"])
    return max(10, BACKPACK_SOFT_LIMIT + eff_str * 2 + imp["backpack"])


# ── Cyberdecks, Hacking Scripts, Implants, Mechs, Companion Drones (v2.2) ────

# key -> (title, ram_cost, min_dist, max_dist, sl_mod, needs_tech, description)
HACK_SCRIPTS: dict[str, tuple[str, int, int, int, int, bool, str]] = {
    "short_circuit": (
        "⚡ Замыкание",
        2,
        0,
        3,
        0,
        True,
        "2d4 (техника) / 1d4+1 (киборг) сквозь КЗ + снятие 1 баффа",
    ),
    "optic_jam": (
        "👁 Сбой оптики",
        1,
        0,
        4,
        0,
        False,
        "Подавление (-2 атк), срыв укрытия и пассивок уклонения",
    ),
    "ping_vuln": (
        "📡 Пинг-уязвимость",
        2,
        0,
        4,
        0,
        False,
        "-2 уклонения и -1 КЗ цели до след. хода хакера",
    ),
    "hijack": (
        "🤖 Перехват",
        3,
        0,
        2,
        2,
        True,
        "Дрон/турель пропускает ход и бьёт союзника (1 раз на цель)",
    ),
}

IMPLANT_ZONES: dict[str, str] = {
    "neuro": "🧠 Нейро",
    "skeleton": "🦴 Скелет",
    "reflex": "👁 Рефлексы/Оптика",
    "subdermal": "🛡 Подкожный слой",
}

# key -> (name, zone_key, base_price, description, bonuses_dict)
IMPLANTS_CATALOG: dict[str, tuple[str, str, int, str, dict[str, int]]] = {
    "neuro_coproc": (
        "Нейро-сопроцессор",
        "neuro",
        380,
        "+1 Интеллект (до +6), +1 max RAM, +1 к крафту",
        {"int": 1, "ram": 1, "craft": 1},
    ),
    "myomer_frame": (
        "Миомерный каркас",
        "skeleton",
        420,
        "+1 Сила (до +6), нет штрафов тяж. брони/двуруч., +3 рюкзак",
        {"str": 1, "no_heavy_pen": 1, "backpack": 3},
    ),
    "cyber_optics": (
        "Кибер-оптика",
        "reflex",
        340,
        "+1 к отриц. моду дистанции (не выше 0), -2 DC травм глаз",
        {"dist_fix": 1, "eye_prot": 2},
    ),
    "synapse_booster": (
        "Бустер синапсов",
        "reflex",
        480,
        "+2 инициатива, +1 к точности первой атаки каждого раунда",
        {"init": 2, "first_atk": 1},
    ),
    "kevlar_mesh": (
        "Подкожная кевлар-сетка",
        "subdermal",
        400,
        "+1 КЗ тела (не головы, до КЗ 7), +2 max HP",
        {"body_kz": 1, "hp": 2},
    ),
}


def parse_implants(raw: object) -> tuple[str, ...]:
    if not raw:
        return ()
    data = raw
    if isinstance(raw, str):
        try:
            data = json.loads(raw)
        except (ValueError, TypeError, json.JSONDecodeError):
            return ()
    if not isinstance(data, (list, tuple)):
        return ()
    out: list[str] = []
    seen_zones: set[str] = set()
    for k in data:
        ks = str(k)
        if ks in IMPLANTS_CATALOG and ks not in out:
            zone = IMPLANTS_CATALOG[ks][1]
            if zone not in seen_zones:
                seen_zones.add(zone)
                out.append(ks)
    return tuple(out)


def get_implant_slots_limit(constitution: int) -> int:
    if constitution >= 4:
        return 4
    if constitution >= 2:
        return 3
    return 2


def get_implant_totals(implants: tuple[str, ...] | list[str] | None) -> dict[str, int]:
    totals = {
        "int": 0,
        "str": 0,
        "ram": 0,
        "craft": 0,
        "no_heavy_pen": 0,
        "backpack": 0,
        "dist_fix": 0,
        "eye_prot": 0,
        "init": 0,
        "first_atk": 0,
        "body_kz": 0,
        "hp": 0,
        "count": 0,
    }
    if not implants:
        return totals
    for k in implants:
        meta = IMPLANTS_CATALOG.get(str(k))
        if not meta:
            continue
        totals["count"] += 1
        for bk, bv in meta[4].items():
            if bk in totals:
                totals[bk] += int(bv)
    return totals


def calc_implant_surgeon_price(base_price: int, charisma: int, installed_count: int) -> int:
    shop_price = calc_shop_buy_price(base_price, charisma)
    return max(1, round(shop_price * (1.0 + 0.10 * max(0, installed_count))))


def get_ship_medbay_level(char: Character) -> int:
    """Return the highest installed Medbay module level on the character's ship (0 if absent)."""
    if not char.has_ship:
        return 0
    ship = parse_ship_data(char.ship_data)
    return max(
        (int(s.get("level", 1)) for s in ship["slots"] if isinstance(s, dict) and s.get("key") == "medbay"),  # type: ignore[union-attr]
        default=0,
    )


def get_implant_key_from_item(it: InventoryItem) -> str | None:
    """Return IMPLANTS_CATALOG key matching an InventoryItem (slot=='implant' and matching name)."""
    if it.slot != "implant":
        return None
    low_name = it.name.strip().lower()
    for imp_key, meta in IMPLANTS_CATALOG.items():
        if meta[0].strip().lower() == low_name:
            return imp_key
    return None


def get_equipped_cyberdeck(char: Character) -> tuple[InventoryItem | None, int, int]:
    """Return (deck_item, max_ram, deck_bonus) factoring in Neuro-coprocessor implant."""
    decks = [it for it in char.equipment_items if it.slot == "deck"]
    if not decks:
        return None, 0, 0
    deck = max(decks, key=lambda d: d.rig_slots)
    imp = get_implant_totals(char.implants)
    max_ram = max(1, deck.rig_slots) + imp["ram"]
    bonus = _extract_simple_weapon_bonus(deck.attack_expr) or 0
    return deck, max_ram, bonus


def get_equipped_drone(char: Character) -> tuple[InventoryItem | None, str, int]:
    """Return (drone_item, drone_kind ('combat'|'scout'|'med'|''), max_charges)."""
    drones = [it for it in char.equipment_items if it.slot == "drone"]
    if not drones:
        return None, "", 0
    drone = drones[0]
    low = (drone.name + " " + drone.note).lower()
    if "мед" in low or "med" in low or "пчела" in low:
        kind = "med"
        default_ch = 2
    elif "развед" in low or "scout" in low or "сова" in low:
        kind = "scout"
        default_ch = 4
    else:
        kind = "combat"
        default_ch = 4
    charges = max(1, drone.rig_slots or default_ch)
    return drone, kind, charges


MECH_SLOTS: tuple[tuple[str, str], ...] = (
    ("chassis", "🛡 Корпус"),
    ("actuators", "🦾 Приводы"),
    ("weapons", "🔫 Вооружение"),
    ("systems", "📡 Системы"),
)

# key -> (slot_key, title, mech_class, base_price, stats_dict, description)
MECH_MODULES: dict[str, tuple[str, str, str, int, dict[str, object], str]] = {
    "ch_exo": (
        "chassis",
        "Экзо-рама МК-1",
        "exo",
        320,
        {"hp": 16, "kz": 5, "pb": 18},
        "Экзоскелет: 16 HP, КЗ 5, ПБ 18 (везде, включая здания)",
    ),
    "ch_suit": (
        "chassis",
        "Боевой скафандр «Бастион»",
        "suit",
        580,
        {"hp": 25, "kz": 6, "pb": 24},
        "Боевой костюм: 25 HP, КЗ 6, ПБ 24",
    ),
    "ch_mech": (
        "chassis",
        "Шасси Лёгкого меха «Рысь»",
        "light_mech",
        950,
        {"hp": 36, "kz": 7, "pb": 34},
        "Лёгкий мех: 36 HP, КЗ 7, ПБ 34 (без укрытия)",
    ),
    "act_std": (
        "actuators",
        "Сервоприводы «Стандарт»",
        "",
        220,
        {"str": 3, "rea": 2},
        "Сила +3, Реакция +2 (в мехе)",
    ),
    "act_agi": (
        "actuators",
        "Гиро-приводы «Рысь»",
        "",
        360,
        {"str": 2, "rea": 4},
        "Сила +2, Реакция +4 (в мехе)",
    ),
    "act_heavy": (
        "actuators",
        "Гидро-приводы «Молот»",
        "",
        400,
        {"str": 5, "rea": 2, "hp_bonus": 4, "pb_bonus": 4},
        "Сила +5, Реакция +2, +4 HP и +4 ПБ (усиленный каркас)",
    ),
    "mw_autocannon": (
        "weapons",
        "Бортовая автопушка 7.62",
        "",
        380,
        {"damage": "1d10+1", "atk": 1, "ammo": 18, "mode": "burst_auto"},
        "1d10+1 (+1 атк), burst (-3)/auto (-6), 18 пат. (перезарядка 1 ход)",
    ),
    "mw_emitter": (
        "weapons",
        "Бортовой энергоизлучатель",
        "",
        420,
        {"damage": "2d6+2", "atk": 2, "ammo": 6, "mode": "single", "ignore_kz": 2},
        "2d6+2 (+2 атк, игнор 2 КЗ), 6 зарядов батареи, перезарядка за 1 ход",
    ),
    "ms_seal": (
        "systems",
        "Бронегерметизация",
        "",
        180,
        {"pb_bonus": 6, "kz_bonus": 1},
        "+6 ПБ, +1 КЗ (до КЗ 8)",
    ),
    "ms_antiemp": (
        "systems",
        "Анти-ЭМИ экран",
        "",
        260,
        {"anti_emp": 1, "hack_sl": 2},
        "+2 СЛ от взлома и -50% урона ЭМИ по меху",
    ),
    "ms_sensors": (
        "systems",
        "Тактические сенсоры",
        "",
        240,
        {"atk": 1, "init": 1},
        "+1 точность и +1 инициатива в мехе",
    ),
}


def parse_mech_data(raw: object) -> dict[str, object]:
    data: dict[str, object] = {}
    if isinstance(raw, dict):
        data = raw
    elif isinstance(raw, str) and raw.strip():
        try:
            parsed = json.loads(raw)
            if isinstance(parsed, dict):
                data = parsed
        except (ValueError, TypeError, json.JSONDecodeError):
            data = {}
    chassis = str(data.get("chassis") or "")
    if chassis not in MECH_MODULES or MECH_MODULES[chassis][0] != "chassis":
        chassis = ""
    actuators = str(data.get("actuators") or "")
    if actuators not in MECH_MODULES or MECH_MODULES[actuators][0] != "actuators":
        actuators = ""
    weapons = str(data.get("weapons") or "")
    if weapons not in MECH_MODULES or MECH_MODULES[weapons][0] != "weapons":
        weapons = ""
    systems = str(data.get("systems") or "")
    if systems not in MECH_MODULES or MECH_MODULES[systems][0] != "systems":
        systems = ""
    hp = max(0, int(data.get("hp", 0) or 0))
    pb = max(0, int(data.get("pb", 0) or 0))
    name = str(data.get("name") or "Боевой мех").strip() or "Боевой мех"
    return {
        "name": name,
        "chassis": chassis,
        "actuators": actuators,
        "weapons": weapons,
        "systems": systems,
        "hp": hp,
        "pb": pb,
    }


def get_mech_effective_stats(char: Character, mech_raw: dict[str, object] | None = None) -> dict[str, object] | None:
    mech = parse_mech_data(mech_raw if mech_raw is not None else char.mech_data)
    ch_key = str(mech["chassis"])
    if not ch_key:
        return None
    ch_meta = MECH_MODULES[ch_key]
    m_class = ch_meta[2]  # 'exo' | 'suit' | 'light_mech'
    ch_stats = ch_meta[4]
    max_hp = int(ch_stats["hp"])
    base_kz = int(ch_stats["kz"])
    max_pb = int(ch_stats["pb"])

    imp = get_implant_totals(char.implants)
    pilot_str = min(INFANTRY_STRENGTH_CAP, char.stats.get("Сила", 0) + imp["str"])
    pilot_rea = min(COMBAT_REACTION_CAP, char.stats.get("Реакция", 0))

    act_key = str(mech["actuators"])
    has_act = m_class != "exo" and act_key in MECH_MODULES
    act_stats = MECH_MODULES[act_key][4] if has_act else {"str": pilot_str, "rea": pilot_rea}
    sys_key = str(mech["systems"])
    if m_class == "exo" and sys_key == "ms_seal":
        sys_key = ""
    sys_stats = MECH_MODULES[sys_key][4] if sys_key in MECH_MODULES else {}
    wpn_key = "" if m_class == "exo" else str(mech["weapons"])

    if m_class != "exo":
        max_hp += int(act_stats.get("hp_bonus", 0))
        max_pb += int(act_stats.get("pb_bonus", 0))
    max_pb += int(sys_stats.get("pb_bonus", 0))
    kz = min(8, base_kz + int(sys_stats.get("kz_bonus", 0)))

    mod_str = int(act_stats.get("str", pilot_str))
    mod_rea = int(act_stats.get("rea", pilot_rea))
    if m_class == "exo":
        eff_str = max(pilot_str, min(3, pilot_str + 3))
        eff_rea = pilot_rea
    else:
        eff_str = min(MECH_STRENGTH_CAP, max(pilot_str, mod_str))
        if act_key == "act_agi":
            eff_rea = min(COMBAT_REACTION_CAP, max(pilot_rea + 1, min(mod_rea, pilot_rea + 2)))
        else:
            eff_rea = min(COMBAT_REACTION_CAP, min(mod_rea, pilot_rea + 2))

    return {
        "name": str(mech["name"]),
        "mech_class": m_class,
        "hp": min(max_hp, int(mech["hp"])),
        "max_hp": max_hp,
        "kz": kz,
        "pb": min(max_pb, int(mech["pb"])),
        "max_pb": max_pb,
        "str": eff_str,
        "rea": eff_rea,
        "weapon_key": wpn_key,
        "anti_emp": int(sys_stats.get("anti_emp", 0)),
        "hack_sl": int(sys_stats.get("hack_sl", 0)),
        "atk_bonus": int(sys_stats.get("atk", 0)),
        "init_bonus": int(sys_stats.get("init", 0)),
    }


DEFAULT_MAX_ENERGY = 10
ENERGY_COMBAT_COST = 2
ENERGY_LOOT_COST = 1


def get_energy_debuffs(energy: int, max_energy: int = DEFAULT_MAX_ENERGY) -> tuple[str, int, int, int]:
    """Return (label, atk_penalty, evasion_penalty, init_penalty) for current energy level.

    - >= 50%: no debuffs
    - 1 .. <50%: Голод (-1 atk, -1 evasion, -1 initiative)
    - 0: Истощение (-3 atk, -2 evasion, -3 initiative)
    """
    m = max(1, int(max_energy))
    e = max(0, int(energy))
    if e <= 0:
        return "Истощение (0⚡)", -3, -2, -3
    if e * 2 < m:
        return "Голод (<50%)", -1, -1, -1
    return "", 0, 0, 0


@dataclass(frozen=True)
class ConsumableProfile:
    """Stats, energy/HP gains, and temporary combat/social effects for a consumable."""

    keywords: tuple[str, ...]
    heal: int
    energy: int
    effect_label: str = ""
    atk: int = 0
    eva: int = 0
    init: int = 0
    cha: int = 0


CONSUMABLE_PROFILES: tuple[ConsumableProfile, ...] = (
    ConsumableProfile(("ржавый болт", "пиво"), 1, 2, "Хмель", eva=-1, cha=1),
    ConsumableProfile(("первач", "самогон"), 0, 3, "Градус", atk=1, eva=-2, init=-1),
    ConsumableProfile(("космодром", "виски", "элитного алкоголя"), 2, 4, "Выдержка", atk=1, eva=-1, cha=2),
    ConsumableProfile(("зелёная пыль", "абсент"), 1, 3, "Туманный драйв", atk=2, eva=-2, init=-1, cha=1),
    ConsumableProfile(("дым-9", "сигарет"), 0, 1, "Никотин", eva=-1, init=1),
    ConsumableProfile(("командор", "сигар"), 0, 2, "Сигарный дым", eva=-1, init=1, cha=1),
    ConsumableProfile(("крио", "ментолов", "стик"), 1, 2, "Холодный фокус", init=2, cha=-1),
    ConsumableProfile(("травяная настойка",), 3, 3, "Травяной покой", eva=1, init=-1),
    ConsumableProfile(("перцовка", "сталкер"), 2, 4, "Огненный прогрев", atk=1, eva=-1),
    ConsumableProfile(("бодряк", "женьшен"), 3, 5, "Женьшеневый тонус", atk=1, init=1, cha=-1),
    ConsumableProfile(("зелёный луг", "косяк"), 1, 3, "Расслабление", atk=-1, init=-2, cha=2),
    ConsumableProfile(("искра", "таблетки"), 0, 5, "Разгон", atk=1, eva=-2, init=2),
    ConsumableProfile(("лёгкий бриз", "ингалятор"), 2, 4, "Эйфория", atk=-1, eva=2, cha=1),
    ConsumableProfile(("нейро-фокус", "капсулы"), 2, 6, "Гиперфокус", atk=2, init=2, cha=-2),
)


def match_consumable_profile(name: str) -> ConsumableProfile | None:
    """Return a matching ConsumableProfile by item name, or None."""
    low = name.lower()
    for prof in CONSUMABLE_PROFILES:
        if any(kw in low for kw in prof.keywords):
            return prof
    return None


def format_effect_mods(eff: dict[str, object]) -> str:
    """Format non-zero modifiers of a single effect dict as a compact string."""
    parts: list[str] = []
    for key, lbl in (("atk", "атк"), ("eva", "укл"), ("init", "иниц"), ("cha", "хар")):
        val = int(eff.get(key, 0) or 0)
        if val:
            parts.append(f"{val:+d} {lbl}")
    return ", ".join(parts)


def parse_active_effects(raw: str | None) -> tuple[dict[str, object], ...]:
    """Parse JSON list of active consumable effects safely."""
    if not raw:
        return ()
    try:
        parsed = json.loads(raw)
    except (ValueError, TypeError, json.JSONDecodeError):
        return ()
    if not isinstance(parsed, list):
        return ()
    out: list[dict[str, object]] = []
    for entry in parsed:
        if isinstance(entry, dict) and entry.get("label"):
            out.append(
                {
                    "label": str(entry.get("label", "")),
                    "source": str(entry.get("source", "")),
                    "atk": int(entry.get("atk", 0) or 0),
                    "eva": int(entry.get("eva", 0) or 0),
                    "init": int(entry.get("init", 0) or 0),
                    "cha": int(entry.get("cha", 0) or 0),
                }
            )
    return tuple(out[:2])


def get_active_effects_totals(char: Character) -> tuple[int, int, int, int]:
    """Return summed (atk, eva, init, cha) modifiers from character's active effects."""
    atk = sum(int(e.get("atk", 0) or 0) for e in char.active_effects)
    eva = sum(int(e.get("eva", 0) or 0) for e in char.active_effects)
    init = sum(int(e.get("init", 0) or 0) for e in char.active_effects)
    cha = sum(int(e.get("cha", 0) or 0) for e in char.active_effects)
    return atk, eva, init, cha


def get_effective_charisma(char: Character) -> int:
    """Return character's Charisma including active consumable effects and injury penalties."""
    _, _, _, eff_cha = get_active_effects_totals(char)
    inj = get_injury_debuffs(char.injuries)
    return char.stats.get("Харизма", 0) + eff_cha + inj.cha_pen


def get_effective_intellect(char: Character) -> int:
    """Return character's Intellect including implants (capped at +6) and injury penalties."""
    inj = get_injury_debuffs(char.injuries)
    imp = get_implant_totals(char.implants)
    base_int = min(INT_CAP, char.stats.get("Интеллект", 0) + imp["int"])
    return base_int + inj.int_pen


def get_effective_strength(char: Character) -> int:
    """Return character's Strength including implants (capped at +6)."""
    imp = get_implant_totals(char.implants)
    return min(INFANTRY_STRENGTH_CAP, char.stats.get("Сила", 0) + imp["str"])


# ── Body-part & organ injury system (16 sub-locations across 4 zones) ──────────

INJURY_ZONES: dict[str, tuple[str, str]] = {
    "head": ("🧠", "Голова"),
    "arms": ("✋", "Руки"),
    "legs": ("🦵", "Ноги"),
    "torso": ("🫁", "Торс и органы"),
}

# part_key -> (zone_key, icon, title, light_desc, heavy_desc)
INJURY_PARTS: dict[str, tuple[str, str, str, str, str]] = {
    "eyes": (
        "head",
        "👁",
        "Глаза",
        "-1 атк, -2 прицел в голову",
        "-2 атк, -1 иниц, без прицела в голову",
    ),
    "ears": (
        "head",
        "👂",
        "Уши / Висок",
        "-2 иниц, -1 атк при подавл.",
        "-3 иниц, -1 укл, подавл. при ударе по голове",
    ),
    "jaw": (
        "head",
        "🦷",
        "Челюсть / Нос",
        "-1 хар, -1 макс. ⚡",
        "-2 хар, еда даёт -1 ⚡",
    ),
    "forehead": (
        "head",
        "🤕",
        "Лоб (сотрясение)",
        "-1 инт, -1 иниц",
        "-2 инт, -2 иниц",
    ),
    "shoulder": (
        "arms",
        "💪",
        "Плечо",
        "-1 урон ближн., -1 атк двуруч.",
        "-2 атк, -50% Силы в ближн., -2 двуруч.",
    ),
    "forearm": (
        "arms",
        "🦾",
        "Предплечье",
        "+1 ⚡ за подсумок в бою",
        "-1 атк, +1 ⚡ за подсумок в бою",
    ),
    "hand": (
        "arms",
        "✋",
        "Кисть",
        "-1 крафт, +5% шанс клина",
        "-2 крафт, -1 атк, +10% шанс клина",
    ),
    "fingers": (
        "arms",
        "🖐",
        "Пальцы",
        "-2 крафт, -1 прицел в голову",
        "-3 крафт, без прицела в голову",
    ),
    "thigh": (
        "legs",
        "🦵",
        "Бедро",
        "-1 укл, +1 ⚡ вход в бой",
        "-2 укл, -1 HP/ход (кровотечение)",
    ),
    "knee": (
        "legs",
        "🦿",
        "Колено",
        "укрытие +1 (вм. +2), -1 иниц",
        "укрытие 0 (вм. +2), -2 укл",
    ),
    "shin": (
        "legs",
        "🦴",
        "Голень",
        "-1 укл, -1 иниц",
        "-3 укл, -2 иниц",
    ),
    "foot": (
        "legs",
        "🦶",
        "Стопа",
        "лут +1 ⚡, -1 иниц",
        "-2 иниц, -1 укл, лут +1 ⚡, сбивание с ног",
    ),
    "lungs": (
        "torso",
        "🫁",
        "Лёгкие",
        "-1 макс. ⚡, -1 спас ТЛС",
        "-2 макс. ⚡, -1 атк/укл, -1 HP/ход",
    ),
    "ribs": (
        "torso",
        "🩻",
        "Рёбра",
        "-1 спас ТЛС, -1 урон ближн.",
        "-2 урон ближн., +1 урон при пробитии корпуса",
    ),
    "abdomen": (
        "torso",
        "🩸",
        "Живот",
        "еда -1 HP и -1 ⚡",
        "еда без HP, -1 макс. ⚡, -1 HP/ход",
    ),
    "lower_back": (
        "torso",
        "⚡",
        "Поясница",
        "-1 спас Силы, -1 укл в тяж. броне",
        "-2 укл в тяж. броне, -2 иниц, вход в бой +1 ⚡",
    ),
}

SURGEON_HEAL_PRICES: dict[int, int] = {
    1: 50,
    2: 140,
}


def calc_injury_heal_price(severity: int, charisma: int, implant_count: int = 0) -> int:
    """Compute credits cost to cure an injury at the shop surgeon (+10% per installed implant)."""
    base = SURGEON_HEAL_PRICES.get(2 if severity >= 2 else 1, 70)
    price = calc_shop_buy_price(base, charisma)
    if implant_count > 0:
        price = max(1, round(price * (1.0 + 0.10 * implant_count)))
    return price


def parse_injuries(raw: object) -> dict[str, dict[str, object]]:
    """Parse injuries JSON/dict safely into {part_key: {'sev': 1|2, 'stabilized': bool}}."""
    if not raw:
        return {}
    data: object = raw
    if isinstance(raw, str):
        try:
            data = json.loads(raw)
        except (ValueError, TypeError, json.JSONDecodeError):
            return {}
    if not isinstance(data, dict):
        return {}
    out: dict[str, dict[str, object]] = {}
    for k, v in data.items():
        key = str(k).strip().lower()
        if key not in INJURY_PARTS or not isinstance(v, dict):
            continue
        sev = max(0, min(2, int(v.get("sev", 0) or 0)))
        if sev <= 0:
            continue
        out[key] = {
            "sev": sev,
            "stabilized": bool(v.get("stabilized", False)),
        }
    return out


def dump_injuries(injuries: dict[str, dict[str, object]]) -> str:
    return json.dumps(parse_injuries(injuries), ensure_ascii=False)


@dataclass(frozen=True)
class InjuryDebuffs:
    """Aggregated, capped mechanical effects of all active body-part & organ injuries."""

    atk_pen: int = 0
    eva_pen: int = 0
    init_pen: int = 0
    max_energy_pen: int = 0
    cha_pen: int = 0
    int_pen: int = 0
    craft_pen: int = 0
    con_save_pen: int = 0
    str_save_pen: int = 0
    melee_dmg_pen: int = 0
    halve_melee_str: bool = False
    aim_head_pen: int = 0
    block_aim_head: bool = False
    two_handed_atk_pen: int = 0
    cover_bonus_pen: int = 0
    combat_energy_extra: int = 0
    loot_energy_extra: int = 0
    pouch_energy_extra: int = 0
    jam_chance_pct: int = 0
    bleed_per_turn: int = 0
    incoming_body_extra: int = 0
    food_heal_pen: int = 0
    food_no_hp: bool = False
    food_energy_pen: int = 0
    heavy_armor_eva_pen: int = 0
    suppress_extra_pen: int = 0
    auto_suppress_head_hit: bool = False
    knockdown_on_big_miss: bool = False
    critical_overload: bool = False


def get_injury_debuffs(injuries: dict[str, dict[str, object]] | None) -> InjuryDebuffs:
    """Aggregate all injury penalties with hard caps to prevent unplayable snowballing."""
    parsed = parse_injuries(injuries)
    if not parsed:
        return InjuryDebuffs()

    atk = 0
    eva = 0
    init = 0
    max_en = 0
    cha = 0
    int_p = 0
    craft = 0
    con_s = 0
    str_s = 0
    melee_dmg = 0
    halve_melee = False
    aim_head = 0
    block_head = False
    two_hand = 0
    cover_pen = 0
    combat_en = 0
    loot_en = 0
    pouch_en = 0
    jam_pct = 0
    bleed = 0
    body_extra = 0
    food_hp_pen = 0
    food_no_hp = False
    food_en_pen = 0
    heavy_eva = 0
    sup_extra = 0
    auto_sup_head = False
    knockdown = False
    heavy_count = 0

    for part, info in parsed.items():
        sev = int(info["sev"])
        stab = bool(info.get("stabilized", False))
        # Stabilized heavy injury behaves like light (without periodic bleed) until treated
        eff_sev = 1 if (sev >= 2 and stab) else sev
        if sev >= 2 and not stab:
            heavy_count += 1

        if part == "eyes":
            if eff_sev == 1:
                atk -= 1
                aim_head -= 2
            else:
                atk -= 2
                init -= 1
                block_head = True
        elif part == "ears":
            if eff_sev == 1:
                init -= 2
                sup_extra -= 1
            else:
                init -= 3
                eva -= 1
                sup_extra -= 1
                auto_sup_head = True
        elif part == "jaw":
            if eff_sev == 1:
                cha -= 1
                max_en += 1
            else:
                cha -= 2
                max_en += 1
                food_en_pen += 1
        elif part == "forehead":
            if eff_sev == 1:
                int_p -= 1
                init -= 1
            else:
                int_p -= 2
                init -= 2
        elif part == "shoulder":
            if eff_sev == 1:
                melee_dmg -= 1
                two_hand -= 1
            else:
                atk -= 2
                halve_melee = True
                two_hand -= 2
        elif part == "forearm":
            pouch_en += 1
            if eff_sev >= 2:
                atk -= 1
        elif part == "hand":
            if eff_sev == 1:
                craft -= 1
                jam_pct += 5
            else:
                craft -= 2
                atk -= 1
                jam_pct += 10
        elif part == "fingers":
            if eff_sev == 1:
                craft -= 2
                aim_head -= 1
            else:
                craft -= 3
                block_head = True
        elif part == "thigh":
            if eff_sev == 1:
                eva -= 1
                combat_en += 1
            else:
                eva -= 2
                combat_en += 1
                if not stab:
                    bleed += 1
        elif part == "knee":
            if eff_sev == 1:
                cover_pen -= 1
                init -= 1
            else:
                cover_pen -= 2
                eva -= 2
        elif part == "shin":
            if eff_sev == 1:
                eva -= 1
                init -= 1
            else:
                eva -= 3
                init -= 2
        elif part == "foot":
            loot_en += 1
            if eff_sev == 1:
                init -= 1
            else:
                init -= 2
                eva -= 1
                knockdown = True
        elif part == "lungs":
            if eff_sev == 1:
                max_en += 1
                con_s -= 1
            else:
                max_en += 2
                atk -= 1
                eva -= 1
                con_s -= 1
                if not stab:
                    bleed += 1
        elif part == "ribs":
            if eff_sev == 1:
                con_s -= 1
                melee_dmg -= 1
            else:
                con_s -= 1
                melee_dmg -= 2
                body_extra += 1
        elif part == "abdomen":
            if eff_sev == 1:
                food_hp_pen += 1
                food_en_pen += 1
            else:
                food_no_hp = True
                max_en += 1
                if not stab:
                    bleed += 1
        elif part == "lower_back":
            if eff_sev == 1:
                str_s -= 1
                heavy_eva -= 1
            else:
                str_s -= 1
                heavy_eva -= 2
                init -= 2
                combat_en += 1

    return InjuryDebuffs(
        atk_pen=max(-4, atk),
        eva_pen=max(-4, eva),
        init_pen=max(-4, init),
        max_energy_pen=min(5, max_en),
        cha_pen=max(-2, cha),
        int_pen=max(-2, int_p),
        craft_pen=max(-4, craft),
        con_save_pen=max(-2, con_s),
        str_save_pen=max(-2, str_s),
        melee_dmg_pen=max(-3, melee_dmg),
        halve_melee_str=halve_melee,
        aim_head_pen=max(-3, aim_head),
        block_aim_head=block_head,
        two_handed_atk_pen=max(-2, two_hand),
        cover_bonus_pen=max(-2, cover_pen),
        combat_energy_extra=min(2, combat_en),
        loot_energy_extra=min(1, loot_en),
        pouch_energy_extra=min(1, pouch_en),
        jam_chance_pct=min(15, jam_pct),
        bleed_per_turn=min(2, bleed),
        incoming_body_extra=min(1, body_extra),
        food_heal_pen=min(2, food_hp_pen),
        food_no_hp=food_no_hp,
        food_energy_pen=min(2, food_en_pen),
        heavy_armor_eva_pen=max(-2, heavy_eva),
        suppress_extra_pen=max(-1, sup_extra),
        auto_suppress_head_hit=auto_sup_head,
        knockdown_on_big_miss=knockdown,
        critical_overload=heavy_count >= 3,
    )


def get_effective_max_energy(char: Character) -> int:
    """Return effective max energy reduced by organ/jaw injuries (never below 5)."""
    inj = get_injury_debuffs(char.injuries)
    return max(5, char.max_energy - inj.max_energy_pen)


_CLOTHING_MOD_KW = (
    r"иниц[а-яё]*|поиск[а-яё]*\s+лут[а-яё]*|лут[а-яё]*|удач[а-яё]*|"
    r"уклон[а-яё]*|укл\b|атак[а-яё]*|точн[а-яё]*|init\w*|loot\w*|eva\w*|atk\w*"
)
_CLOTHING_MOD_RE = re.compile(
    rf"(?:(?P<val1>[+-]\s*\d+)\s*(?:к\s+)?(?P<kw1>{_CLOTHING_MOD_KW})"
    rf"|(?P<kw2>{_CLOTHING_MOD_KW})\s*:?\s*(?P<val2>[+-]\s*\d+))",
    re.IGNORECASE,
)


def parse_clothing_modifiers(text: str) -> dict[str, int]:
    """Parse stat modifiers like '+1 к инициативе', '+1 к поиску лута' from clothing text."""
    totals = {"init": 0, "loot": 0, "eva": 0, "atk": 0}
    if not text:
        return totals
    for m in _CLOTHING_MOD_RE.finditer(text):
        raw_val = m.group("val1") or m.group("val2") or ""
        kw = (m.group("kw1") or m.group("kw2") or "").lower()
        try:
            val = int(raw_val.replace(" ", ""))
        except ValueError:
            continue
        if kw.startswith(("иниц", "init")):
            totals["init"] += val
        elif kw.startswith(("поиск", "лут", "удач", "loot")):
            totals["loot"] += val
        elif kw.startswith(("укл", "eva")):
            totals["eva"] += val
        elif kw.startswith(("атак", "точн", "atk")):
            totals["atk"] += val
    return totals


def get_clothing_modifiers(char: Character) -> dict[str, int]:
    """Return summed combat/loot modifiers from all equipped clothing items."""
    totals = {"init": 0, "loot": 0, "eva": 0, "atk": 0}
    for it in char.equipment_items:
        if it.slot != "clothing":
            continue
        combined = f"{it.armor_def} {it.note}".strip()
        if not combined:
            continue
        mods = parse_clothing_modifiers(combined)
        for k in totals:
            totals[k] += mods[k]
    return totals


def has_heavy_armor_equipped(char: Character) -> bool:
    return any(
        (it.slot == "armor" or (it.slot not in ("helmet", "clothing") and it.rig_slots <= 0 and it.armor_kz > 0))
        and it.armor_kz >= 4
        for it in char.equipment_items
    )


def get_effective_evasion(char: Character) -> int:
    """Return character's evasion including energy, active effects, clothing bonuses, Strength penalty in heavy armor, and injury debuffs."""
    eff_max_e = get_effective_max_energy(char)
    _, _, en_eva_pen, _ = get_energy_debuffs(min(char.energy, eff_max_e), eff_max_e)
    _, eff_eva, _, _ = get_active_effects_totals(char)
    cloth = get_clothing_modifiers(char)
    inj = get_injury_debuffs(char.injuries)
    heavy_equipped = has_heavy_armor_equipped(char)
    heavy_pen = inj.heavy_armor_eva_pen if heavy_equipped else 0
    imp = get_implant_totals(char.implants)
    eff_str = min(INFANTRY_STRENGTH_CAP, char.stats.get("Сила", 0) + imp["str"])
    str_heavy_pen = (
        -1
        if (not imp["no_heavy_pen"])
        and eff_str < 0
        and any(
            (it.slot == "armor" or (it.slot not in ("helmet", "clothing") and it.rig_slots <= 0 and it.armor_kz > 0))
            and it.armor_kz >= 6
            for it in char.equipment_items
        )
        else 0
    )
    return calc_evasion(min(COMBAT_REACTION_CAP, char.stats.get("Реакция", 0))) + en_eva_pen + eff_eva + cloth["eva"] + inj.eva_pen + heavy_pen + str_heavy_pen


_HEAVY_MELEE_KEYWORDS: tuple[str, ...] = (
    "тесак",
    "энергоклинок",
    "монокатан",
    "катана",
    "кувалд",
    "молот",
    "топор",
    "алебард",
)


def is_heavy_melee_weapon(weapon: InventoryItem | None) -> bool:
    if weapon is None or weapon.max_ammo > 0:
        return False
    low_tags = {str(t).strip().lstrip("#").lower() for t in weapon.tags}
    if "тяжёлое_холодное" in low_tags or "тяжелое_холодное" in low_tags:
        return True
    low = weapon.name.lower()
    return any(kw in low for kw in _HEAVY_MELEE_KEYWORDS)


def is_lmg_weapon(weapon: InventoryItem | None) -> bool:
    if weapon is None or weapon.max_ammo <= 0:
        return False
    return weapon.ammo_type.strip().lower() == "7.62" or "пулем" in weapon.name.lower()


def is_shotgun_weapon(weapon: InventoryItem | None) -> bool:
    if weapon is None or weapon.max_ammo <= 0:
        return False
    return weapon.ammo_type.strip().lower() == "12к" or any(
        kw in weapon.name.lower() for kw in ("дробовик", "ружь", "обрез")
    )


def is_sniper_weapon(weapon: InventoryItem | None) -> bool:
    if weapon is None or weapon.max_ammo <= 0:
        return False
    return weapon.ammo_type.strip().lower() == ".308" or "снайпер" in weapon.name.lower()


_TWO_HANDED_KEYWORDS: tuple[str, ...] = (
    "винтов",
    "автомат",
    "карабин",
    "дробовик",
    "ружь",
    "пулемёт",
    "пулемет",
    "снайпер",
    "гранатом",
    "ак-",
    "м4",
    "ар-",
    "ar-",
    "топор",
    "кувалд",
    "молот",
    "алебард",
)


def is_two_handed_weapon(weapon: InventoryItem | None) -> bool:
    if weapon is None:
        return False
    low = weapon.name.lower()
    low_tags = {t.strip().lstrip("#").lower() for t in weapon.tags}
    return "двуручное" in low_tags or any(kw in low for kw in _TWO_HANDED_KEYWORDS)


def format_injuries_compact(injuries: dict[str, dict[str, object]] | None) -> str:
    """Short one-line badge string for combat roster / captions."""
    parsed = parse_injuries(injuries)
    if not parsed:
        return ""
    bits: list[str] = []
    for part, info in parsed.items():
        _, icon, title, _, _ = INJURY_PARTS[part]
        sev = int(info["sev"])
        stab = bool(info.get("stabilized", False))
        lvl = "тяж-стаб" if (sev >= 2 and stab) else ("ТЯЖ" if sev >= 2 else "лёгк")
        short_name = title.split(" ")[0].split("/")[0]
        bits.append(f"{icon}{short_name}({lvl})")
    return ", ".join(bits)


def format_injuries_detailed(injuries: dict[str, dict[str, object]] | None) -> list[str]:
    """Human-readable injury lines for character sheet and surgeon UI."""
    parsed = parse_injuries(injuries)
    if not parsed:
        return []
    lines: list[str] = []
    for part, info in parsed.items():
        zone, icon, title, light_d, heavy_d = INJURY_PARTS[part]
        sev = int(info["sev"])
        stab = bool(info.get("stabilized", False))
        if sev >= 2 and stab:
            sev_s = "тяж. (стабилиз.)"
            desc = light_d
        elif sev >= 2:
            sev_s = "<b>ТЯЖЁЛАЯ</b>"
            desc = heavy_d
        else:
            sev_s = "лёгкая"
            desc = light_d
        z_name = INJURY_ZONES[zone][1]
        lines.append(f"  {icon} <b>{html.escape(title)}</b> [{z_name}, {sev_s}] — <i>{html.escape(desc)}</i>")
    return lines


def _armor_protects_injury_part(equipment_items: tuple[InventoryItem, ...], part_key: str) -> bool:
    """Check whether equipped helmet/armor/gear gives saving-throw protection to this sub-location."""
    zone = INJURY_PARTS[part_key][0]
    has_helmet = any(
        it.slot == "helmet" and effective_armor_kz(it.armor_kz, it.durability, it.max_durability) > 0
        for it in equipment_items
    )
    has_body = any(
        (it.slot == "armor" or (it.slot != "helmet" and it.armor_kz > 0))
        and effective_armor_kz(it.armor_kz, it.durability, it.max_durability) > 0
        for it in equipment_items
    )
    if part_key in ("eyes", "ears", "forehead") and has_helmet:
        return True
    if part_key in ("lungs", "ribs", "abdomen", "lower_back", "shoulder") and has_body:
        return True
    armored_items = [
        it
        for it in equipment_items
        if effective_armor_kz(it.armor_kz, it.durability, it.max_durability) > 0
    ]
    armored_names = " ".join(it.name.lower() for it in armored_items)
    armored_tags = {t.strip().lstrip("#").lower() for it in armored_items for t in it.tags}
    if zone == "arms" and (("перчат" in armored_names or "наруч" in armored_names or "щитк" in armored_names) or bool(armored_tags & {"перчатки", "щитки"})):
        return True
    if zone == "legs" and (("наколен" in armored_names or "щитк" in armored_names or "берц" in armored_names) or bool(armored_tags & {"щитки", "наколенники"})):
        return True
    if part_key == "jaw" and (
        "маск" in armored_names
        or "забрал" in armored_names
        or "респиратор" in armored_names
        or "противогаз" in armored_names
        or any(
            it.slot == "helmet"
            and effective_armor_kz(it.armor_kz, it.durability, it.max_durability) >= 5
            for it in equipment_items
        )
    ):
        return True
    return False


def roll_injury_part(
    hit_zone: str = "body",
    damage_source: str = "ranged",
    rng: random.Random | None = None,
) -> str:
    """Pick a weighted body-part/organ sub-location based on hit zone and damage source."""
    r = rng or _CHAR_RNG
    if hit_zone == "head":
        pool = [("eyes", 35), ("jaw", 30), ("ears", 20), ("forehead", 15)]
    elif damage_source == "explosion":
        pool = [
            ("shin", 22),
            ("foot", 18),
            ("ears", 18),
            ("lungs", 14),
            ("forearm", 12),
            ("thigh", 10),
            ("eyes", 6),
        ]
    elif damage_source == "melee":
        pool = [
            ("forearm", 18),
            ("hand", 14),
            ("ribs", 16),
            ("shoulder", 14),
            ("jaw", 10),
            ("knee", 12),
            ("fingers", 8),
            ("abdomen", 8),
        ]
    else:  # ranged body
        pool = [
            ("thigh", 16),
            ("shin", 14),
            ("forearm", 13),
            ("shoulder", 12),
            ("ribs", 14),
            ("abdomen", 12),
            ("lungs", 9),
            ("lower_back", 6),
            ("hand", 4),
        ]
    keys = [p for p, _ in pool]
    weights = [w for _, w in pool]
    return r.choices(keys, weights=weights, k=1)[0]


def resolve_injury_on_hit(
    char: Character,
    hp_damage: int,
    new_hp: int,
    *,
    hit_zone: str = "body",
    damage_source: str = "ranged",
    is_crit: bool = False,
    had_zone_armor: bool = False,
    rng: random.Random | None = None,
) -> tuple[dict[str, dict[str, object]], str | None]:
    """Check if an incoming penetrating hit inflicts a body-part/organ injury.

    Balanced safeguards:
    - Ricochets (hp_damage == 0) never cause injuries.
    - Requires substantial damage (>= 5 HP, >= 1/3 max HP, or crit with >= 3 HP).
    - Armor reduces DC by 3; heavy injuries happen only on nat-1 or severe save failure on big/crit hits.
    """
    r = rng or _CHAR_RNG
    if hp_damage <= 0:
        return parse_injuries(char.injuries), None
    big_hit = hp_damage >= 5 or (hp_damage * 3 >= max(1, char.max_hp))
    crit_hit = is_crit and hp_damage >= 3
    if not (big_hit or crit_hit):
        return parse_injuries(char.injuries), None

    inj_map = parse_injuries(char.injuries)
    inj_debuffs = get_injury_debuffs(inj_map)
    part_key = roll_injury_part(hit_zone=hit_zone, damage_source=damage_source, rng=r)

    dc = 5 + hp_damage // 2 + (2 if is_crit else 0)
    zone_protected = had_zone_armor or _armor_protects_injury_part(char.equipment_items, part_key)
    if zone_protected:
        dc = max(4, dc - 3)
    if part_key == "eyes":
        imp_eye = get_implant_totals(char.implants)["eye_prot"]
        if imp_eye > 0:
            dc = max(4, dc - imp_eye)
    dc = min(15, dc)

    con_mod = char.stats.get("Телосложение", 0) + inj_debuffs.con_save_pen
    d20 = r.randint(1, 20)
    total = d20 + con_mod
    if d20 == 20 or (d20 != 1 and total >= dc):
        return inj_map, f"💪 Спасбросок ТЛС {total}≥{dc} — без травмы"

    fail_margin = dc - total
    is_heavy_fail = (
        (d20 == 1 and (is_crit or hp_damage >= 8 or (not zone_protected and hp_damage >= 6)))
        or (fail_margin >= 7 and (hp_damage >= 7 or is_crit))
    )
    new_sev = 2 if is_heavy_fail else 1

    # Upgrade existing light injury only on solid fail / crit, or spill into same zone if already heavy
    if part_key in inj_map:
        cur_sev = int(inj_map[part_key]["sev"])
        if cur_sev < 2:
            if d20 == 1 or is_crit or fail_margin >= 4:
                inj_map[part_key] = {"sev": 2, "stabilized": False}
                final_sev = 2
            else:
                return inj_map, None
        else:
            zone = INJURY_PARTS[part_key][0]
            alts = [pk for pk, meta in INJURY_PARTS.items() if meta[0] == zone and pk not in inj_map]
            if not alts:
                return inj_map, None
            part_key = r.choice(alts)
            inj_map[part_key] = {"sev": new_sev, "stabilized": False}
            final_sev = new_sev
    else:
        inj_map[part_key] = {"sev": new_sev, "stabilized": False}
        final_sev = new_sev

    _, icon, title, light_d, heavy_d = INJURY_PARTS[part_key]
    sev_lbl = "ТЯЖЁЛАЯ" if final_sev >= 2 else "лёгкая"
    eff_d = heavy_d if final_sev >= 2 else light_d
    note = (
        f"🩻 <b>Травма ({sev_lbl})</b> [ТЛС {total}&lt;{dc}]: "
        f"{icon} <b>{html.escape(title)}</b> — <i>{html.escape(eff_d)}</i>"
    )
    return inj_map, note


def resolve_medical_consumable(
    char: Character, item: InventoryItem
) -> tuple[int, dict[str, dict[str, object]], int, int, str]:
    """Compute HP heal, injury cure/stabilization, attack buff, and report for a medical item."""
    low_name = item.name.lower()
    inj = parse_injuries(char.injuries)

    is_stim = item.slot == "stim" or "стим" in low_name or "адренал" in low_name
    is_surg = "хирург" in low_name
    is_splint = "шина" in low_name or "фиксатор" in low_name
    is_neuro = "офтальм" in low_name or "нейро-спрей" in low_name or "капл" in low_name
    is_pneumo = "пневмо" in low_name or "мед-пакет" in low_name or "пульсоксим" in low_name
    is_tourniquet = "жгут" in low_name or "турникет" in low_name or "гемостат" in low_name
    is_ipp = "ипп" in low_name or "бинт" in low_name or "перевяз" in low_name
    is_medkit = "аптеч" in low_name

    m_heal = re.search(r"\+(\d+)\s*hp", item.note or "", flags=re.IGNORECASE)
    if m_heal:
        heal_amt = int(m_heal.group(1))
    elif "супер" in low_name:
        heal_amt = 8
    elif is_medkit and "автомобил" not in low_name:
        heal_amt = 6
    elif is_ipp or is_stim or is_surg or "автомобил" in low_name:
        heal_amt = 4
    elif is_pneumo:
        heal_amt = 3
    else:
        heal_amt = 2

    buff_amt = 2 if is_stim else 0
    cured: list[str] = []
    stabilized: list[str] = []

    def _title(pk: str) -> str:
        _, ic, ttl, _, _ = INJURY_PARTS[pk]
        return f"{ic} {ttl}"

    def _cure_one(zones: tuple[str, ...], max_sev: int = 1) -> bool:
        cands = [
            pk
            for pk, info in inj.items()
            if INJURY_PARTS[pk][0] in zones and int(info["sev"]) <= max_sev
        ]
        if not cands:
            return False
        # Cure highest severity within allowed limit first
        cands.sort(key=lambda k: int(inj[k]["sev"]), reverse=True)
        pick = cands[0]
        del inj[pick]
        cured.append(_title(pick))
        return True

    def _stabilize_one(zones: tuple[str, ...]) -> bool:
        bleed_prio = ("lungs", "thigh", "abdomen")
        cands = [
            pk
            for pk, info in inj.items()
            if INJURY_PARTS[pk][0] in zones and int(info["sev"]) >= 2 and not bool(info.get("stabilized"))
        ]
        if not cands:
            return False
        cands.sort(key=lambda k: 0 if k in bleed_prio else 1)
        pick = cands[0]
        inj[pick] = {"sev": int(inj[pick]["sev"]), "stabilized": True}
        stabilized.append(_title(pick))
        return True

    if is_surg:
        if not _cure_one(("head", "arms", "legs", "torso"), max_sev=2):
            _cure_one(("head", "arms", "legs", "torso"), max_sev=1)
    elif is_splint:
        if not _cure_one(("arms", "legs"), max_sev=1):
            _stabilize_one(("arms", "legs"))
    elif is_neuro:
        if not _cure_one(("head",), max_sev=1):
            _stabilize_one(("head",))
    elif is_pneumo:
        if not _cure_one(("torso",), max_sev=1):
            _stabilize_one(("torso",))
    elif is_tourniquet:
        if not _stabilize_one(("torso", "legs", "arms", "head")):
            _cure_one(("arms", "legs"), max_sev=1)
    elif is_ipp:
        if not _stabilize_one(("torso", "legs", "arms", "head")):
            _cure_one(("arms", "legs"), max_sev=1)
    elif is_medkit:
        _cure_one(("head", "arms", "legs", "torso"), max_sev=1)
        _stabilize_one(("torso", "legs", "arms", "head"))
    elif is_stim:
        _stabilize_one(("torso", "legs", "arms", "head"))
    else:
        # Generic medical item (antiseptic, painkillers, etc.): cure 1 light or stabilize 1 heavy
        if not _cure_one(("head", "arms", "legs", "torso"), max_sev=1):
            _stabilize_one(("torso", "legs", "arms", "head"))

    new_hp = min(char.max_hp, char.hp + heal_amt)
    actual_heal = new_hp - char.hp
    bits: list[str] = [f"+{actual_heal} HP"] if actual_heal > 0 else []
    if buff_amt:
        bits.append(f"+{buff_amt} к след. атаке")
    if cured:
        bits.append("вылечено: " + ", ".join(cured))
    if stabilized:
        bits.append("стабилиз.: " + ", ".join(stabilized))
    summary = ", ".join(bits) if bits else "HP уже полное"
    return new_hp, inj, actual_heal, buff_amt, summary


def parse_stats_input(raw: str) -> dict[str, int]:
    """Parse 5 stats either as positional numbers or 'Name: val' pairs, validating -2..+4 and sum <= 5."""
    text = raw.strip()
    if not text:
        raise CharacterError("Укажите характеристики (например: 2 1 1 0 1).")

    # Positional format: 5 integers separated by spaces/commas/slashes
    tokens = [t for t in re.split(r"[\s,;/]+", text) if t]
    if len(tokens) == len(STAT_NAMES) and all(_INT_TOKEN_RE.match(t) for t in tokens):
        parsed = {name: int(tok) for name, tok in zip(STAT_NAMES, tokens)}
    else:
        # Named format: "Сила: 2, Реакция: 1 ..." or multiline
        stat_lookup = {name.lower(): name for name in STAT_NAMES}
        parsed = default_stats()
        matched_any = False
        for part in re.split(r"[,;\n]+", text):
            chunk = part.strip()
            if not chunk:
                continue
            m = re.match(r"^([А-Яа-яЁёA-Za-z]+)\s*[:=]?\s*([+-]?\d+)$", chunk)
            if not m:
                raise CharacterError(
                    "Не удалось разобрать характеристики. Пример: <code>2 1 1 0 1</code> "
                    "или <code>Сила: 2, Реакция: 1, Интеллект: 1, Харизма: 0, Телосложение: 1</code>"
                )
            key = stat_lookup.get(m.group(1).lower())
            if key is None:
                raise CharacterError(
                    f"Неизвестная характеристика «{m.group(1)}». "
                    f"Доступны: {', '.join(STAT_NAMES)}."
                )
            parsed[key] = int(m.group(2))
            matched_any = True
        if not matched_any:
            raise CharacterError("Укажите 5 значений характеристик.")

    for name, val in parsed.items():
        if val < STAT_MIN or val > STAT_MAX:
            raise CharacterError(
                f"Характеристика «{name}» ({val}) должна быть в диапазоне от {STAT_MIN} до +{STAT_MAX}."
            )

    total = sum(parsed.values())
    if total > STAT_POINTS_LIMIT:
        raise CharacterError(
            f"Сумма характеристик ({total}) превышает лимит в {STAT_POINTS_LIMIT} очков."
        )

    return parsed


def apply_numeric_change(
    current: int,
    raw: str,
    minimum: int = 0,
    maximum: int | None = None,
) -> int:
    """Apply '+N' / '-N' delta or absolute 'N' value, clamped to [minimum, maximum]."""
    text = raw.strip()
    m = _DELTA_OR_ABS_RE.match(text)
    if not m:
        raise CharacterError("Введите целое число (например: 20, +15 или -7).")

    sign = m.group("sign")
    val = int(m.group("val"))
    new_val = current + val if sign == "+" else (current - val if sign == "-" else val)
    if new_val < minimum:
        new_val = minimum
    if maximum is not None and new_val > maximum:
        new_val = maximum
    return new_val


class CharacterStore:
    """SQLite persistence for player character sheets (unlimited per user)."""

    def __init__(self, db_path: Path = DEFAULT_DB_PATH) -> None:
        self.db_path = db_path
        self._init_db()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.db_path)
        conn.row_factory = sqlite3.Row
        return conn

    def _init_db(self) -> None:
        with self._connect() as conn:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS characters (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    user_id INTEGER NOT NULL,
                    is_active INTEGER NOT NULL DEFAULT 0,
                    name TEXT NOT NULL,
                    age TEXT NOT NULL DEFAULT '',
                    height TEXT NOT NULL DEFAULT '',
                    summary TEXT NOT NULL DEFAULT '',
                    stats_json TEXT NOT NULL,
                    hp INTEGER NOT NULL,
                    max_hp INTEGER NOT NULL,
                    credits INTEGER NOT NULL DEFAULT 0,
                    inventory TEXT NOT NULL DEFAULT '',
                    stash TEXT NOT NULL DEFAULT '[]',
                    equipment TEXT NOT NULL DEFAULT '[]',
                    photo_file_id TEXT,
                    updated_at TEXT NOT NULL
                )
                """
            )
            cols = {
                row["name"]
                for row in conn.execute("PRAGMA table_info(characters)").fetchall()
            }
            if "stash" not in cols:
                conn.execute("ALTER TABLE characters ADD COLUMN stash TEXT NOT NULL DEFAULT '[]'")
            if "equipment" not in cols:
                conn.execute("ALTER TABLE characters ADD COLUMN equipment TEXT NOT NULL DEFAULT '[]'")
            if "combat_stats_json" not in cols:
                conn.execute("ALTER TABLE characters ADD COLUMN combat_stats_json TEXT NOT NULL DEFAULT '{}'")
            if "has_ship" not in cols:
                conn.execute("ALTER TABLE characters ADD COLUMN has_ship INTEGER NOT NULL DEFAULT 0")
            if "ship_json" not in cols:
                conn.execute("ALTER TABLE characters ADD COLUMN ship_json TEXT NOT NULL DEFAULT '{}'")
            if "energy" not in cols:
                conn.execute("ALTER TABLE characters ADD COLUMN energy INTEGER NOT NULL DEFAULT 10")
            if "max_energy" not in cols:
                conn.execute("ALTER TABLE characters ADD COLUMN max_energy INTEGER NOT NULL DEFAULT 10")
            if "active_effects_json" not in cols:
                conn.execute("ALTER TABLE characters ADD COLUMN active_effects_json TEXT NOT NULL DEFAULT '[]'")
            if "injuries_json" not in cols:
                conn.execute("ALTER TABLE characters ADD COLUMN injuries_json TEXT NOT NULL DEFAULT '{}'")
            if "implants_json" not in cols:
                conn.execute("ALTER TABLE characters ADD COLUMN implants_json TEXT NOT NULL DEFAULT '[]'")
            if "mech_json" not in cols:
                conn.execute("ALTER TABLE characters ADD COLUMN mech_json TEXT NOT NULL DEFAULT '{}'")
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_characters_user ON characters(user_id)"
            )
            # Migrate legacy characters created under old HP formula (10 + CON*2) to (16 + CON*2)
            # and v2.2 energy formula max(6, 10 + CON)
            rows = conn.execute("SELECT id, stats_json, hp, max_hp, energy, max_energy FROM characters").fetchall()
            for r in rows:
                try:
                    raw_stats = json.loads(r["stats_json"] or "{}")
                    con = int(raw_stats.get("Телосложение", 0))
                except (ValueError, TypeError, json.JSONDecodeError):
                    continue
                old_base_4 = max(4, 10 + con * 2)
                old_base_8 = max(8, 10 + con * 2)
                new_base = calc_base_hp(con)
                cur_max = int(r["max_hp"])
                cur_hp = int(r["hp"])
                if cur_max in (old_base_4, old_base_8) and new_base != cur_max:
                    delta = new_base - cur_max
                    new_hp = min(new_base, max(0, cur_hp + delta))
                    conn.execute(
                        "UPDATE characters SET hp = ?, max_hp = ? WHERE id = ?",
                        (new_hp, new_base, int(r["id"])),
                    )
                new_max_e = calc_base_max_energy(con)
                cur_max_e = int(r["max_energy"]) if "max_energy" in r.keys() else DEFAULT_MAX_ENERGY
                cur_e = int(r["energy"]) if "energy" in r.keys() else DEFAULT_MAX_ENERGY
                if cur_max_e == DEFAULT_MAX_ENERGY and new_max_e != DEFAULT_MAX_ENERGY:
                    delta_e = new_max_e - DEFAULT_MAX_ENERGY
                    new_e = min(new_max_e, max(0, cur_e + delta_e))
                    conn.execute(
                        "UPDATE characters SET energy = ?, max_energy = ? WHERE id = ?",
                        (new_e, new_max_e, int(r["id"])),
                    )

    @staticmethod
    def _row_to_char(row: sqlite3.Row) -> Character:
        raw_stats = json.loads(row["stats_json"])
        stats = {name: int(raw_stats.get(name, 0)) for name in STAT_NAMES}
        inv_items = tuple(parse_inventory_data(row["inventory"]))
        stash_items = tuple(parse_inventory_data(row["stash"]))
        equip_items = tuple(parse_inventory_data(row["equipment"]))
        raw_cs = row["combat_stats_json"] if "combat_stats_json" in row.keys() else "{}"
        try:
            parsed_cs = json.loads(raw_cs or "{}")
            combat_stats = {str(k): int(v) for k, v in parsed_cs.items()} if isinstance(parsed_cs, dict) else {}
        except (ValueError, TypeError, json.JSONDecodeError):
            combat_stats = {}
        has_ship = bool(row["has_ship"]) if "has_ship" in row.keys() else False
        raw_ship = row["ship_json"] if "ship_json" in row.keys() else "{}"
        ship_data = parse_ship_data(raw_ship)
        energy = int(row["energy"]) if "energy" in row.keys() else DEFAULT_MAX_ENERGY
        max_energy = max(1, int(row["max_energy"])) if "max_energy" in row.keys() else DEFAULT_MAX_ENERGY
        raw_eff = row["active_effects_json"] if "active_effects_json" in row.keys() else "[]"
        active_effects = parse_active_effects(raw_eff)
        raw_inj = row["injuries_json"] if "injuries_json" in row.keys() else "{}"
        injuries = parse_injuries(raw_inj)
        raw_imp = row["implants_json"] if "implants_json" in row.keys() else "[]"
        implants = parse_implants(raw_imp)
        raw_mech = row["mech_json"] if "mech_json" in row.keys() else "{}"
        mech_data = parse_mech_data(raw_mech)
        return Character(
            id=int(row["id"]),
            user_id=int(row["user_id"]),
            is_active=bool(row["is_active"]),
            name=row["name"],
            age=row["age"],
            height=row["height"],
            summary=row["summary"],
            stats=stats,
            hp=int(row["hp"]),
            max_hp=int(row["max_hp"]),
            credits=int(row["credits"]),
            inventory_items=inv_items,
            stash_items=stash_items,
            equipment_items=equip_items,
            photo_file_id=row["photo_file_id"],
            updated_at=row["updated_at"],
            combat_stats=combat_stats,
            has_ship=has_ship,
            ship_data=ship_data,
            energy=max(0, min(max_energy, energy)),
            max_energy=max_energy,
            active_effects=active_effects,
            injuries=injuries,
            implants=implants,
            mech_data=mech_data,
        )

    def create_character(
        self,
        user_id: int,
        name: str,
        age: str = "",
        height: str = "",
        summary: str = "",
        stats: dict[str, int] | None = None,
        photo_file_id: str | None = None,
        credits: int = 0,
        inventory: str | list[InventoryItem] = "",
    ) -> Character:
        clean_name = name.strip()
        if not clean_name:
            raise CharacterError("Имя персонажа не может быть пустым.")
        st = stats if stats is not None else default_stats()
        con = st.get("Телосложение", 0)
        max_hp = calc_base_hp(con)
        max_e = calc_base_max_energy(con)
        now = datetime.now(timezone.utc).isoformat(timespec="seconds")
        inv_json = (
            dump_inventory_data(inventory)
            if isinstance(inventory, list)
            else dump_inventory_data(parse_inventory_data(inventory))
        )

        with self._connect() as conn:
            conn.execute("UPDATE characters SET is_active = 0 WHERE user_id = ?", (user_id,))
            cur = conn.execute(
                """
                INSERT INTO characters (
                    user_id, is_active, name, age, height, summary, stats_json,
                    hp, max_hp, energy, max_energy, credits, inventory, photo_file_id, updated_at
                ) VALUES (?, 1, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    user_id,
                    clean_name,
                    age.strip(),
                    height.strip(),
                    summary.strip(),
                    json.dumps(st, ensure_ascii=False),
                    max_hp,
                    max_hp,
                    max_e,
                    max_e,
                    max(0, credits),
                    inv_json,
                    photo_file_id,
                    now,
                ),
            )
            char_id = cur.lastrowid
            row = conn.execute("SELECT * FROM characters WHERE id = ?", (char_id,)).fetchone()
            return self._row_to_char(row)

    def list_characters(self, user_id: int) -> list[Character]:
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT * FROM characters WHERE user_id = ? ORDER BY is_active DESC, id DESC",
                (user_id,),
            ).fetchall()
            return [self._row_to_char(r) for r in rows]

    def get_character(self, user_id: int, char_id: int) -> Character | None:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM characters WHERE id = ? AND user_id = ?",
                (char_id, user_id),
            ).fetchone()
            return self._row_to_char(row) if row else None

    def get_active_character(self, user_id: int) -> Character | None:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM characters WHERE user_id = ? ORDER BY is_active DESC, id DESC LIMIT 1",
                (user_id,),
            ).fetchone()
            return self._row_to_char(row) if row else None

    def set_active_character(self, user_id: int, char_id: int) -> Character | None:
        with self._connect() as conn:
            target = conn.execute(
                "SELECT id FROM characters WHERE id = ? AND user_id = ?",
                (char_id, user_id),
            ).fetchone()
            if not target:
                return None
            conn.execute("UPDATE characters SET is_active = 0 WHERE user_id = ?", (user_id,))
            conn.execute("UPDATE characters SET is_active = 1 WHERE id = ?", (char_id,))
            row = conn.execute("SELECT * FROM characters WHERE id = ?", (char_id,)).fetchone()
            return self._row_to_char(row)

    def update_field(self, user_id: int, char_id: int, field: str, value: object) -> Character | None:
        allowed = {
            "name",
            "age",
            "height",
            "summary",
            "stats_json",
            "hp",
            "max_hp",
            "credits",
            "inventory",
            "stash",
            "equipment",
            "photo_file_id",
            "combat_stats_json",
            "has_ship",
            "ship_json",
            "energy",
            "max_energy",
            "active_effects_json",
            "injuries_json",
            "implants_json",
            "mech_json",
        }
        if field not in allowed:
            raise CharacterError(f"Неизвестное поле: {field}")

        now = datetime.now(timezone.utc).isoformat(timespec="seconds")
        with self._connect() as conn:
            conn.execute(
                f"UPDATE characters SET {field} = ?, updated_at = ? WHERE id = ? AND user_id = ?",
                (value, now, char_id, user_id),
            )
            row = conn.execute(
                "SELECT * FROM characters WHERE id = ? AND user_id = ?",
                (char_id, user_id),
            ).fetchone()
            return self._row_to_char(row) if row else None

    def delete_character(self, user_id: int, char_id: int) -> bool:
        with self._connect() as conn:
            cur = conn.execute(
                "DELETE FROM characters WHERE id = ? AND user_id = ?",
                (char_id, user_id),
            )
            if cur.rowcount == 0:
                return False
            # Ensure another character becomes active if any remain
            next_row = conn.execute(
                "SELECT id FROM characters WHERE user_id = ? ORDER BY is_active DESC, id DESC LIMIT 1",
                (user_id,),
            ).fetchone()
            if next_row:
                conn.execute("UPDATE characters SET is_active = 1 WHERE id = ?", (next_row["id"],))
            return True

    @staticmethod
    def _bucket_column(bucket: str) -> str:
        if bucket not in BUCKET_META:
            raise CharacterError(f"Неизвестный контейнер: {bucket}")
        return BUCKET_META[bucket][2]

    @staticmethod
    def _merge_item(items: list[InventoryItem], item: InventoryItem) -> None:
        if (
            item.slot in ("weapon", "mag", "armor", "helmet")
            or item.max_ammo > 0
            or item.rig_slots > 0
            or item.armor_kz > 0
            or item.max_durability > 0
            or item.upgrades
        ):
            items.append(item)
            return
        for idx, existing in enumerate(items):
            if (
                existing.slot == item.slot
                and existing.name.lower() == item.name.lower()
                and existing.price == item.price
                and existing.condition == item.condition
                and existing.note == item.note
                and existing.armor_def == item.armor_def
                and existing.ammo_type == item.ammo_type
                and not existing.upgrades
            ):
                items[idx] = InventoryItem(
                    name=existing.name,
                    qty=existing.qty + item.qty,
                    price=existing.price,
                    rarity=existing.rarity or item.rarity,
                    condition=existing.condition,
                    tags=existing.tags or item.tags,
                    note=existing.note,
                    slot=existing.slot,
                    ammo_type=existing.ammo_type,
                    armor_def=existing.armor_def,
                )
                return
        items.append(item)

    def add_inventory_item(
        self,
        user_id: int,
        char_id: int,
        item: InventoryItem,
        bucket: str = "backpack",
    ) -> Character | None:
        col = self._bucket_column(bucket)
        char = self.get_character(user_id, char_id)
        if char is None:
            return None
        items = list(char.get_bucket_items(bucket))
        self._merge_item(items, item)
        return self.update_field(user_id, char_id, col, dump_inventory_data(items))

    def update_inventory_item(
        self,
        user_id: int,
        char_id: int,
        item_idx: int,
        *,
        bucket: str = "backpack",
        name: str | None = None,
        qty: int | None = None,
        price: int | None = None,
        note: str | None = None,
        slot: str | None = None,
        attack_expr: str | None = None,
        damage_expr: str | None = None,
        ammo: int | None = None,
        max_ammo: int | None = None,
        burst_cost: int | None = None,
        auto_cost: int | None = None,
        allow_single: bool | None = None,
        allow_burst: bool | None = None,
        allow_auto: bool | None = None,
        armor_def: str | None = None,
        rig_items: tuple[dict[str, object] | None, ...] | None = None,
    ) -> Character | None:
        col = self._bucket_column(bucket)
        char = self.get_character(user_id, char_id)
        if char is None:
            return None
        items = list(char.get_bucket_items(bucket))
        if not (0 <= item_idx < len(items)):
            return None
        old = items[item_idx]
        new_max_ammo = max(0, max_ammo) if max_ammo is not None else old.max_ammo
        new_ammo = max(0, ammo) if ammo is not None else old.ammo
        if new_max_ammo > 0 and new_ammo > new_max_ammo:
            new_ammo = new_max_ammo
        items[item_idx] = InventoryItem(
            name=name.strip() if name is not None else old.name,
            qty=max(1, qty) if qty is not None else old.qty,
            price=max(0, price) if price is not None else old.price,
            rarity=old.rarity,
            condition=old.condition,
            tags=old.tags,
            note=note.strip() if note is not None else old.note,
            slot=slot if slot is not None else old.slot,
            attack_expr=attack_expr.strip() if attack_expr is not None else old.attack_expr,
            damage_expr=damage_expr.strip() if damage_expr is not None else old.damage_expr,
            ammo=new_ammo,
            max_ammo=new_max_ammo,
            ammo_type=old.ammo_type,
            burst_cost=max(1, burst_cost) if burst_cost is not None else old.burst_cost,
            auto_cost=max(1, auto_cost) if auto_cost is not None else old.auto_cost,
            allow_single=allow_single if allow_single is not None else old.allow_single,
            allow_burst=allow_burst if allow_burst is not None else old.allow_burst,
            allow_auto=allow_auto if allow_auto is not None else old.allow_auto,
            armor_def=armor_def.strip() if armor_def is not None else old.armor_def,
            armor_kz=old.armor_kz,
            durability=old.durability,
            max_durability=old.max_durability,
            rig_slots=old.rig_slots,
            rig_items=rig_items if rig_items is not None else old.rig_items,
            upgrades=old.upgrades,
        )
        return self.update_field(user_id, char_id, col, dump_inventory_data(items))

    def toggle_weapon_mode(
        self, user_id: int, char_id: int, item_idx: int, mode: str
    ) -> Character | None:
        char = self.get_character(user_id, char_id)
        if char is None or not (0 <= item_idx < len(char.equipment_items)):
            return None
        w = char.equipment_items[item_idx]
        if mode == "single":
            return self.update_inventory_item(
                user_id, char_id, item_idx, bucket="equipment", allow_single=not w.allow_single
            )
        if mode == "burst":
            return self.update_inventory_item(
                user_id, char_id, item_idx, bucket="equipment", allow_burst=not w.allow_burst
            )
        if mode == "auto":
            return self.update_inventory_item(
                user_id, char_id, item_idx, bucket="equipment", allow_auto=not w.allow_auto
            )
        return char

    def apply_incoming_damage_with_armor(
        self,
        user_id: int,
        char_id: int,
        incoming_dmg: int,
        hit_zone: str = "body",
        *,
        damage_source: str = "ranged",
        is_crit: bool = False,
        rng: random.Random | None = None,
        check_injuries: bool = True,
    ) -> tuple[bool, str, Character | None]:
        """Resolve incoming damage against equipped body armor or helmet, reducing durability, HP, and checking injuries."""
        char = self.get_character(user_id, char_id)
        if char is None:
            return False, "Персонаж не найден.", None
        dmg = max(0, int(incoming_dmg))
        eq_items = list(char.equipment_items)
        inj_debuffs = get_injury_debuffs(char.injuries)

        best_idx = -1
        best_eff_kz = -1
        for i, it in enumerate(eq_items):
            if hit_zone == "head":
                is_zone_match = it.slot == "helmet"
            else:
                is_zone_match = it.slot == "armor" or (
                    it.slot not in ("helmet", "clothing") and it.rig_slots <= 0 and it.armor_kz > 0
                )
            if is_zone_match:
                eff = effective_armor_kz(it.armor_kz, it.durability, it.max_durability)
                if eff > best_eff_kz:
                    best_eff_kz = eff
                    best_idx = i

        imp = get_implant_totals(char.implants)
        body_kz_bonus = imp["body_kz"] if hit_zone != "head" else 0

        if best_idx < 0 or best_eff_kz <= 0:
            if body_kz_bonus > 0:
                eff_sub_kz = min(INFANTRY_KZ_CAP, body_kz_bonus)
                res_sub = resolve_armor_hit(dmg, eff_sub_kz, 999, 0)
                ribs_extra = inj_debuffs.incoming_body_extra if (hit_zone != "head" and not res_sub.ricochet and res_sub.hp_damage > 0) else 0
                hp_dmg = res_sub.hp_damage + ribs_extra
                new_hp = max(0, char.hp - hp_dmg)
                updated = self.update_field(user_id, char_id, "hp", new_hp)
                inj_note = None
                if check_injuries and updated is not None and not res_sub.ricochet and hp_dmg > 0:
                    new_inj, inj_note = resolve_injury_on_hit(
                        updated,
                        hp_dmg,
                        new_hp,
                        hit_zone=hit_zone,
                        damage_source=damage_source,
                        is_crit=is_crit,
                        had_zone_armor=False,
                        rng=rng,
                    )
                    if new_inj != updated.injuries:
                        updated = self.update_field(user_id, char_id, "injuries_json", dump_injuries(new_inj)) or updated
                if res_sub.ricochet:
                    msg = f"🛡 Подкожная броня (КЗ {eff_sub_kz}): рикошет <b>0</b> урона (бросок {dmg})!"
                else:
                    extra_s = f" (+{ribs_extra} от рёбер)" if ribs_extra else ""
                    msg = (
                        f"💥 Подкожная броня (КЗ {eff_sub_kz}) пробита — прошло <b>{hp_dmg}</b> урона{extra_s}! "
                        f"HP: {char.hp} → <b>{new_hp}/{char.max_hp}</b>."
                    )
                if inj_note:
                    msg += f"\n• {inj_note}"
                return True, msg, updated
            ribs_extra = inj_debuffs.incoming_body_extra if (hit_zone != "head" and dmg > 0) else 0
            hp_dmg = dmg + ribs_extra
            new_hp = max(0, char.hp - hp_dmg)
            updated = self.update_field(user_id, char_id, "hp", new_hp)
            inj_note = None
            if check_injuries and updated is not None and hp_dmg > 0:
                new_inj, inj_note = resolve_injury_on_hit(
                    updated,
                    hp_dmg,
                    new_hp,
                    hit_zone=hit_zone,
                    damage_source=damage_source,
                    is_crit=is_crit,
                    had_zone_armor=False,
                    rng=rng,
                )
                if new_inj != updated.injuries:
                    updated = self.update_field(user_id, char_id, "injuries_json", dump_injuries(new_inj)) or updated
            extra_s = f" (+{ribs_extra} от рёбер)" if ribs_extra else ""
            msg = (
                f"💥 Броня отсутствует или сломана — прошло <b>{hp_dmg}</b> урона{extra_s}! "
                f"HP: {char.hp} → <b>{new_hp}/{char.max_hp}</b>."
            )
            if inj_note:
                msg += f"\n• {inj_note}"
            return True, msg, updated

        armor = eq_items[best_idx]
        if body_kz_bonus > 0:
            # v2.2: apply subdermal Kevlar (+1 body KZ, capped at 7) AFTER durability halving
            base_eff = effective_armor_kz(armor.armor_kz, armor.durability, armor.max_durability)
            capped_eff = min(INFANTRY_KZ_CAP, base_eff + body_kz_bonus)
            if dmg < capped_eff:
                loss = 1 if armor.durability > 0 else 0
                new_dur = max(0, armor.durability - loss)
                res = ArmorHitResult(
                    incoming_dmg=dmg,
                    eff_kz=capped_eff,
                    new_eff_kz=min(INFANTRY_KZ_CAP, effective_armor_kz(armor.armor_kz, new_dur, armor.max_durability) + body_kz_bonus),
                    ricochet=True,
                    penetrated=False,
                    hp_damage=0,
                    durability_loss=loss,
                    new_durability=new_dur,
                    max_durability=armor.max_durability,
                )
            else:
                hp_d = max(1, dmg - capped_eff) if dmg > 0 else 0
                loss = (3 if dmg >= capped_eff + 4 else 2) if armor.durability > 0 else 0
                new_dur = max(0, armor.durability - loss)
                res = ArmorHitResult(
                    incoming_dmg=dmg,
                    eff_kz=capped_eff,
                    new_eff_kz=min(INFANTRY_KZ_CAP, effective_armor_kz(armor.armor_kz, new_dur, armor.max_durability) + body_kz_bonus),
                    ricochet=False,
                    penetrated=True,
                    hp_damage=hp_d,
                    durability_loss=loss,
                    new_durability=new_dur,
                    max_durability=armor.max_durability,
                )
        else:
            res = resolve_armor_hit(dmg, armor.armor_kz, armor.durability, armor.max_durability)
        eq_items[best_idx] = InventoryItem.from_dict(
            {**armor.to_dict(), "durability": res.new_durability}
        )
        self.update_field(user_id, char_id, "equipment", dump_inventory_data(eq_items))
        ribs_extra = inj_debuffs.incoming_body_extra if (hit_zone != "head" and not res.ricochet and res.hp_damage > 0) else 0
        hp_dmg = res.hp_damage + ribs_extra
        new_hp = max(0, char.hp - hp_dmg)
        updated = self.update_field(user_id, char_id, "hp", new_hp)

        inj_note = None
        if check_injuries and updated is not None and not res.ricochet and hp_dmg > 0:
            new_inj, inj_note = resolve_injury_on_hit(
                updated,
                hp_dmg,
                new_hp,
                hit_zone=hit_zone,
                damage_source=damage_source,
                is_crit=is_crit,
                had_zone_armor=False,
                rng=rng,
            )
            if new_inj != updated.injuries:
                updated = self.update_field(user_id, char_id, "injuries_json", dump_injuries(new_inj)) or updated

        dur_note = f"ПБ: {armor.durability} → <b>{res.new_durability}/{res.max_durability}</b>"
        if res.new_durability == 0 and armor.durability > 0:
            dur_note += " (💥 сломана!)"
        elif res.new_eff_kz < res.eff_kz:
            dur_note += f" (⚠️ КЗ снижен до {res.new_eff_kz})"

        if res.ricochet:
            msg = (
                f"🛡 <b>Рикошет!</b> Броня «{html.escape(armor.name)}» (КЗ {res.eff_kz}) "
                f"остановила удар <b>{dmg}</b>.\n"
                f"• HP без потерь: <b>{new_hp}/{char.max_hp}</b> | {dur_note}"
            )
        else:
            extra_s = f" (+{ribs_extra} от рёбер)" if ribs_extra else ""
            msg = (
                f"💥 <b>Пробитие!</b> Удар <b>{dmg}</b> ≥ КЗ {res.eff_kz} («{html.escape(armor.name)}»).\n"
                f"• Прошло урона: <b>{hp_dmg}</b>{extra_s} (HP: {char.hp} → <b>{new_hp}/{char.max_hp}</b>) | {dur_note}"
            )
            if inj_note:
                msg += f"\n• {inj_note}"
        return True, msg, updated

    def repair_armor(
        self,
        user_id: int,
        char_id: int,
        item_idx: int,
        amount: int | None = None,
    ) -> tuple[bool, str, Character | None]:
        """Repair armor durability in equipment (full repair when amount is None)."""
        char = self.get_character(user_id, char_id)
        if char is None:
            return False, "Персонаж не найден.", None
        eq_items = list(char.equipment_items)
        if not (0 <= item_idx < len(eq_items)):
            return False, "Броня не найдена.", None
        armor = eq_items[item_idx]
        if armor.max_durability <= 0:
            return False, "У этого предмета нет шкалы прочности.", None
        old_dur = armor.durability
        new_dur = (
            armor.max_durability
            if amount is None
            else max(0, min(armor.max_durability, old_dur + amount))
        )
        eq_items[item_idx] = InventoryItem.from_dict(
            {**armor.to_dict(), "durability": new_dur}
        )
        updated = self.update_field(user_id, char_id, "equipment", dump_inventory_data(eq_items))
        return (
            True,
            f"🔧 «{armor.name}» починена: ПБ {old_dur} → {new_dur}/{armor.max_durability}",
            updated,
        )

    def adjust_armor_durability(
        self,
        user_id: int,
        char_id: int,
        delta: int,
    ) -> tuple[bool, str, Character | None]:
        """Adjust durability (+/-1 etc.) on the best/first equipped armor."""
        char = self.get_character(user_id, char_id)
        if char is None:
            return False, "Персонаж не найден.", None
        eq_items = list(char.equipment_items)
        target_idx = -1
        for i, it in enumerate(eq_items):
            if it.slot in ("armor", "helmet") and it.max_durability > 0:
                target_idx = i
                break
        if target_idx < 0:
            return False, "У персонажа нет брони со шкалой прочности.", None
        return self.repair_armor(user_id, char_id, target_idx, amount=delta)

    def consume_rig_item(
        self,
        user_id: int,
        char_id: int,
        rig_idx: int,
        slot_idx: int,
    ) -> tuple[bool, str, InventoryItem | None, Character | None]:
        """Consume 1 unit of an item in a tactical rig slot (clearing the slot if qty reaches 0)."""
        char = self.get_character(user_id, char_id)
        if char is None:
            return False, "Персонаж не найден.", None, None
        eq_items = list(char.equipment_items)
        if not (0 <= rig_idx < len(eq_items)):
            return False, "Разгрузка не найдена.", None, None
        rig = eq_items[rig_idx]
        if rig.rig_slots <= 0 or not (0 <= slot_idx < rig.rig_slots):
            return False, "Неверный слот разгрузки.", None, None
        raw = rig.rig_items[slot_idx] if slot_idx < len(rig.rig_items) else None
        if raw is None:
            return False, "Слот пуст.", None, None
        s_item = InventoryItem.from_dict(raw)
        slots = list(rig.rig_items)
        if s_item.qty > 1:
            dec = InventoryItem(
                name=s_item.name,
                qty=s_item.qty - 1,
                price=s_item.price,
                rarity=s_item.rarity,
                condition=s_item.condition,
                tags=s_item.tags,
                note=s_item.note,
                slot=s_item.slot,
                attack_expr=s_item.attack_expr,
                damage_expr=s_item.damage_expr,
                ammo=s_item.ammo,
                max_ammo=s_item.max_ammo,
                burst_cost=s_item.burst_cost,
                auto_cost=s_item.auto_cost,
                allow_single=s_item.allow_single,
                allow_burst=s_item.allow_burst,
                allow_auto=s_item.allow_auto,
                armor_def=s_item.armor_def,
                armor_kz=s_item.armor_kz,
                durability=s_item.durability,
                max_durability=s_item.max_durability,
                rig_slots=s_item.rig_slots,
                rig_items=s_item.rig_items,
            )
            slots[slot_idx] = dec.to_dict()
        else:
            slots[slot_idx] = None
        updated = self.update_inventory_item(
            user_id, char_id, rig_idx, bucket="equipment", rig_items=tuple(slots)
        )
        return True, f"Использован: {s_item.name}", s_item, updated

    def buy_shop_item(
        self, user_id: int, char_id: int, cat_key: str, item_key: str
    ) -> tuple[bool, str, Character | None]:
        """Purchase a shop item for a character, deducting credits and placing into equipment or backpack."""
        entries = SHOP_CATALOG.get(cat_key, ())
        match = next((entry for entry in entries if entry[0] == item_key), None)
        if match is None:
            return False, "Товар не найден в магазине.", None
        _, _, tmpl = match
        char = self.get_character(user_id, char_id)
        if char is None:
            return False, "Персонаж не найден.", None
        base_cost = tmpl.price * max(1, tmpl.qty)
        cha = get_effective_charisma(char)
        pack_cost = calc_shop_buy_price(base_cost, cha)
        if char.credits < pack_cost:
            return (
                False,
                f"⚠️ Недостаточно кредитов! Нужно {pack_cost} кр., у вас {char.credits} кр.",
                char,
            )
        target_bucket = (
            "equipment"
            if tmpl.slot in ("weapon", "armor", "helmet", "clothing", "deck", "drone")
            else "backpack"
        )
        self.update_field(user_id, char_id, "credits", char.credits - pack_cost)
        item_to_add = tmpl
        unequipped_notes: list[str] = []
        if target_bucket == "equipment" and tmpl.slot in ("armor", "helmet", "clothing", "deck", "drone"):
            eq_list = list(char.equipment_items)
            bp_list = list(char.inventory_items)
            kept_eq: list[InventoryItem] = []
            transferred_rig: list[dict[str, object] | None] = (
                list(tmpl.rig_items) if tmpl.rig_slots > 0 else []
            )
            for old_it in eq_list:
                if old_it.slot == tmpl.slot:
                    if tmpl.slot == "clothing" and old_it.rig_items:
                        old_slots = list(old_it.rig_items)
                        for s_idx, raw_s in enumerate(old_slots):
                            if raw_s is None:
                                continue
                            placed = False
                            for n_idx in range(len(transferred_rig)):
                                if transferred_rig[n_idx] is None:
                                    transferred_rig[n_idx] = raw_s
                                    placed = True
                                    break
                            if not placed:
                                self._merge_item(bp_list, InventoryItem.from_dict(raw_s))
                        old_it = InventoryItem.from_dict(
                            {**old_it.to_dict(), "rig_items": [None] * old_it.rig_slots}
                        )
                    self._merge_item(bp_list, old_it)
                    unequipped_notes.append(old_it.name)
                else:
                    kept_eq.append(old_it)
            if tmpl.slot == "clothing" and tmpl.rig_slots > 0:
                item_to_add = InventoryItem.from_dict(
                    {**tmpl.to_dict(), "rig_items": transferred_rig}
                )
            if unequipped_notes:
                self.update_field(user_id, char_id, "equipment", dump_inventory_data(kept_eq))
                self.update_field(user_id, char_id, "inventory", dump_inventory_data(bp_list))
        updated = self.add_inventory_item(user_id, char_id, item_to_add, bucket=target_bucket)
        dst_lbl = "Снаряжение" if target_bucket == "equipment" else "Рюкзак"
        swap_note = f" (снято в Рюкзак: {', '.join(unequipped_notes)})" if unequipped_notes else ""
        return (
            True,
            f"✅ Куплено: {tmpl.name} (-{pack_cost} кр.) → {dst_lbl}{swap_note}",
            updated,
        )

    def sell_inventory_item(
        self,
        user_id: int,
        char_id: int,
        bucket: str,
        item_idx: int,
        sell_all: bool = False,
    ) -> tuple[bool, str, Character | None]:
        """Sell 1 or full stack of an inventory item for credits."""
        char = self.get_character(user_id, char_id)
        if char is None:
            return False, "Персонаж не найден.", None
        items = list(char.get_bucket_items(bucket))
        if not (0 <= item_idx < len(items)):
            return False, "Предмет не найден.", char
        it = items[item_idx]
        sell_qty = it.qty if sell_all else 1
        unit_sell = calc_shop_sell_price(it.price, get_effective_charisma(char))
        earned = unit_sell * sell_qty
        col = self._bucket_column(bucket)
        if sell_qty >= it.qty:
            items.pop(item_idx)
        else:
            items[item_idx] = InventoryItem(
                name=it.name,
                qty=it.qty - sell_qty,
                price=it.price,
                rarity=it.rarity,
                condition=it.condition,
                tags=it.tags,
                note=it.note,
                slot=it.slot,
                attack_expr=it.attack_expr,
                damage_expr=it.damage_expr,
                ammo=it.ammo,
                max_ammo=it.max_ammo,
                burst_cost=it.burst_cost,
                auto_cost=it.auto_cost,
                allow_single=it.allow_single,
                allow_burst=it.allow_burst,
                allow_auto=it.allow_auto,
                armor_def=it.armor_def,
                armor_kz=it.armor_kz,
                durability=it.durability,
                max_durability=it.max_durability,
                rig_slots=it.rig_slots,
                rig_items=it.rig_items,
            )
        self.update_field(user_id, char_id, col, dump_inventory_data(items))
        updated = self.update_field(user_id, char_id, "credits", char.credits + earned)
        qty_s = f" ×{sell_qty}" if sell_qty > 1 else ""
        return True, f"💰 Продано: {it.name}{qty_s} (+{earned} кр.)", updated

    def sell_all_bucket_items(
        self, user_id: int, char_id: int, bucket: str
    ) -> tuple[bool, str, Character | None]:
        """Sell all items in a bucket (backpack/stash/equipment) and add credits."""
        char = self.get_character(user_id, char_id)
        if char is None:
            return False, "Персонаж не найден.", None
        items = list(char.get_bucket_items(bucket))
        if not items:
            return False, "Здесь нечего продавать.", char
        cha = get_effective_charisma(char)
        total_earned = sum(calc_shop_sell_price(it.price, cha) * max(1, it.qty) for it in items)
        total_count = sum(max(1, it.qty) for it in items)
        col = self._bucket_column(bucket)
        self.update_field(user_id, char_id, col, "[]")
        updated = self.update_field(user_id, char_id, "credits", char.credits + total_earned)
        return True, f"💰 Продано всё ({total_count} шт.) за +{total_earned} кр.!", updated

    def put_item_in_rig(
        self,
        user_id: int,
        char_id: int,
        rig_idx: int,
        slot_idx: int,
        from_bucket: str,
        item_idx: int,
    ) -> tuple[bool, str, Character | None]:
        char = self.get_character(user_id, char_id)
        if char is None or not (0 <= rig_idx < len(char.equipment_items)):
            return False, "Разгрузка не найдена.", None
        rig = char.equipment_items[rig_idx]
        if rig.rig_slots <= 0 or not (0 <= slot_idx < rig.rig_slots):
            return False, "Неверный слот разгрузки.", char
        if rig.rig_items[slot_idx] is not None:
            return False, "Этот слот разгрузки уже занят!", char

        src_items = list(char.get_bucket_items(from_bucket))
        if not (0 <= item_idx < len(src_items)):
            return False, "Предмет не найден.", char
        picked = src_items[item_idx]
        if picked.rig_slots > 0:
            return False, "Нельзя положить разгрузку внутрь разгрузки.", char

        single_copy = InventoryItem.from_dict({**picked.to_dict(), "qty": 1})
        if picked.qty > 1:
            src_items[item_idx] = InventoryItem.from_dict(
                {**picked.to_dict(), "qty": picked.qty - 1}
            )
        else:
            src_items.pop(item_idx)

        new_rig_items = list(rig.rig_items)
        new_rig_items[slot_idx] = single_copy.to_dict()

        src_col = self._bucket_column(from_bucket)
        self.update_field(user_id, char_id, src_col, dump_inventory_data(src_items))
        updated = self.update_inventory_item(
            user_id, char_id, rig_idx, bucket="equipment", rig_items=tuple(new_rig_items)
        )
        return True, f"✅ «{single_copy.name}» помещён в слот {slot_idx + 1}.", updated

    def add_new_item_to_rig(
        self,
        user_id: int,
        char_id: int,
        rig_idx: int,
        slot_idx: int,
        item: InventoryItem,
    ) -> tuple[bool, str, Character | None]:
        char = self.get_character(user_id, char_id)
        if char is None or not (0 <= rig_idx < len(char.equipment_items)):
            return False, "Разгрузка не найдена.", None
        rig = char.equipment_items[rig_idx]
        if rig.rig_slots <= 0 or not (0 <= slot_idx < rig.rig_slots):
            return False, "Неверный слот разгрузки.", char
        if rig.rig_items[slot_idx] is not None:
            return False, "Слот уже занят!", char

        new_rig_items = list(rig.rig_items)
        new_rig_items[slot_idx] = item.to_dict()
        updated = self.update_inventory_item(
            user_id, char_id, rig_idx, bucket="equipment", rig_items=tuple(new_rig_items)
        )
        return True, f"✅ «{item.name}» добавлен в слот {slot_idx + 1}.", updated

    def remove_item_from_rig(
        self,
        user_id: int,
        char_id: int,
        rig_idx: int,
        slot_idx: int,
        to_bucket: str = "backpack",
    ) -> tuple[bool, str, Character | None]:
        char = self.get_character(user_id, char_id)
        if char is None or not (0 <= rig_idx < len(char.equipment_items)):
            return False, "Разгрузка не найдена.", None
        rig = char.equipment_items[rig_idx]
        if rig.rig_slots <= 0 or not (0 <= slot_idx < rig.rig_slots):
            return False, "Неверный слот разгрузки.", char
        raw_slot = rig.rig_items[slot_idx]
        if raw_slot is None:
            return False, "Слот уже пуст.", char

        extracted = InventoryItem.from_dict(raw_slot)
        new_rig_items = list(rig.rig_items)
        new_rig_items[slot_idx] = None
        self.update_inventory_item(
            user_id, char_id, rig_idx, bucket="equipment", rig_items=tuple(new_rig_items)
        )
        updated = self.add_inventory_item(user_id, char_id, extracted, bucket=to_bucket)
        return True, f"🎒 «{extracted.name}» убран в {BUCKET_META[to_bucket][1]}.", updated

    def load_magazine_ammo(
        self,
        user_id: int,
        char_id: int,
        raw_input: str,
        *,
        bucket: str = "backpack",
        item_idx: int = 0,
        rig_idx: int | None = None,
        slot_idx: int | None = None,
    ) -> tuple[bool, str, Character | None]:
        """Set or delta-load bullets into a specific magazine (in rig slot or bucket)."""
        char = self.get_character(user_id, char_id)
        if char is None:
            return False, "Персонаж не найден.", None

        if rig_idx is not None and slot_idx is not None:
            if not (0 <= rig_idx < len(char.equipment_items)):
                return False, "Разгрузка не найдена.", char
            rig = char.equipment_items[rig_idx]
            if not (0 <= slot_idx < rig.rig_slots) or rig.rig_items[slot_idx] is None:
                return False, "Магазин не найден в слоте.", char
            mag = InventoryItem.from_dict(rig.rig_items[slot_idx])
            if mag.max_ammo <= 0:
                return False, "Это не магазин.", char
            try:
                new_ammo = apply_numeric_change(mag.ammo, raw_input, minimum=0, maximum=mag.max_ammo)
            except CharacterError as exc:
                return False, str(exc), char
            updated_mag = InventoryItem.from_dict({**mag.to_dict(), "ammo": new_ammo})
            new_rig_items = list(rig.rig_items)
            new_rig_items[slot_idx] = updated_mag.to_dict()
            updated = self.update_inventory_item(
                user_id, char_id, rig_idx, bucket="equipment", rig_items=tuple(new_rig_items)
            )
            return True, f"🔫 {mag.name}: {new_ammo}/{mag.max_ammo}", updated

        items = list(char.get_bucket_items(bucket))
        if not (0 <= item_idx < len(items)):
            return False, "Магазин не найден.", char
        mag = items[item_idx]
        if mag.max_ammo <= 0:
            return False, "У этого предмета нет ёмкости магазина.", char
        try:
            new_ammo = apply_numeric_change(mag.ammo, raw_input, minimum=0, maximum=mag.max_ammo)
        except CharacterError as exc:
            return False, str(exc), char
        updated = self.update_inventory_item(
            user_id, char_id, item_idx, bucket=bucket, ammo=new_ammo
        )
        return True, f"🔫 {mag.name}: {new_ammo}/{mag.max_ammo}", updated

    @staticmethod
    def find_rig_magazines(char: Character) -> list[tuple[int, int, InventoryItem]]:
        """Return (rig_idx, slot_idx, mag_item) for all magazines inside equipped rigs."""
        found: list[tuple[int, int, InventoryItem]] = []
        for r_idx, eq in enumerate(char.equipment_items):
            if eq.rig_slots <= 0:
                continue
            for s_idx, raw_slot in enumerate(eq.rig_items):
                if raw_slot is None:
                    continue
                it = InventoryItem.from_dict(raw_slot)
                if it.slot == "mag" or (it.max_ammo > 0 and it.slot != "weapon"):
                    found.append((r_idx, s_idx, it))
        return found

    def reload_weapon_from_rig(
        self,
        user_id: int,
        char_id: int,
        weapon_idx: int,
        rig_idx: int | None = None,
        slot_idx: int | None = None,
    ) -> tuple[bool, str, Character | None, InventoryItem | None]:
        """Swap weapon ammo with a charged magazine from an equipped rig."""
        char = self.get_character(user_id, char_id)
        if char is None or not (0 <= weapon_idx < len(char.equipment_items)):
            return False, "Оружие не найдено.", None, None
        weapon = char.equipment_items[weapon_idx]
        if weapon.max_ammo <= 0:
            return False, "Это оружие не требует перезарядки.", char, weapon

        mags = self.find_rig_magazines(char)
        if not mags:
            return (
                False,
                "⚠️ В надетой разгрузке нет магазинов! (Магазины в рюкзаке недоступны для быстрой перезарядки)",
                char,
                weapon,
            )

        chosen: tuple[int, int, InventoryItem] | None = None
        w_cal = weapon.ammo_type.strip().lower()
        if rig_idx is not None and slot_idx is not None:
            for r_i, s_i, m in mags:
                if r_i == rig_idx and s_i == slot_idx:
                    m_cal = m.ammo_type.strip().lower()
                    if w_cal and m_cal != w_cal:
                        return (
                            False,
                            f"⚠️ Калибр не подходит! Оружию нужен {weapon.ammo_type}, а в магазине {m.ammo_type or 'другой'}.",
                            char,
                            weapon,
                        )
                    chosen = (r_i, s_i, m)
                    break
        else:
            for r_i, s_i, m in mags:
                m_cal = m.ammo_type.strip().lower()
                if m.ammo > 0 and (not w_cal or m_cal == w_cal):
                    chosen = (r_i, s_i, m)
                    break

        if chosen is None or chosen[2].ammo <= 0:
            if w_cal and any(m.ammo > 0 for _, _, m in mags):
                return (
                    False,
                    f"⚠️ В разгрузке нет заряженного магазина калибра {weapon.ammo_type}!",
                    char,
                    weapon,
                )
            return False, "⚠️ В разгрузке нет заряженных магазинов!", char, weapon

        c_rig_idx, c_slot_idx, new_mag = chosen
        rig = char.equipment_items[c_rig_idx]

        spent_mag = InventoryItem(
            name=new_mag.name,
            qty=1,
            price=new_mag.price,
            slot="mag",
            ammo=min(weapon.ammo, new_mag.max_ammo if new_mag.max_ammo > 0 else weapon.max_ammo),
            max_ammo=new_mag.max_ammo if new_mag.max_ammo > 0 else weapon.max_ammo,
            ammo_type=weapon.ammo_type or new_mag.ammo_type,
            upgrades=new_mag.upgrades,
        )
        new_rig_items = list(rig.rig_items)
        new_rig_items[c_slot_idx] = spent_mag.to_dict()

        new_weapon_max = (
            weapon.max_ammo
            if "up_mag" in weapon.upgrades
            else (new_mag.max_ammo if new_mag.max_ammo > 0 else weapon.max_ammo)
        )
        self.update_inventory_item(
            user_id,
            char_id,
            c_rig_idx,
            bucket="equipment",
            rig_items=tuple(new_rig_items),
        )
        updated = self.update_inventory_item(
            user_id,
            char_id,
            weapon_idx,
            bucket="equipment",
            ammo=new_mag.ammo,
            max_ammo=new_weapon_max,
        )
        new_weapon = updated.equipment_items[weapon_idx] if updated else None
        return (
            True,
            f"🔄 {weapon.name} перезаряжен из разгрузки ({new_mag.ammo}/{new_weapon_max})!",
            updated,
            new_weapon,
        )

    def load_magazine_from_pack(
        self,
        user_id: int,
        char_id: int,
        *,
        bucket: str = "backpack",
        item_idx: int = 0,
        rig_idx: int | None = None,
        slot_idx: int | None = None,
    ) -> tuple[bool, str, Character | None]:
        """Load bullets into a magazine from a matching-caliber bullet stack in backpack."""
        char = self.get_character(user_id, char_id)
        if char is None:
            return False, "Персонаж не найден.", None

        if rig_idx is not None and slot_idx is not None:
            eq = list(char.equipment_items)
            if not (0 <= rig_idx < len(eq)) or eq[rig_idx].rig_slots <= 0:
                return False, "Разгрузка не найдена.", None
            rig = eq[rig_idx]
            if not (0 <= slot_idx < rig.rig_slots) or rig.rig_items[slot_idx] is None:
                return False, "Магазин в слоте не найден.", None
            mag = InventoryItem.from_dict(rig.rig_items[slot_idx])  # type: ignore[arg-type]
        else:
            items = list(char.get_bucket_items(bucket))
            if not (0 <= item_idx < len(items)):
                return False, "Магазин не найден.", None
            mag = items[item_idx]

        if mag.max_ammo <= 0:
            return False, "Этот предмет не является магазином.", None
        need = mag.max_ammo - mag.ammo
        if need <= 0:
            return False, f"Магазин «{mag.name}» уже полон ({mag.ammo}/{mag.max_ammo}).", char

        cal = mag.ammo_type.strip().lower()
        bp = list(char.inventory_items)
        bul_idx = -1
        for bi, bit in enumerate(bp):
            if bit.slot == "bullets" and bit.qty > 0:
                if not cal or bit.ammo_type.strip().lower() == cal:
                    bul_idx = bi
                    break
        if bul_idx < 0:
            cal_lbl = f" калибра {mag.ammo_type}" if mag.ammo_type else ""
            return False, f"⚠️ В рюкзаке нет подходящих патронов{cal_lbl}!", char

        bul = bp[bul_idx]
        take = min(need, bul.qty)
        if take >= bul.qty:
            bp.pop(bul_idx)
        else:
            bp[bul_idx] = InventoryItem(
                name=bul.name,
                qty=bul.qty - take,
                price=bul.price,
                rarity=bul.rarity,
                condition=bul.condition,
                tags=bul.tags,
                note=bul.note,
                slot=bul.slot,
                ammo_type=bul.ammo_type,
            )
        self.update_field(user_id, char_id, "inventory", dump_inventory_data(bp))
        return self.load_magazine_ammo(
            user_id,
            char_id,
            f"+{take}",
            bucket=bucket,
            item_idx=item_idx,
            rig_idx=rig_idx,
            slot_idx=slot_idx,
        )

    def spend_weapon_ammo(
        self, user_id: int, char_id: int, item_idx: int, cost: int
    ) -> tuple[bool, str, Character | None, InventoryItem | None]:
        """Deduct ammo from an equipped weapon. Returns (ok, msg, updated_char, updated_weapon)."""
        char = self.get_character(user_id, char_id)
        if char is None or not (0 <= item_idx < len(char.equipment_items)):
            return False, "Оружие не найдено.", None, None
        weapon = char.equipment_items[item_idx]
        if weapon.max_ammo <= 0:
            return False, "У этого оружия нет счётчика патронов.", char, weapon
        if weapon.ammo < cost:
            return (
                False,
                f"⚠️ Недостаточно патронов в {weapon.name} ({weapon.ammo}/{weapon.max_ammo})!",
                char,
                weapon,
            )
        updated = self.update_inventory_item(
            user_id, char_id, item_idx, bucket="equipment", ammo=weapon.ammo - cost
        )
        new_weapon = updated.equipment_items[item_idx] if updated else None
        shot_type = (
            "Автоогонь"
            if cost >= weapon.auto_cost and cost > 1
            else ("Очередь" if cost > 1 else "Выстрел")
        )
        msg = (
            f"🔫 {shot_type} (-{cost}): {weapon.name} — "
            f"осталось {new_weapon.ammo}/{new_weapon.max_ammo}"
            if new_weapon
            else "Выстрел выполнен."
        )
        return True, msg, updated, new_weapon

    def reload_weapon_ammo(
        self, user_id: int, char_id: int, item_idx: int
    ) -> tuple[bool, str, Character | None]:
        char = self.get_character(user_id, char_id)
        if char is None or not (0 <= item_idx < len(char.equipment_items)):
            return False, "Оружие не найдено.", None
        weapon = char.equipment_items[item_idx]
        if weapon.max_ammo <= 0:
            return False, "Это оружие не требует перезарядки.", char
        updated = self.update_inventory_item(
            user_id, char_id, item_idx, bucket="equipment", ammo=weapon.max_ammo
        )
        return True, f"🔄 {weapon.name} перезаряжен ({weapon.max_ammo}/{weapon.max_ammo})!", updated

    def delete_inventory_item(
        self,
        user_id: int,
        char_id: int,
        item_idx: int,
        bucket: str = "backpack",
    ) -> Character | None:
        col = self._bucket_column(bucket)
        char = self.get_character(user_id, char_id)
        if char is None:
            return None
        items = list(char.get_bucket_items(bucket))
        if not (0 <= item_idx < len(items)):
            return None
        items.pop(item_idx)
        return self.update_field(user_id, char_id, col, dump_inventory_data(items))

    def move_inventory_item(
        self,
        user_id: int,
        char_id: int,
        from_bucket: str,
        item_idx: int,
        to_bucket: str,
        qty: int | None = None,
    ) -> Character | None:
        src_col = self._bucket_column(from_bucket)
        dst_col = self._bucket_column(to_bucket)
        if from_bucket == to_bucket:
            return self.get_character(user_id, char_id)
        char = self.get_character(user_id, char_id)
        if char is None:
            return None
        src_items = list(char.get_bucket_items(from_bucket))
        if not (0 <= item_idx < len(src_items)):
            return None
        picked = src_items[item_idx]
        if qty is not None and qty > 0 and picked.qty > qty:
            moved = InventoryItem.from_dict({**picked.to_dict(), "qty": qty})
            src_items[item_idx] = InventoryItem.from_dict({**picked.to_dict(), "qty": picked.qty - qty})
        else:
            moved = src_items.pop(item_idx)
        dst_items = list(char.get_bucket_items(to_bucket))
        if dst_col == "equipment" and (
            moved.slot in ("armor", "helmet", "deck", "drone")
            or (moved.slot == "clothing" and moved.rig_slots > 0)
        ):
            kept_dst: list[InventoryItem] = []
            transferred_rig: list[dict[str, object] | None] = []
            for ex in dst_items:
                is_same_slot = (
                    ex.slot == "clothing" and ex.rig_slots > 0
                    if moved.slot == "clothing"
                    else ex.slot == moved.slot
                )
                if is_same_slot:
                    if moved.slot == "clothing" and ex.rig_items:
                        transferred_rig.extend(
                            it_r if isinstance(it_r, dict) else (it_r.to_dict() if it_r is not None else None)
                            for it_r in ex.rig_items
                        )
                        ex = InventoryItem.from_dict({**ex.to_dict(), "rig_items": [None] * ex.rig_slots})
                    self._merge_item(src_items, ex)
                else:
                    kept_dst.append(ex)
            dst_items = kept_dst
            if moved.slot == "clothing" and transferred_rig and moved.rig_slots > 0:
                new_rig: list[dict[str, object] | None] = [
                    it_r if isinstance(it_r, dict) else (it_r.to_dict() if it_r is not None else None)
                    for it_r in moved.rig_items
                ]
                if len(new_rig) < moved.rig_slots:
                    new_rig.extend([None] * (moved.rig_slots - len(new_rig)))
                for r_val in transferred_rig:
                    if r_val is None:
                        continue
                    placed = False
                    for slot_i in range(moved.rig_slots):
                        if new_rig[slot_i] is None:
                            new_rig[slot_i] = r_val
                            placed = True
                            break
                    if not placed:
                        self._merge_item(src_items, InventoryItem.from_dict(r_val))
                moved = InventoryItem.from_dict({**moved.to_dict(), "rig_items": new_rig[: moved.rig_slots]})
        self._merge_item(dst_items, moved)
        self.update_field(user_id, char_id, src_col, dump_inventory_data(src_items))
        return self.update_field(user_id, char_id, dst_col, dump_inventory_data(dst_items))

    def move_all_bucket(
        self,
        user_id: int,
        char_id: int,
        from_bucket: str,
        to_bucket: str,
    ) -> Character | None:
        src_col = self._bucket_column(from_bucket)
        dst_col = self._bucket_column(to_bucket)
        if from_bucket == to_bucket:
            return self.get_character(user_id, char_id)
        char = self.get_character(user_id, char_id)
        if char is None:
            return None
        src_items = list(char.get_bucket_items(from_bucket))
        if not src_items:
            return char
        dst_items = list(char.get_bucket_items(to_bucket))
        for it in src_items:
            self._merge_item(dst_items, it)
        self.update_field(user_id, char_id, src_col, "[]")
        return self.update_field(user_id, char_id, dst_col, dump_inventory_data(dst_items))

    def clear_inventory_bucket(
        self,
        user_id: int,
        char_id: int,
        bucket: str,
    ) -> Character | None:
        col = self._bucket_column(bucket)
        return self.update_field(user_id, char_id, col, "[]")

    @staticmethod
    def _consume_stash_materials(
        stash_list: list[InventoryItem], reqs: dict[str, int]
    ) -> dict[str, int] | None:
        """Greedily consume cheapest matching stash items for `reqs`. Mutates `stash_list`."""
        remaining = {mat: need for mat, need in reqs.items() if need > 0}
        consumed_counts: dict[str, int] = {}

        while any(v > 0 for v in remaining.values()):
            best_idx = -1
            best_score: tuple[int, int, int] | None = None
            for idx, it in enumerate(stash_list):
                units = get_item_material_units(it)
                useful = sum(min(units.get(m, 0), r) for m, r in remaining.items() if r > 0)
                if useful <= 0:
                    continue
                total_units = sum(units.values())
                score = (max(0, it.price), total_units, -useful)
                if best_score is None or score < best_score:
                    best_score = score
                    best_idx = idx
            if best_idx < 0:
                return None

            picked = stash_list[best_idx]
            picked_units = get_item_material_units(picked)
            for mat in list(remaining.keys()):
                if remaining[mat] > 0:
                    remaining[mat] = max(0, remaining[mat] - picked_units.get(mat, 0))

            consumed_counts[picked.name] = consumed_counts.get(picked.name, 0) + 1
            if picked.qty > 1:
                stash_list[best_idx] = InventoryItem.from_dict(
                    {**picked.to_dict(), "qty": picked.qty - 1}
                )
            else:
                stash_list.pop(best_idx)
        return consumed_counts

    def craft_from_stash(
        self,
        user_id: int,
        char_id: int,
        cat_key: str,
        recipe_key: str,
        roll_d20: int | None = None,
    ) -> tuple[bool, str, Character | None]:
        """Craft an item using ONLY materials from the character's stash, rolling 1d20 + INT vs recipe DC."""
        recipes = CRAFT_RECIPES.get(cat_key, ())
        entry = next((r for r in recipes if r[0] == recipe_key), None)
        if entry is None:
            return False, "Рецепт не найден.", None
        _, _, reqs, out_template = entry

        char = self.get_character(user_id, char_id)
        if char is None:
            return False, "Персонаж не найден.", None

        avail = get_stash_materials(char)
        missing = [
            f"#{mat} (нужно {need}, есть {avail.get(mat, 0)})"
            for mat, need in reqs.items()
            if avail.get(mat, 0) < need
        ]
        if missing:
            return False, "Не хватает материалов в схроне: " + ", ".join(missing), char

        inj = get_injury_debuffs(char.injuries)
        int_mod = get_effective_intellect(char) + inj.craft_pen + get_implant_totals(char.implants)["craft"]
        dc = get_craft_difficulty(recipe_key)
        d20 = int(roll_d20) if roll_d20 is not None else _CHAR_RNG.randint(1, 20)
        total = d20 + int_mod
        is_crit_success = d20 == 20
        is_crit_fail = d20 == 1
        succeeded = is_crit_success or (not is_crit_fail and total >= dc)

        stash_list = list(char.stash_items)
        if not succeeded:
            loss_reqs: dict[str, int] = {}
            if not is_crit_fail:
                first_mat = next(iter(reqs))
                loss_reqs[first_mat] = 1
            else:
                lose_n = max(1, sum(reqs.values()) // 2)
                remaining = dict(reqs)
                while lose_n > 0 and any(v > 0 for v in remaining.values()):
                    for mat in list(remaining.keys()):
                        if lose_n <= 0:
                            break
                        if remaining[mat] > 0:
                            loss_reqs[mat] = loss_reqs.get(mat, 0) + 1
                            remaining[mat] -= 1
                            lose_n -= 1
            lost_counts = self._consume_stash_materials(stash_list, loss_reqs)
            if lost_counts is None:
                return False, "Не удалось подобрать материалы в схроне.", char
            updated = self.update_field(
                user_id, char_id, "stash", dump_inventory_data(stash_list)
            )
            lost_str = ", ".join(
                f"{name} ×{cnt}" if cnt > 1 else name
                for name, cnt in lost_counts.items()
            )
            crit_lbl = " (Крит. провал!)" if is_crit_fail else ""
            return (
                False,
                (
                    f"❌ Провал{crit_lbl} 🎲 1d20({d20}){int_mod:+d}={total} < СЛ {dc}\n"
                    f"Испорчено: {lost_str} (остальное сохранено)"
                ),
                updated,
            )

        effective_reqs = dict(reqs)
        saved_note = ""
        if is_crit_success and sum(effective_reqs.values()) > 1:
            save_mat = max(effective_reqs.keys(), key=lambda m: effective_reqs[m])
            if effective_reqs[save_mat] > 1:
                effective_reqs[save_mat] -= 1
            else:
                del effective_reqs[save_mat]
            saved_note = " ✨ Крит! −1 материал"

        consumed_counts = self._consume_stash_materials(stash_list, effective_reqs)
        if consumed_counts is None:
            return False, "Не удалось подобрать материалы в схроне.", char

        new_item = InventoryItem.from_dict(out_template.to_dict())
        self._merge_item(stash_list, new_item)
        updated = self.update_field(
            user_id, char_id, "stash", dump_inventory_data(stash_list)
        )
        spent_str = ", ".join(
            f"{name} ×{cnt}" if cnt > 1 else name
            for name, cnt in consumed_counts.items()
        )
        return (
            True,
            (
                f"🔨 Скрафчено: {new_item.name} → Схрон!{saved_note}\n"
                f"🎲 1d20({d20}){int_mod:+d}={total} ≥ СЛ {dc} | Потрачено: {spent_str}"
            ),
            updated,
        )

    def repair_armor_with_kit(
        self,
        user_id: int,
        char_id: int,
        eq_idx: int,
    ) -> tuple[bool, str, Character | None]:
        """Consume a 'Ремнабор' from equipment/backpack/stash to restore equipped armor/helmet durability."""
        char = self.get_character(user_id, char_id)
        if char is None:
            return False, "Персонаж не найден.", None
        eq_items = list(char.equipment_items)
        if not (0 <= eq_idx < len(eq_items)):
            return False, "Предмет не найден.", char
        target = eq_items[eq_idx]
        if target.max_durability <= 0:
            return False, "Этот предмет не имеет прочности (ПБ).", char
        if target.durability >= target.max_durability:
            return False, f"{target.name} уже в идеальном состоянии ({target.durability}/{target.max_durability}).", char

        kit_bucket: str | None = None
        kit_idx = -1
        for b in ("equipment", "backpack", "stash"):
            for i, it in enumerate(char.get_bucket_items(b)):
                if "ремнабор" in it.name.lower():
                    kit_bucket = b
                    kit_idx = i
                    break
            if kit_bucket is not None:
                break
        if kit_bucket is None or kit_idx < 0:
            return False, "Нужен «Ремнабор брони» (в снаряжении, рюкзаке или схроне).", char

        if kit_bucket == "equipment":
            kit_items = eq_items
        else:
            kit_items = list(char.get_bucket_items(kit_bucket))

        kit = kit_items[kit_idx]
        if kit.qty > 1:
            kit_items[kit_idx] = InventoryItem.from_dict({**kit.to_dict(), "qty": kit.qty - 1})
        else:
            kit_items.pop(kit_idx)
            if kit_bucket == "equipment" and kit_idx < eq_idx:
                eq_idx -= 1

        if kit_bucket != "equipment":
            self.update_field(
                user_id, char_id, self._bucket_column(kit_bucket), dump_inventory_data(kit_items)
            )

        repaired = InventoryItem.from_dict(
            {**target.to_dict(), "durability": target.max_durability}
        )
        eq_items[eq_idx] = repaired
        updated = self.update_field(
            user_id, char_id, "equipment", dump_inventory_data(eq_items)
        )
        return (
            True,
            f"🔧 {repaired.name} починен(а): ПБ {repaired.durability}/{repaired.max_durability} (потрачен ремнабор).",
            updated,
        )

    def salvage_stash_item(
        self,
        user_id: int,
        char_id: int,
        item_idx: int,
        salvage_all: bool = False,
    ) -> tuple[bool, str, Character | None]:
        """Disassemble a tagged stash item into clean material stacks."""
        char = self.get_character(user_id, char_id)
        if char is None:
            return False, "Персонаж не найден.", None
        stash_list = list(char.stash_items)
        if not (0 <= item_idx < len(stash_list)):
            return False, "Предмет не найден.", char
        it = stash_list[item_idx]
        if it.slot == "material":
            return False, "Это уже разобранный материал.", char
        units = get_item_material_units(it)
        if not units:
            return False, "У предмета нет тегов материалов для разборки.", char

        cnt = max(1, it.qty) if salvage_all else 1
        if not salvage_all and it.qty > 1:
            stash_list[item_idx] = InventoryItem.from_dict({**it.to_dict(), "qty": it.qty - 1})
        else:
            stash_list.pop(item_idx)

        gained: list[str] = []
        for mat, amt in units.items():
            total_amt = amt * cnt
            self._merge_item(
                stash_list,
                InventoryItem(
                    name=f"Материал: #{mat}",
                    qty=total_amt,
                    price=2,
                    slot="material",
                    tags=(mat,),
                ),
            )
            gained.append(f"#{mat} ×{total_amt}")

        updated = self.update_field(
            user_id, char_id, "stash", dump_inventory_data(stash_list)
        )
        return True, f"♻️ Разобрано ({it.name} ×{cnt}): " + ", ".join(gained), updated

    def salvage_all_junk_stash(
        self,
        user_id: int,
        char_id: int,
    ) -> tuple[bool, str, Character | None]:
        """Disassemble all tagged junk items (slot '' or 'misc', excluding repair kits) in stash."""
        char = self.get_character(user_id, char_id)
        if char is None:
            return False, "Персонаж не найден.", None
        stash_list = list(char.stash_items)
        kept: list[InventoryItem] = []
        gained_totals: dict[str, int] = {}
        salvaged_count = 0

        for it in stash_list:
            units = get_item_material_units(it)
            is_junk = it.slot in ("", "misc") and "ремнабор" not in it.name.lower()
            if is_junk and units:
                qty = max(1, it.qty)
                salvaged_count += qty
                for mat, amt in units.items():
                    gained_totals[mat] = gained_totals.get(mat, 0) + amt * qty
            else:
                kept.append(it)

        if not gained_totals:
            return False, "В схроне нет хлама с тегами для разборки.", char

        for mat, total_amt in gained_totals.items():
            self._merge_item(
                kept,
                InventoryItem(
                    name=f"Материал: #{mat}",
                    qty=total_amt,
                    price=2,
                    slot="material",
                    tags=(mat,),
                ),
            )

        updated = self.update_field(
            user_id, char_id, "stash", dump_inventory_data(kept)
        )
        gained_str = ", ".join(f"#{m} ×{c}" for m, c in sorted(gained_totals.items()))
        return True, f"♻️ Разобрано предметов: {salvaged_count} шт. → {gained_str}", updated

    def upgrade_stash_item(
        self,
        user_id: int,
        char_id: int,
        item_idx: int,
        upgrade_key: str,
        roll_d20: int | None = None,
    ) -> tuple[bool, str, Character | None]:
        """Apply a one-time upgrade to a weapon/armor/helmet in stash using stash materials (1d20 + INT >= 12)."""
        char = self.get_character(user_id, char_id)
        if char is None:
            return False, "Персонаж не найден.", None
        stash_list = list(char.stash_items)
        if not (0 <= item_idx < len(stash_list)):
            return False, "Предмет не найден.", char
        target = stash_list[item_idx]

        cat = (
            "weapon"
            if target.slot in ("weapon", "mag")
            else ("armor" if target.slot in ("armor", "helmet") else "")
        )
        if not cat:
            return False, "Улучшать можно только оружие, магазины, броню и шлемы.", char
        if target.slot == "mag" and upgrade_key != "up_mag":
            return False, "На магазин можно установить только расширение магазина.", char
        opt = next((o for o in UPGRADE_OPTIONS.get(cat, ()) if o[0] == upgrade_key), None)
        if opt is None:
            return False, "Неизвестное улучшение для этого предмета.", char
        _, up_label, reqs = opt

        if len(target.upgrades) >= UPGRADE_MAX_PER_ITEM:
            return False, f"На предмет можно установить не более {UPGRADE_MAX_PER_ITEM} разных улучшений.", char
        if upgrade_key in target.upgrades:
            return False, "Это улучшение уже установлено на данный предмет.", char
        if upgrade_key == "up_plates" and target.armor_kz >= INFANTRY_KZ_CAP:
            return False, f"Достигнут лимит КЗ пехотной брони (макс. КЗ {INFANTRY_KZ_CAP}).", char
        if upgrade_key in ("up_mag", "up_sight", "up_barrel") and target.slot == "weapon" and target.max_ammo <= 0:
            return False, "Это улучшение доступно только для огнестрельного оружия.", char

        # Do not consume the target item itself if it happens to have matching tags:
        # temporarily check available materials excluding target item!
        other_items = [it for i, it in enumerate(stash_list) if i != item_idx]
        avail: dict[str, int] = {}
        for it in other_items:
            q = max(1, it.qty)
            for mat, amt in get_item_material_units(it).items():
                avail[mat] = avail.get(mat, 0) + amt * q
        missing = [
            f"#{mat} (нужно {need}, есть {avail.get(mat, 0)})"
            for mat, need in reqs.items()
            if avail.get(mat, 0) < need
        ]
        if missing:
            return False, "Не хватает материалов в схроне: " + ", ".join(missing), char

        inj = get_injury_debuffs(char.injuries)
        int_mod = get_effective_intellect(char) + inj.craft_pen + get_implant_totals(char.implants)["craft"]
        dc = 12
        d20 = int(roll_d20) if roll_d20 is not None else _CHAR_RNG.randint(1, 20)
        total = d20 + int_mod
        is_crit_success = d20 == 20
        is_crit_fail = d20 == 1
        succeeded = is_crit_success or (not is_crit_fail and total >= dc)

        # Pop target temporarily, consume materials from remaining stash, then modify & re-insert target
        stash_list.pop(item_idx)
        if not succeeded:
            loss_reqs: dict[str, int] = {}
            if not is_crit_fail:
                first_mat = next(iter(reqs))
                loss_reqs[first_mat] = 1
            else:
                lose_n = max(1, sum(reqs.values()) // 2)
                remaining = dict(reqs)
                while lose_n > 0 and any(v > 0 for v in remaining.values()):
                    for mat in list(remaining.keys()):
                        if lose_n <= 0:
                            break
                        if remaining[mat] > 0:
                            loss_reqs[mat] = loss_reqs.get(mat, 0) + 1
                            remaining[mat] -= 1
                            lose_n -= 1
            lost_counts = self._consume_stash_materials(stash_list, loss_reqs)
            if lost_counts is None:
                return False, "Не удалось списать материалы.", char
            stash_list.insert(min(item_idx, len(stash_list)), target)
            updated = self.update_field(
                user_id, char_id, "stash", dump_inventory_data(stash_list)
            )
            lost_str = ", ".join(
                f"{name} ×{cnt}" if cnt > 1 else name for name, cnt in lost_counts.items()
            )
            crit_lbl = " (Крит. провал!)" if is_crit_fail else ""
            return (
                False,
                (
                    f"❌ Провал улучшения{crit_lbl} 🎲 1d20({d20}){int_mod:+d}={total} < СЛ {dc}\n"
                    f"Испорчено: {lost_str}"
                ),
                updated,
            )

        effective_reqs = dict(reqs)
        saved_note = ""
        if is_crit_success and sum(effective_reqs.values()) > 1:
            save_mat = max(effective_reqs.keys(), key=lambda m: effective_reqs[m])
            if effective_reqs[save_mat] > 1:
                effective_reqs[save_mat] -= 1
            else:
                del effective_reqs[save_mat]
            saved_note = " ✨ Крит! −1 материал"

        consumed = self._consume_stash_materials(stash_list, effective_reqs)
        if consumed is None:
            return False, "Не удалось списать материалы.", char

        d = target.to_dict()
        d["upgrades"] = list(target.upgrades) + [upgrade_key]
        if upgrade_key == "up_sight":
            cur_atk = _extract_simple_weapon_bonus(target.attack_expr) or 0
            new_atk = cur_atk + 1
            d["attack_expr"] = f"+{new_atk}" if new_atk >= 0 else str(new_atk)
        elif upgrade_key == "up_barrel":
            d["damage_expr"] = apply_damage_bonus(target.damage_expr or "1d6", 1)
        elif upgrade_key == "up_mag":
            bonus_ammo = max(3, target.max_ammo // 2)
            d["max_ammo"] = target.max_ammo + bonus_ammo
            d["ammo"] = min(d["max_ammo"], target.ammo)
        elif upgrade_key == "up_plates":
            new_kz = target.armor_kz + 1
            new_max_dur = target.max_durability + 4
            d["armor_kz"] = new_kz
            d["armor_def"] = f"КЗ {new_kz}"
            d["max_durability"] = new_max_dur
            d["durability"] = min(new_max_dur, target.durability + 4)
        elif upgrade_key == "up_lining":
            new_max_dur = target.max_durability + 5
            d["max_durability"] = new_max_dur
            d["durability"] = min(new_max_dur, target.durability + 5)

        upgraded_item = InventoryItem.from_dict(d)
        stash_list.insert(min(item_idx, len(stash_list)), upgraded_item)
        updated = self.update_field(
            user_id, char_id, "stash", dump_inventory_data(stash_list)
        )
        return True, f"🛠 Установлено: {up_label} на {upgraded_item.name}!{saved_note} (🎲 {total}≥{dc})", updated

    def spend_energy(self, user_id: int, char_id: int, amount: int) -> Character | None:
        """Deduct energy (clamped at 0) and return the updated character."""
        char = self.get_character(user_id, char_id)
        if char is None:
            return None
        new_e = max(0, char.energy - max(0, int(amount)))
        return self.update_field(user_id, char_id, "energy", new_e)

    def restore_full_energy(self, user_id: int, char_id: int) -> Character | None:
        """Restore character's energy to effective max_energy and clear temporary consumable effects."""
        char = self.get_character(user_id, char_id)
        if char is None:
            return None
        if char.active_effects:
            self.update_field(user_id, char_id, "active_effects_json", "[]")
        eff_max_e = get_effective_max_energy(char)
        return self.update_field(user_id, char_id, "energy", eff_max_e)

    def clear_active_effects(self, user_id: int, char_id: int) -> Character | None:
        """Clear all temporary consumable effects from the character."""
        return self.update_field(user_id, char_id, "active_effects_json", "[]")

    def apply_medical_item(
        self,
        user_id: int,
        char_id: int,
        bucket: str,
        item_idx: int,
    ) -> tuple[bool, str, Character | None]:
        """Use a medical item outside combat from backpack/stash to heal HP and cure/stabilize injuries."""
        char = self.get_character(user_id, char_id)
        if char is None:
            return False, "Персонаж не найден.", None
        items = list(char.get_bucket_items(bucket))
        if not (0 <= item_idx < len(items)):
            return False, "Предмет не найден.", char
        it = items[item_idx]
        low_tags = {t.strip().lstrip("#").lower() for t in it.tags}
        low_name = it.name.lower()
        is_med = it.slot in ("medkit", "stim") or (
            "медицина" in low_tags and not (low_tags & {"еда", "вода"})
        )
        if not is_med or "ремнабор" in low_name:
            return False, "Этот предмет нельзя применить как медицину.", char

        new_hp, new_inj, actual_heal, _, summary = resolve_medical_consumable(char, it)
        if actual_heal == 0 and new_inj == char.injuries:
            return False, f"HP ({char.hp}/{char.max_hp}) полное и подходящих травм нет.", char

        if it.qty > 1:
            items[item_idx] = InventoryItem.from_dict({**it.to_dict(), "qty": it.qty - 1})
        else:
            items.pop(item_idx)
        col = self._bucket_column(bucket)
        self.update_field(user_id, char_id, col, dump_inventory_data(items))
        if new_hp != char.hp:
            self.update_field(user_id, char_id, "hp", new_hp)
        updated = self.update_field(user_id, char_id, "injuries_json", dump_injuries(new_inj))
        return True, f"🩹 Применено «{it.name}»: {summary}", updated

    def heal_injury_at_surgeon(
        self, user_id: int, char_id: int, target: str
    ) -> tuple[bool, str, Character | None]:
        """Pay credits at the shop surgeon to fully cure one injury or all active injuries."""
        char = self.get_character(user_id, char_id)
        if char is None:
            return False, "Персонаж не найден.", None
        inj = parse_injuries(char.injuries)
        if not inj:
            return False, "У персонажа нет активных травм.", char
        cha = get_effective_charisma(char)
        if target == "all":
            raw_sum = sum(calc_injury_heal_price(int(v["sev"]), cha, len(char.implants)) for v in inj.values())
            cost = max(1, round(raw_sum * 0.85)) if len(inj) > 1 else raw_sum
            if char.credits < cost:
                return False, f"Недостаточно кредитов (нужно {cost} кр., есть {char.credits} кр.).", char
            self.update_field(user_id, char_id, "credits", char.credits - cost)
            updated = self.update_field(user_id, char_id, "injuries_json", "{}")
            return True, f"🏥 Все травмы ({len(inj)}) вылечены за {cost} кр.!", updated

        if target not in inj:
            return False, "Эта травма уже вылечена.", char
        cost = calc_injury_heal_price(int(inj[target]["sev"]), cha, len(char.implants))
        if char.credits < cost:
            return False, f"Недостаточно кредитов (нужно {cost} кр., есть {char.credits} кр.).", char
        del inj[target]
        self.update_field(user_id, char_id, "credits", char.credits - cost)
        updated = self.update_field(user_id, char_id, "injuries_json", dump_injuries(inj))
        _, icon, title, _, _ = INJURY_PARTS[target]
        return True, f"🏥 {icon} {title} полностью вылечено за {cost} кр.!", updated

    def consume_food_item(
        self,
        user_id: int,
        char_id: int,
        bucket: str,
        item_idx: int,
    ) -> tuple[bool, str, Character | None]:
        """Consume a food/water/consumable item outside combat to restore HP, energy, and apply effects."""
        char = self.get_character(user_id, char_id)
        if char is None:
            return False, "Персонаж не найден.", None
        items = list(char.get_bucket_items(bucket))
        if not (0 <= item_idx < len(items)):
            return False, "Предмет не найден.", char
        it = items[item_idx]
        low_tags = {t.strip().lstrip("#").lower() for t in it.tags}
        if not (low_tags & {"еда", "вода"}):
            return False, "Этот предмет нельзя съесть или выпить.", char

        eff_max_e = get_effective_max_energy(char)
        prof = match_consumable_profile(it.name)
        has_effect = prof is not None and bool(prof.effect_label)
        if not has_effect and char.hp >= char.max_hp and char.energy >= eff_max_e:
            return (
                False,
                f"Здоровье ({char.hp}/{char.max_hp}) и энергия ({char.energy}/{eff_max_e}) уже полные.",
                char,
            )

        low_name = it.name.lower()
        low_cond = it.condition.lower()
        if prof is not None:
            heal, en_gain = prof.heal, prof.energy
        elif "хлам" in low_cond or "просроч" in low_name or "несвеж" in low_name:
            heal, en_gain = 1, 2
        elif "еда" in low_tags and ("ирп" in low_name or "сухпа" in low_name or it.rarity in ("редкий", "эпический")):
            heal, en_gain = 4, 6
        elif "еда" in low_tags:
            heal, en_gain = 3, 4
        else:
            heal, en_gain = 2, 3

        inj = get_injury_debuffs(char.injuries)
        if inj.food_no_hp:
            heal = 0
        elif heal > 0 and inj.food_heal_pen > 0:
            heal = max(0, heal - inj.food_heal_pen)
        if en_gain > 0 and inj.food_energy_pen > 0:
            en_gain = max(1, en_gain - inj.food_energy_pen)

        if it.qty > 1:
            items[item_idx] = InventoryItem.from_dict({**it.to_dict(), "qty": it.qty - 1})
        else:
            items.pop(item_idx)
        col = self._bucket_column(bucket)
        self.update_field(user_id, char_id, col, dump_inventory_data(items))
        new_hp = min(char.max_hp, char.hp + heal)
        new_en = min(eff_max_e, char.energy + en_gain)
        if new_hp != char.hp:
            self.update_field(user_id, char_id, "hp", new_hp)
        updated = self.update_field(user_id, char_id, "energy", new_en)

        eff_note = ""
        if has_effect and prof is not None:
            new_eff = {
                "label": prof.effect_label,
                "source": it.name,
                "atk": prof.atk,
                "eva": prof.eva,
                "init": prof.init,
                "cha": prof.cha,
            }
            effects = [e for e in char.active_effects if e.get("label") != prof.effect_label]
            effects.append(new_eff)
            effects = effects[-2:]
            updated = self.update_field(
                user_id, char_id, "active_effects_json", json.dumps(effects, ensure_ascii=False)
            )
            eff_mods = format_effect_mods(new_eff)
            eff_note = f"{prof.effect_label}: {eff_mods}" if eff_mods else prof.effect_label

        gains: list[str] = []
        if new_hp > char.hp:
            gains.append(f"+{new_hp - char.hp} HP → {new_hp}/{char.max_hp}")
        if new_en > char.energy:
            gains.append(f"+{new_en - char.energy} ⚡ → {new_en}/{char.max_energy}")
        if eff_note:
            gains.append(eff_note)
        gain_str = ", ".join(gains) if gains else "без изменений"
        return True, f"🍽 Употреблено: {it.name} ({gain_str})", updated

    def increment_combat_stats(
        self,
        user_id: int,
        char_id: int,
        *,
        fights: int = 0,
        kills: int = 0,
        shots: int = 0,
        crits: int = 0,
        misfires: int = 0,
    ) -> Character | None:
        char = self.get_character(user_id, char_id)
        if char is None:
            return None
        cs = dict(char.combat_stats)
        for key, delta in (
            ("fights", fights),
            ("kills", kills),
            ("shots", shots),
            ("crits", crits),
            ("misfires", misfires),
        ):
            if delta:
                cs[key] = max(0, int(cs.get(key, 0)) + delta)
        return self.update_field(
            user_id, char_id, "combat_stats_json", json.dumps(cs, ensure_ascii=False)
        )

    def _charge_ship_cost(
        self, char: Character, credits_cost: int, mat_reqs: dict[str, int]
    ) -> tuple[bool, str]:
        """Check and deduct credits + stash materials for ship construction/upgrades."""
        if char.credits < credits_cost:
            return False, f"Недостаточно кредитов (нужно {credits_cost} кр., есть {char.credits} кр.)."
        avail = get_stash_materials(char)
        missing = [
            f"#{m} ({avail.get(m, 0)}/{need})"
            for m, need in mat_reqs.items()
            if avail.get(m, 0) < need
        ]
        if missing:
            return False, "Не хватает материалов в схроне: " + ", ".join(missing)
        stash_list = list(char.stash_items)
        if mat_reqs:
            consumed = self._consume_stash_materials(stash_list, mat_reqs)
            if consumed is None:
                return False, "Не удалось списать материалы из схрона."
            self.update_field(char.user_id, char.id, "stash", dump_inventory_data(stash_list))
        if credits_cost > 0:
            self.update_field(char.user_id, char.id, "credits", char.credits - credits_cost)
        return True, ""

    def upgrade_ship_hull(self, user_id: int, char_id: int) -> tuple[bool, str, Character | None]:
        char = self.get_character(user_id, char_id)
        if char is None or not char.has_ship:
            return False, "У персонажа нет доступа к кораблю.", char
        ship = parse_ship_data(char.ship_data)
        cur_lvl = int(ship["hull_level"])
        if cur_lvl >= 3:
            return False, "Корпус корвета уже максимального 3-го уровня!", char
        nxt_lvl = cur_lvl + 1
        cfg = SHIP_HULL_LEVELS[nxt_lvl]
        ok, err = self._charge_ship_cost(char, int(cfg["credits"]), dict(cfg["mats"]))  # type: ignore[arg-type]
        if not ok:
            return False, err, char
        ship["hull_level"] = nxt_lvl
        updated = self.update_field(user_id, char_id, "ship_json", json.dumps(ship, ensure_ascii=False))
        return True, f"🚀 Корпус улучшен до Ур. {nxt_lvl}! Открыт слот #{cfg['slots']}.", updated

    def build_ship_module(
        self, user_id: int, char_id: int, slot_idx: int, mod_key: str
    ) -> tuple[bool, str, Character | None]:
        char = self.get_character(user_id, char_id)
        if char is None or not char.has_ship:
            return False, "У персонажа нет доступа к кораблю.", char
        mod = _SHIP_MOD_MAP.get(mod_key)
        if mod is None:
            return False, "Неизвестный отсек.", char
        if mod_key == "bridge":
            return False, "Капитанский мостик всегда находится в первом (головном) отсеке.", char
        if mod_key in _SHIP_NON_BUILDABLE_MODS:
            return False, "Этот отсек нельзя построить вручную.", char
        if slot_idx == 0:
            return False, "Первый слот всегда занят капитанским мостиком.", char
        ship = parse_ship_data(char.ship_data)
        hull = int(ship["hull_level"])
        unlocked = int(SHIP_HULL_LEVELS[hull]["slots"])
        if not (0 <= slot_idx < unlocked):
            return False, f"Слот {slot_idx + 1} закрыт. Улучшите корпус корабля!", char
        slots = list(ship["slots"])  # type: ignore[arg-type]
        if slots[slot_idx] is not None:
            return False, "В этом слоте уже есть отсек. Сначала разберите или замените его.", char
        _, _, title, _, cred_cost, mat_reqs = mod
        ok, err = self._charge_ship_cost(char, cred_cost, mat_reqs)
        if not ok:
            return False, err, char
        slots[slot_idx] = {"key": mod_key, "level": 1}
        ship["slots"] = slots
        updated = self.update_field(user_id, char_id, "ship_json", json.dumps(ship, ensure_ascii=False))
        return True, f"🏗 В слоте #{slot_idx + 1} построен отсек: {title} (Ур. 1)!", updated

    def upgrade_ship_module(
        self, user_id: int, char_id: int, slot_idx: int
    ) -> tuple[bool, str, Character | None]:
        char = self.get_character(user_id, char_id)
        if char is None or not char.has_ship:
            return False, "У персонажа нет доступа к кораблю.", char
        ship = parse_ship_data(char.ship_data)
        hull = int(ship["hull_level"])
        slots = list(ship["slots"])  # type: ignore[arg-type]
        if not (0 <= slot_idx < len(slots)) or slots[slot_idx] is None:
            return False, "Слот пуст.", char
        cur_mod = dict(slots[slot_idx])  # type: ignore[arg-type]
        if cur_mod.get("broken"):
            return False, "Отсек не работает — сначала почините его!", char
        cur_lvl = int(cur_mod.get("level", 1))
        if cur_lvl >= 3:
            return False, "Отсек уже максимального 3-го уровня!", char
        nxt_lvl = cur_lvl + 1
        if nxt_lvl > hull:
            return False, f"Для Ур. {nxt_lvl} отсека сначала улучшите корпус корвета до Ур. {nxt_lvl}!", char
        mod = _SHIP_MOD_MAP[str(cur_mod["key"])]
        _, _, title, _, base_cred, base_mats = mod
        cred_cost = base_cred * nxt_lvl
        mat_reqs = {m: v + (nxt_lvl - 1) for m, v in base_mats.items()}
        ok, err = self._charge_ship_cost(char, cred_cost, mat_reqs)
        if not ok:
            return False, err, char
        slots[slot_idx] = {"key": str(cur_mod["key"]), "level": nxt_lvl}
        ship["slots"] = slots
        updated = self.update_field(user_id, char_id, "ship_json", json.dumps(ship, ensure_ascii=False))
        return True, f"⬆️ {title} улучшен до Ур. {nxt_lvl}!", updated

    def repair_ship_module(
        self, user_id: int, char_id: int, slot_idx: int
    ) -> tuple[bool, str, Character | None]:
        char = self.get_character(user_id, char_id)
        if char is None or not char.has_ship:
            return False, "У персонажа нет доступа к кораблю.", char
        ship = parse_ship_data(char.ship_data)
        slots = list(ship["slots"])  # type: ignore[arg-type]
        if not (0 <= slot_idx < len(slots)) or slots[slot_idx] is None:
            return False, "Слот пуст.", char
        cur_mod = dict(slots[slot_idx])  # type: ignore[arg-type]
        if not cur_mod.get("broken"):
            return False, "Этот отсек уже исправен.", char
        mod_key = str(cur_mod["key"])
        mod = _SHIP_MOD_MAP.get(mod_key)
        title = mod[2] if mod else mod_key
        mat_reqs = dict(mod[5]) if mod else {"транс_материя": 1}
        ok, err = self._charge_ship_cost(char, 0, mat_reqs)
        if not ok:
            return False, err, char
        cur_mod.pop("broken", None)
        slots[slot_idx] = cur_mod
        ship["slots"] = slots
        updated = self.update_field(user_id, char_id, "ship_json", json.dumps(ship, ensure_ascii=False))
        return True, f"🔧 Отсек «{title}» починен и теперь работает!", updated

    def remove_ship_module(
        self, user_id: int, char_id: int, slot_idx: int
    ) -> tuple[bool, str, Character | None]:
        char = self.get_character(user_id, char_id)
        if char is None or not char.has_ship:
            return False, "У персонажа нет доступа к кораблю.", char
        ship = parse_ship_data(char.ship_data)
        if slot_idx == 0:
            return False, "Капитанский мостик в головном отсеке нельзя разобрать.", char
        slots = list(ship["slots"])  # type: ignore[arg-type]
        if not (0 <= slot_idx < len(slots)) or slots[slot_idx] is None:
            return False, "В этом слоте и так пусто.", char
        old_key = str(slots[slot_idx]["key"])  # type: ignore[index]
        slots[slot_idx] = None
        ship["slots"] = slots
        stash_list = list(char.stash_items)
        self._merge_item(
            stash_list,
            InventoryItem(name="Материал: #металл", qty=1, price=2, slot="material", tags=("металл",)),
        )
        self.update_field(user_id, char_id, "stash", dump_inventory_data(stash_list))
        updated = self.update_field(user_id, char_id, "ship_json", json.dumps(ship, ensure_ascii=False))
        title = _SHIP_MOD_MAP.get(old_key, ("", "", "Отсек"))[2]
        return True, f"♻️ Отсек «{title}» разобран (в схрон возвращён #металл ×1).", updated

    def rename_ship(self, user_id: int, char_id: int, new_name: str) -> Character | None:
        char = self.get_character(user_id, char_id)
        if char is None or not char.has_ship:
            return None
        clean = new_name.strip()[:40]
        if not clean:
            return char
        ship = parse_ship_data(char.ship_data)
        ship["name"] = clean
        return self.update_field(user_id, char_id, "ship_json", json.dumps(ship, ensure_ascii=False))

    def repair_armor_in_ship_workshop(
        self, user_id: int, char_id: int
    ) -> tuple[bool, str, Character | None]:
        """Repair all damaged equipped armor/helmets using 1 #металл per item in Workshop Lv.2+."""
        char = self.get_character(user_id, char_id)
        if char is None or not char.has_ship:
            return False, "Нет доступа к кораблю.", char
        ship = parse_ship_data(char.ship_data)
        ws_lvl = max(
            (int(s.get("level", 1)) for s in ship["slots"] if isinstance(s, dict) and s.get("key") == "workshop"),  # type: ignore[union-attr]
            default=0,
        )
        if ws_lvl < 2:
            return False, "Нужна 🔧 Мастерская Ур. 2+ на корвете.", char
        eq_items = list(char.equipment_items)
        damaged_indices = [
            i for i, it in enumerate(eq_items) if it.max_durability > 0 and it.durability < it.max_durability
        ]
        if not damaged_indices:
            return False, "Вся надетая броня и шлемы в идеальном состоянии.", char
        avail = get_stash_materials(char)
        if avail.get("металл", 0) < 1:
            return False, "Нужен #металл ×1 в схроне для ремонта в Мастерской.", char
        stash_list = list(char.stash_items)
        repaired_names: list[str] = []
        for idx in damaged_indices:
            if not self._consume_stash_materials(stash_list, {"металл": 1}):
                break
            it = eq_items[idx]
            eq_items[idx] = InventoryItem.from_dict({**it.to_dict(), "durability": it.max_durability})
            repaired_names.append(it.name)
        if not repaired_names:
            return False, "Не удалось списать #металл из схрона.", char
        self.update_field(user_id, char_id, "stash", dump_inventory_data(stash_list))
        updated = self.update_field(user_id, char_id, "equipment", dump_inventory_data(eq_items))
        return True, f"🔧 Мастерская починила: {', '.join(repaired_names)} (-#металл ×{len(repaired_names)})!", updated

    def heal_in_ship_medbay(self, user_id: int, char_id: int) -> tuple[bool, str, Character | None]:
        char = self.get_character(user_id, char_id)
        if char is None or not char.has_ship:
            return False, "Нет доступа к кораблю.", char
        ship = parse_ship_data(char.ship_data)
        med_lvl = max(
            (int(s.get("level", 1)) for s in ship["slots"] if isinstance(s, dict) and s.get("key") == "medbay"),  # type: ignore[union-attr]
            default=0,
        )
        if med_lvl <= 0:
            return False, "На корвете не построен 🏥 Медблок.", char
        inj = parse_injuries(char.injuries)
        if char.hp >= char.max_hp and not inj:
            return False, f"Здоровье уже полное ({char.hp}/{char.max_hp}) и травм нет.", char
        heal = char.max_hp if med_lvl >= 3 else (12 if med_lvl == 2 else 6)
        new_hp = min(char.max_hp, char.hp + heal)
        if new_hp != char.hp:
            self.update_field(user_id, char_id, "hp", new_hp)

        cured_names: list[str] = []
        cost_notes: list[str] = []
        stash_list = list(char.stash_items)
        stash_changed = False
        cur_credits = char.credits
        if inj:
            # All levels cure light injuries free; Lv2+ cures heavy injuries for #медицина ×2 or 50% surgeon price
            for pk in list(inj.keys()):
                if int(inj[pk]["sev"]) <= 1:
                    _, ic, ttl, _, _ = INJURY_PARTS[pk]
                    cured_names.append(f"{ic} {ttl}")
                    del inj[pk]
            if med_lvl >= 2:
                heavy_keys = [pk for pk, v in inj.items() if int(v["sev"]) >= 2]
                if med_lvl == 2:
                    heavy_keys = heavy_keys[:1]
                for pk in heavy_keys:
                    if self._consume_stash_materials(stash_list, {"медицина": 2}):
                        stash_changed = True
                        cost_notes.append("-#медицина ×2")
                    else:
                        half_p = max(1, round(calc_implant_surgeon_price(SURGEON_HEAL_PRICES[2], get_effective_charisma(char), len(char.implants)) * 0.5))
                        if cur_credits < half_p:
                            cost_notes.append(f"пропущена тяжёлая травма (нужно #медицина ×2 или {half_p} кр.)")
                            continue
                        cur_credits -= half_p
                        cost_notes.append(f"-{half_p} кр.")
                    _, ic, ttl, _, _ = INJURY_PARTS[pk]
                    cured_names.append(f"{ic} {ttl}")
                    del inj[pk]

        if stash_changed:
            self.update_field(user_id, char_id, "stash", dump_inventory_data(stash_list))
        if cur_credits != char.credits:
            self.update_field(user_id, char_id, "credits", cur_credits)
        updated = self.update_field(user_id, char_id, "injuries_json", dump_injuries(inj))
        bits: list[str] = []
        if new_hp > char.hp:
            bits.append(f"+{new_hp - char.hp} HP → {new_hp}/{char.max_hp}")
        if cured_names:
            bits.append("вылечено: " + ", ".join(cured_names))
        if cost_notes:
            bits.append(", ".join(cost_notes))
        if not bits:
            return False, "🏥 Медблок Ур.1 не лечит тяжёлые травмы — улучшите до Ур.2+ или обратитесь к хирургу.", char
        return True, f"🏥 Медблок Ур.{med_lvl}: " + "; ".join(bits) + "!", updated

    @staticmethod
    def _validate_implant_install(char: Character, implant_key: str) -> str | None:
        """Return an error string if the implant cannot be installed on char, else None."""
        meta = IMPLANTS_CATALOG.get(implant_key)
        if meta is None:
            return "Неизвестный имплант."
        imp_name, zone_key, _, _, _ = meta
        cur_imp = list(char.implants)
        if implant_key in cur_imp:
            return f"Имплант «{imp_name}» уже установлен."
        for ek in cur_imp:
            if IMPLANTS_CATALOG[ek][1] == zone_key:
                return f"Зона «{IMPLANT_ZONES[zone_key]}» уже занята имплантом «{IMPLANTS_CATALOG[ek][0]}»."
        slot_lim = get_implant_slots_limit(char.stats.get("Телосложение", 0))
        if len(cur_imp) >= slot_lim:
            return f"Достигнут лимит Кибернагрузки ({len(cur_imp)}/{slot_lim} при текущем Телосложении)."
        return None

    def _apply_installed_implant(
        self,
        user_id: int,
        char: Character,
        implant_key: str,
    ) -> Character | None:
        """Persist a newly installed implant and apply its max HP bonus if any."""
        _, _, _, _, bonuses = IMPLANTS_CATALOG[implant_key]
        cur_imp = list(char.implants)
        cur_imp.append(implant_key)
        updated = self.update_field(
            user_id, char.id, "implants_json", json.dumps(cur_imp, ensure_ascii=False)
        )
        hp_bonus = int(bonuses.get("hp", 0))
        if hp_bonus > 0 and updated is not None:
            self.update_field(user_id, char.id, "max_hp", updated.max_hp + hp_bonus)
            updated = self.update_field(user_id, char.id, "hp", updated.hp + hp_bonus)
        return updated

    def install_implant(
        self,
        user_id: int,
        char_id: int,
        implant_key: str,
        *,
        use_medbay: bool = False,
        roll_d20: int | None = None,
    ) -> tuple[bool, str, Character | None]:
        """Install a cybernetic implant via Shop Surgeon or Corvette Medbay Lv.2+."""
        char = self.get_character(user_id, char_id)
        if char is None:
            return False, "Персонаж не найден.", None
        err = self._validate_implant_install(char, implant_key)
        if err is not None:
            return False, err, char
        imp_name, _, base_price, _, _ = IMPLANTS_CATALOG[implant_key]
        cur_imp = list(char.implants)

        cha = get_effective_charisma(char)
        full_price = calc_implant_surgeon_price(base_price, cha, len(cur_imp))
        if use_medbay:
            if not char.has_ship:
                return False, "Нет доступа к корвету.", char
            med_lvl = get_ship_medbay_level(char)
            if med_lvl < 2:
                return False, "Нужен 🏥 Медблок Ур. 2+ для установки имплантов.", char
            half_price = max(1, round(full_price * 0.5))
            stash_list = list(char.stash_items)
            used_mats = self._consume_stash_materials(stash_list, {"медицина": 2})
            if not used_mats and char.credits < half_price:
                return False, f"Нужно #медицина ×2 в схроне или {half_price} кр. (50% цены).", char
            d20 = int(roll_d20) if roll_d20 is not None else _CHAR_RNG.randint(1, 20)
            int_mod = get_effective_intellect(char)
            total = d20 + int_mod
            if d20 == 1 or (d20 != 20 and total < 12):
                if used_mats:
                    self.update_field(user_id, char_id, "stash", dump_inventory_data(stash_list))
                else:
                    self.update_field(user_id, char_id, "credits", char.credits - half_price)
                return False, f"❌ Провал установки 🎲 1d20({d20}){int_mod:+d}={total} < СЛ 12!", char
            if used_mats:
                self.update_field(user_id, char_id, "stash", dump_inventory_data(stash_list))
                pay_note = "-#медицина ×2"
            else:
                self.update_field(user_id, char_id, "credits", char.credits - half_price)
                pay_note = f"-{half_price} кр."
        else:
            if char.credits < full_price:
                return False, f"Недостаточно кредитов! Нужно {full_price} кр., у вас {char.credits} кр.", char
            self.update_field(user_id, char_id, "credits", char.credits - full_price)
            pay_note = f"-{full_price} кр."

        updated = self._apply_installed_implant(user_id, char, implant_key)
        return True, f"🧬 Имплант «{imp_name}» установлен ({pay_note})!", updated

    def install_crafted_implant(
        self,
        user_id: int,
        char_id: int,
        bucket: str,
        item_idx: int,
    ) -> tuple[bool, str, Character | None]:
        """Install a crafted implant item from stash or backpack using the ship's medbay."""
        char = self.get_character(user_id, char_id)
        if char is None:
            return False, "Персонаж не найден.", None
        if bucket not in ("stash", "backpack"):
            return False, "Установить имплант можно только из Схрона или Рюкзака.", char
        items = list(char.get_bucket_items(bucket))
        if not (0 <= item_idx < len(items)):
            return False, "Имплант не найден в инвентаре.", char
        it = items[item_idx]
        implant_key = get_implant_key_from_item(it)
        if implant_key is None:
            return False, "Этот предмет не является имплантом.", char
        if get_ship_medbay_level(char) < 1:
            return False, "Для установки импланта нужен 🏥 Медблок на корабле.", char
        err = self._validate_implant_install(char, implant_key)
        if err is not None:
            return False, err, char

        if it.qty > 1:
            items[item_idx] = InventoryItem.from_dict({**it.to_dict(), "qty": it.qty - 1})
        else:
            items.pop(item_idx)
        self.update_field(user_id, char_id, self._bucket_column(bucket), dump_inventory_data(items))
        updated = self._apply_installed_implant(user_id, char, implant_key)
        imp_name = IMPLANTS_CATALOG[implant_key][0]
        return True, f"🧬 Имплант «{imp_name}» установлен в 🏥 Медблоке!", updated

    def remove_implant(self, user_id: int, char_id: int, implant_key: str) -> tuple[bool, str, Character | None]:
        char = self.get_character(user_id, char_id)
        if char is None:
            return False, "Персонаж не найден.", None
        cur_imp = list(char.implants)
        if implant_key not in cur_imp:
            return False, "Этот имплант не установлен.", char
        cur_imp.remove(implant_key)
        meta = IMPLANTS_CATALOG[implant_key]
        updated = self.update_field(user_id, char_id, "implants_json", json.dumps(cur_imp, ensure_ascii=False))
        hp_bonus = int(meta[4].get("hp", 0))
        if hp_bonus > 0 and updated is not None:
            new_max = max(8, updated.max_hp - hp_bonus)
            self.update_field(user_id, char_id, "max_hp", new_max)
            updated = self.update_field(user_id, char_id, "hp", min(new_max, updated.hp))
        return True, f"🧬 Имплант «{meta[0]}» удалён.", updated

    def install_mech_module(self, user_id: int, char_id: int, mod_key: str) -> tuple[bool, str, Character | None]:
        char = self.get_character(user_id, char_id)
        if char is None:
            return False, "Персонаж не найден.", None
        meta = MECH_MODULES.get(mod_key)
        if meta is None:
            return False, "Неизвестный модуль меха.", char
        slot_key, title, _, base_price, _, _ = meta
        cha = min(SHOP_CHA_CAP, get_effective_charisma(char))
        cost = calc_shop_buy_price(base_price, cha)
        if char.credits < cost:
            return False, f"Недостаточно кредитов! Нужно {cost} кр., у вас {char.credits} кр.", char
        mech = parse_mech_data(char.mech_data)
        if slot_key != "chassis" and not mech.get("chassis"):
            return False, "Сначала установите Корпус (шасси) меха!", char
        if mech.get("chassis") == "ch_exo" and (slot_key in ("actuators", "weapons") or mod_key == "ms_seal"):
            return (
                False,
                "Экзо-рама МК-1 не поддерживает приводы, бортовое оружие и герметизацию (нужен скафандр «Бастион» или Лёгкий мех).",
                char,
            )
        mech[slot_key] = mod_key
        if mod_key == "ch_exo":
            mech["actuators"] = ""
            mech["weapons"] = ""
            if mech.get("systems") == "ms_seal":
                mech["systems"] = ""
        eff = get_mech_effective_stats(char, mech)
        if eff is not None:
            if slot_key == "chassis":
                mech["hp"] = eff["max_hp"]
                mech["pb"] = eff["max_pb"]
            else:
                mech["hp"] = min(int(eff["max_hp"]), int(mech["hp"]))
                mech["pb"] = min(int(eff["max_pb"]), int(mech["pb"]))
        self.update_field(user_id, char_id, "credits", char.credits - cost)
        updated = self.update_field(user_id, char_id, "mech_json", json.dumps(mech, ensure_ascii=False))
        return True, f"🤖 Установлен модуль «{title}» (-{cost} кр.)!", updated

    def repair_mech(self, user_id: int, char_id: int, use_workshop: bool = False) -> tuple[bool, str, Character | None]:
        char = self.get_character(user_id, char_id)
        if char is None:
            return False, "Персонаж не найден.", None
        eff = get_mech_effective_stats(char)
        if eff is None:
            return False, "У персонажа нет собранного меха.", char
        if int(eff["hp"]) >= int(eff["max_hp"]) and int(eff["pb"]) >= int(eff["max_pb"]):
            return False, "Мех уже в идеальном состоянии.", char
        if use_workshop:
            if not char.has_ship:
                return False, "Нет доступа к корвету.", char
            ship = parse_ship_data(char.ship_data)
            ws_lvl = max(
                (int(s.get("level", 1)) for s in ship["slots"] if isinstance(s, dict) and s.get("key") == "workshop"),  # type: ignore[union-attr]
                default=0,
            )
            if ws_lvl < 2:
                return False, "Нужна 🔧 Мастерская Ур. 2+ на корвете.", char
            reqs = {"металл": 2, "электроника": 1}
        else:
            reqs = {"металл": 3, "титан": 1, "электроника": 1}
        stash_list = list(char.stash_items)
        if not self._consume_stash_materials(stash_list, reqs):
            need_s = ", ".join(f"#{k} ×{v}" for k, v in reqs.items())
            return False, f"Не хватает материалов в схроне для ремонта меха: {need_s}.", char
        mech = parse_mech_data(char.mech_data)
        mech["hp"] = eff["max_hp"]
        mech["pb"] = eff["max_pb"]
        self.update_field(user_id, char_id, "stash", dump_inventory_data(stash_list))
        updated = self.update_field(user_id, char_id, "mech_json", json.dumps(mech, ensure_ascii=False))
        spent_s = ", ".join(f"#{k} ×{v}" for k, v in reqs.items())
        return True, f"🤖 Мех полностью отремонтирован ({spent_s})!", updated

    def set_mech_hp_pb(self, user_id: int, char_id: int, hp: int, pb: int) -> Character | None:
        char = self.get_character(user_id, char_id)
        if char is None:
            return None
        mech = parse_mech_data(char.mech_data)
        mech["hp"] = max(0, int(hp))
        mech["pb"] = max(0, int(pb))
        return self.update_field(user_id, char_id, "mech_json", json.dumps(mech, ensure_ascii=False))


TAKE_CB_PREFIX = "take:"


class LootDropStore:
    """SQLite persistence for claimable loot drops so each item can be taken only once."""

    def __init__(self, db_path: Path = DEFAULT_DB_PATH) -> None:
        self.db_path = db_path
        self._init_db()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.db_path, isolation_level=None)
        conn.row_factory = sqlite3.Row
        return conn

    def _init_db(self) -> None:
        with self._connect() as conn:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS loot_drops (
                    drop_id TEXT PRIMARY KEY,
                    header_html TEXT NOT NULL,
                    items_json TEXT NOT NULL,
                    created_at TEXT NOT NULL
                )
                """
            )

    def create_drop(self, header_html: str, items: list[dict[str, object]]) -> str:
        drop_id = uuid.uuid4().hex[:8]
        now = datetime.now(timezone.utc).isoformat(timespec="seconds")
        payload = []
        for it in items:
            entry = dict(it)
            entry["claimed_by_user_id"] = None
            entry["claimed_by_name"] = None
            payload.append(entry)

        with self._connect() as conn:
            conn.execute(
                "INSERT INTO loot_drops (drop_id, header_html, items_json, created_at) VALUES (?, ?, ?, ?)",
                (drop_id, header_html, json.dumps(payload, ensure_ascii=False), now),
            )
        return drop_id

    def get_drop(self, drop_id: str) -> tuple[str, list[dict[str, object]]] | None:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT header_html, items_json FROM loot_drops WHERE drop_id = ?",
                (drop_id,),
            ).fetchone()
            if not row:
                return None
            return row["header_html"], json.loads(row["items_json"])

    def claim_item(
        self, drop_id: str, item_idx: int, user_id: int, char_name: str
    ) -> tuple[bool, str, dict[str, object] | None, str | None, list[dict[str, object]] | None]:
        """Atomically claim an unclaimed loot item. Returns (ok, alert_msg, claimed_item, header_html, all_items)."""
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute(
                "SELECT header_html, items_json FROM loot_drops WHERE drop_id = ?",
                (drop_id,),
            ).fetchone()
            if not row:
                conn.execute("ROLLBACK")
                return False, "Этот лут больше недоступен.", None, None, None

            header_html = row["header_html"]
            items: list[dict[str, object]] = json.loads(row["items_json"])
            if not (0 <= item_idx < len(items)):
                conn.execute("ROLLBACK")
                return False, "Предмет не найден.", None, header_html, items

            target = items[item_idx]
            if target.get("claimed_by_user_id") is not None:
                owner = target.get("claimed_by_name") or "другой игрок"
                conn.execute("ROLLBACK")
                return False, f"Этот предмет уже забрал {owner}!", None, header_html, items

            target["claimed_by_user_id"] = user_id
            target["claimed_by_name"] = char_name
            conn.execute(
                "UPDATE loot_drops SET items_json = ? WHERE drop_id = ?",
                (json.dumps(items, ensure_ascii=False), drop_id),
            )
            conn.execute("COMMIT")
            return True, f"✅ «{target['name']}» добавлено в инвентарь ({char_name})!", target, header_html, items
        except Exception:
            conn.execute("ROLLBACK")
            raise
        finally:
            conn.close()


def material_yield_multiplier(rarity: str = "", price: int = 0) -> int:
    """Compute crafting material unit multiplier (X1..X5) from item rarity and price."""
    r = rarity.lower()
    if r == "trans_matter":
        return 1
    if r == "legendary":
        return 5 if price >= 1600 else 4
    if r == "epic":
        return 4 if price >= 500 else 3
    if r == "rare":
        return 3 if price >= 150 else 2
    if r == "common":
        return 2 if price >= 25 else 1
    if r == "junk":
        return 2 if price >= 6 else 1
    return 2 if price >= 25 else 1


def format_material_tags(
    tags: tuple[str, ...] | list[str],
    rarity: str = "",
    price: int = 0,
) -> str:
    """Format crafting material tags with unit multipliers like '#резинаX1, #металлX2'."""
    if not tags:
        return ""
    mult = material_yield_multiplier(rarity=rarity, price=price)
    parts: list[str] = []
    for raw_tag in tags:
        clean = str(raw_tag).strip().lstrip("#")
        if not clean:
            continue
        if re.search(r"X\d+$", clean):
            parts.append(f"#{clean}")
        else:
            parts.append(f"#{clean}X{mult}")
    return ", ".join(parts)


def render_loot_drop_message(
    drop_id: str, header_html: str, items: list[dict[str, object]]
) -> tuple[str, list[list[tuple[str, str]]]]:
    """Render claimable loot drop HTML and inline keyboard buttons."""
    lines = [header_html, ""]
    total_price = 0
    rows: list[list[tuple[str, str]]] = []
    current_row: list[tuple[str, str]] = []

    for idx, it in enumerate(items, start=1):
        name = str(it["name"])
        price = int(it.get("price", 0))
        rarity = str(it.get("rarity", ""))
        r_icon = str(it.get("rarity_icon", "🔹"))
        r_name = str(it.get("rarity_name", ""))
        cond = str(it.get("condition", ""))
        tags = it.get("tags") or []
        tags_str = format_material_tags(tags, rarity=rarity, price=price)
        claimed_by = it.get("claimed_by_name")
        total_price += price

        status_line = f"    ✅ <b>Забрал: {html.escape(str(claimed_by))}</b>" if claimed_by else ""
        line = (
            f"{idx}. {r_icon} <b>{html.escape(name)}</b> — 💰 <b>{price} кр.</b>\n"
            f"    <i>{html.escape(r_name)} • {html.escape(cond)}</i> | <code>{html.escape(tags_str)}</code>"
        )
        if status_line:
            line += f"\n{status_line}"
        lines.append(line)

        short_name = name if len(name) <= 22 else name[:20].rstrip() + "…"
        if claimed_by:
            btn_label = f"✅ {idx}. {short_name}"
        else:
            btn_label = f"📥 {idx}. {short_name}"
        current_row.append((btn_label, f"{TAKE_CB_PREFIX}{drop_id}:{idx - 1}"))
        if len(current_row) == 2:
            rows.append(current_row)
            current_row = []

    if current_row:
        rows.append(current_row)

    lines.extend(["", f"💰 <b>Общая стоимость находки: {total_price} кр.</b>"])
    return "\n".join(lines), rows


def _format_stat_mod(val: int) -> str:
    return f"+{val}" if val > 0 else str(val)


def format_character_html(char: Character, for_caption: bool = False) -> str:
    """Format a character sheet in Telegram HTML, respecting 1024-char photo caption limit."""
    meta_bits: list[str] = []
    if char.age:
        meta_bits.append(f"Возраст: <b>{html.escape(char.age)}</b>")
    if char.height:
        meta_bits.append(f"Рост: <b>{html.escape(char.height)}</b>")
    meta_line = " | ".join(meta_bits) if meta_bits else "Возраст/рост не указаны"

    stats_lines = [
        f"• {name}: <b>{_format_stat_mod(char.stats.get(name, 0))}</b>"
        for name in STAT_NAMES
    ]
    stats_block = "\n".join(stats_lines)

    eff_max_e = get_effective_max_energy(char)
    debuff_lbl, en_atk_pen, en_eva_pen, en_init_pen = get_energy_debuffs(min(char.energy, eff_max_e), eff_max_e)
    eff_atk, eff_eva, eff_init, eff_cha = get_active_effects_totals(char)
    evasion = get_effective_evasion(char)
    inj_debuffs = get_injury_debuffs(char.injuries)
    equip_bits: list[str] = []
    best_armor = max(
        (it for it in char.equipment_items if it.slot == "armor" or (it.slot != "helmet" and it.armor_kz > 0)),
        key=lambda x: effective_armor_kz(x.armor_kz, x.durability, x.max_durability),
        default=None,
    )
    if best_armor is not None:
        eff_a = effective_armor_kz(best_armor.armor_kz, best_armor.durability, best_armor.max_durability)
        dur_a = f" ({best_armor.durability}/{best_armor.max_durability})" if best_armor.max_durability > 0 else ""
        equip_bits.append(f"🛡 КЗ {eff_a}{dur_a}")
    best_helmet = max(
        (it for it in char.equipment_items if it.slot == "helmet"),
        key=lambda x: effective_armor_kz(x.armor_kz, x.durability, x.max_durability),
        default=None,
    )
    if best_helmet is not None:
        eff_h = effective_armor_kz(best_helmet.armor_kz, best_helmet.durability, best_helmet.max_durability)
        dur_h = f" ({best_helmet.durability}/{best_helmet.max_durability})" if best_helmet.max_durability > 0 else ""
        equip_bits.append(f"🪖 КЗ {eff_h}{dur_h}")
    first_wpn = next((it for it in char.equipment_items if it.slot == "weapon"), None)
    if first_wpn is not None:
        cal_s = f" [{first_wpn.ammo_type}]" if first_wpn.ammo_type else ""
        ammo_s = f" {first_wpn.ammo}/{first_wpn.max_ammo}" if first_wpn.max_ammo > 0 else ""
        equip_bits.append(f"🔫 {html.escape(first_wpn.name)}{cal_s}{ammo_s}")

    en_cap_note = f" (кап {eff_max_e})" if eff_max_e < char.max_energy else ""
    base_lines = [
        f"🪪 <b>{html.escape(char.name)}</b>",
        meta_line,
        f"❤️ ХП: <b>{char.hp}/{char.max_hp}</b> | ⚡ Энергия: <b>{char.energy}/{eff_max_e}</b>{en_cap_note} | 🎯 Укл: <b>{evasion}</b> | 💰 <b>{char.credits} кр.</b>",
    ]
    if debuff_lbl:
        base_lines.append(
            f"🥴 <b>{debuff_lbl}</b>: {en_atk_pen} атк, {en_eva_pen} укл, {en_init_pen} иниц."
        )
    if char.injuries:
        if for_caption:
            base_lines.append(f"🩺 <b>Травмы:</b> {html.escape(format_injuries_compact(char.injuries))}")
        else:
            base_lines.append("🩺 <b>Травмы:</b>")
            base_lines.extend(format_injuries_detailed(char.injuries))
        if inj_debuffs.critical_overload:
            base_lines.append("⚠️ <i>Критическое состояние: 3+ нестабилизированных тяжёлых травмы!</i>")
    if char.active_effects:
        eff_parts = [
            f"{html.escape(str(e.get('label', '')))} ({format_effect_mods(e)})"
            for e in char.active_effects
        ]
        base_lines.append("🧪 <b>Эффекты:</b> " + " | ".join(eff_parts))
    if equip_bits:
        base_lines.append("⚔️ " + " | ".join(equip_bits))
    cs = char.combat_stats
    if any(cs.get(k, 0) > 0 for k in ("fights", "kills", "shots", "crits", "misfires")):
        base_lines.append(
            f"🏆 Боёв: <b>{cs.get('fights', 0)}</b> | 💀 Убито: <b>{cs.get('kills', 0)}</b> | "
            f"🎯 Выстр/Крит/Осеч: <b>{cs.get('shots', 0)}/{cs.get('crits', 0)}/{cs.get('misfires', 0)}</b>"
        )
    base_lines.extend(
        [
            "",
            "📊 <b>Характеристики:</b>",
            stats_block,
        ]
    )
    base_text = "\n".join(base_lines)

    extra_blocks: list[str] = []
    if char.summary:
        extra_blocks.append(
            f"<blockquote expandable>📝 <b>Сводка:</b>\n{html.escape(char.summary)}</blockquote>"
        )
    if char.inventory:
        extra_blocks.append(
            f"<blockquote expandable>🎒 <b>Инвентарь:</b>\n{html.escape(char.inventory)}</blockquote>"
        )

    full_text = base_text if not extra_blocks else base_text + "\n\n" + "\n".join(extra_blocks)
    if not for_caption or len(full_text) <= CAPTION_MAX_LEN:
        return full_text

    # Trim summary/inventory to safely fit within Telegram's 1024-char caption limit
    trimmed_blocks: list[str] = []
    remaining = CAPTION_MAX_LEN - len(base_text) - 20
    if char.summary and remaining > 80:
        max_sum = min(len(char.summary), remaining - 60)
        snippet = char.summary[:max_sum].rstrip() + ("…" if max_sum < len(char.summary) else "")
        block = f"<blockquote expandable>📝 <b>Сводка:</b>\n{html.escape(snippet)}</blockquote>"
        trimmed_blocks.append(block)
        remaining -= len(block) + 2
    if char.inventory and remaining > 80:
        max_inv = min(len(char.inventory), remaining - 60)
        snippet = char.inventory[:max_inv].rstrip() + ("…" if max_inv < len(char.inventory) else "")
        block = f"<blockquote expandable>🎒 <b>Инвентарь:</b>\n{html.escape(snippet)}</blockquote>"
        trimmed_blocks.append(block)

    if not trimmed_blocks:
        return base_text[:CAPTION_MAX_LEN]
    candidate = base_text + "\n\n" + "\n".join(trimmed_blocks)
    return candidate if len(candidate) <= CAPTION_MAX_LEN else base_text[:CAPTION_MAX_LEN]


STAT_ALIASES: dict[str, str] = {
    "сила": "Сила",
    "сил": "Сила",
    "str": "Сила",
    "реакция": "Реакция",
    "реак": "Реакция",
    "ловкость": "Реакция",
    "лов": "Реакция",
    "rea": "Реакция",
    "dex": "Реакция",
    "интеллект": "Интеллект",
    "инт": "Интеллект",
    "int": "Интеллект",
    "харизма": "Харизма",
    "хар": "Харизма",
    "cha": "Харизма",
    "телосложение": "Телосложение",
    "тел": "Телосложение",
    "выносливость": "Телосложение",
    "вын": "Телосложение",
    "con": "Телосложение",
}


def resolve_stat_name(token: str) -> str | None:
    """Resolve a stat name or short alias (case-insensitive)."""
    return STAT_ALIASES.get(token.strip().lower())


def parse_stat_check_query(raw: str) -> tuple[str | None, int, str]:
    """Parse '[stat] [+/-extra_mod] [comment...]' into (stat_name_or_None, extra_mod, comment)."""
    tokens = raw.strip().split()
    if not tokens:
        return None, 0, ""

    idx = 0
    stat_name = resolve_stat_name(tokens[0])
    if stat_name is not None:
        idx = 1

    extra_mod = 0
    if idx < len(tokens) and _INT_TOKEN_RE.match(tokens[idx]) and tokens[idx][0] in "+-":
        extra_mod = int(tokens[idx])
        idx += 1

    comment = " ".join(tokens[idx:])
    return stat_name, extra_mod, comment


def format_stat_check_html(
    char: Character,
    stat_name: str,
    extra_mod: int = 0,
    advantage: bool | None = None,
    comment: str = "",
    rng: random.Random | None = None,
) -> str:
    """Roll 1d20 (or 2d20kh1/kl1) + stat modifier (+ optional extra_mod) for a character."""
    if stat_name not in STAT_NAMES:
        raise CharacterError(f"Неизвестная характеристика: {stat_name}")
    inj = get_injury_debuffs(char.injuries)
    inj_mod = {
        "Телосложение": inj.con_save_pen,
        "Сила": inj.str_save_pen,
        "Интеллект": inj.int_pen,
        "Харизма": inj.cha_pen,
    }.get(stat_name, 0)
    mod = char.stats.get(stat_name, 0) + inj_mod
    generator = rng if rng is not None else _CHAR_RNG

    if advantage is None:
        kept = generator.randint(1, 20)
        dice_str = f"[{kept}]"
        adv_label = ""
    else:
        r1 = generator.randint(1, 20)
        r2 = generator.randint(1, 20)
        if advantage:
            kept = max(r1, r2)
            dice_str = f"[<b>{kept}</b>, <s>{min(r1, r2)}</s>]"
            adv_label = " (преимущество)"
        else:
            kept = min(r1, r2)
            dice_str = f"[<b>{kept}</b>, <s>{max(r1, r2)}</s>]"
            adv_label = " (помеха)"

    total = kept + mod + extra_mod
    mod_str = f" + {mod}" if mod > 0 else (f" - {abs(mod)}" if mod < 0 else "")
    extra_str = (
        f" + {extra_mod}" if extra_mod > 0 else (f" - {abs(extra_mod)}" if extra_mod < 0 else "")
    )
    crit_note = ""
    if kept == 20:
        crit_note = " 🎯 <b>Крит!</b>"
    elif kept == 1:
        crit_note = " 💀 <b>Провал!</b>"

    header = f"🎲 Проверка <b>{html.escape(stat_name)}{adv_label}</b> — 🪪 <b>{html.escape(char.name)}</b>"
    if comment:
        header += f" — <i>{html.escape(comment)}</i>"

    return (
        f"{header}\n"
        f"Бросок: {dice_str}{mod_str}{extra_str}\n"
        f"Итог: <b>{total}</b>{crit_note}"
    )


def normalize_attack_expr(raw: str) -> str:
    """Normalize weapon accuracy bonus ('+2', '-1', '0', or '1d20+2' -> '+2'/'0'/'-1', or custom dice)."""
    text = raw.strip()
    if not text:
        return "0"
    if _INT_TOKEN_RE.match(text):
        val = int(text)
        return f"+{val}" if val > 0 else str(val)
    try:
        parsed = parse_dice_expression(text)
    except DiceParseError as exc:
        raise CharacterError(f"Неверная формула: {exc}") from exc
    # If user typed '1d20+2', '1d20-1', or '1d20', store canonical weapon bonus '+2' / '-1' / '0'
    if re.fullmatch(r"1d20([+-]\d+)?", parsed.normalized_expr):
        mod_part = parsed.normalized_expr[4:]
        val = int(mod_part) if mod_part else 0
        return f"+{val}" if val > 0 else str(val)
    return parsed.normalized_expr


def format_weapon_accuracy_display(attack_expr: str, reaction: int | None = None) -> str:
    """Return human-readable accuracy bonus + optional combined 1d20+total with Reaction."""
    expr = attack_expr.strip() or "0"
    if _INT_TOKEN_RE.match(expr):
        w_bonus = int(expr)
        w_str = f"+{w_bonus}" if w_bonus > 0 else str(w_bonus)
        if reaction is None:
            return w_str
        tot = reaction + w_bonus
        tot_s = f"1d20+{tot}" if tot > 0 else (f"1d20{tot}" if tot < 0 else "1d20")
        return f"{w_str} → <code>{tot_s}</code>"
    if re.fullmatch(r"1d20([+-]\d+)?", expr):
        mod_part = expr[4:]
        w_bonus = int(mod_part) if mod_part else 0
        w_str = f"+{w_bonus}" if w_bonus > 0 else str(w_bonus)
        if reaction is None:
            return w_str
        tot = reaction + w_bonus
        tot_s = f"1d20+{tot}" if tot > 0 else (f"1d20{tot}" if tot < 0 else "1d20")
        return f"{w_str} → <code>{tot_s}</code>"
    return html.escape(expr)


def _extract_simple_weapon_bonus(attack_expr: str) -> int | None:
    expr = attack_expr.strip() or "0"
    if _INT_TOKEN_RE.match(expr):
        return int(expr)
    if re.fullmatch(r"1d20([+-]\d+)?", expr):
        mod_part = expr[4:]
        return int(mod_part) if mod_part else 0
    return None


def _roll_weapon_attack(
    weapon: InventoryItem,
    char: Character,
    rng: random.Random | None = None,
) -> tuple[str, str]:
    """Roll 1d20 + Reaction + weapon accuracy bonus. Returns (combined_formula, formatted_html)."""
    reaction = char.stats.get("Реакция", 0)
    simple_bonus = _extract_simple_weapon_bonus(weapon.attack_expr)

    if simple_bonus is not None:
        generator = rng if rng is not None else _CHAR_RNG
        roll = generator.randint(1, 20)
        total_mod = reaction + simple_bonus
        total = roll + total_mod
        formula = (
            f"1d20+{total_mod}"
            if total_mod > 0
            else (f"1d20{total_mod}" if total_mod < 0 else "1d20")
        )
        r_str = (
            f" + {reaction} (Реакция)"
            if reaction > 0
            else (f" - {abs(reaction)} (Реакция)" if reaction < 0 else "")
        )
        w_str = (
            f" + {simple_bonus} (оружие)"
            if simple_bonus > 0
            else (f" - {abs(simple_bonus)} (оружие)" if simple_bonus < 0 else "")
        )
        crit_note = ""
        if roll == 20:
            crit_note = " 🎯 <b>Крит!</b>"
        elif roll == 1:
            crit_note = " 💀 <b>Провал!</b>"

        html_msg = (
            f"🎯 Атака <b>{html.escape(weapon.name)}</b> (🪪 {html.escape(char.name)})\n"
            f"🎲 <b>{formula}</b>\n"
            f"Бросок: [{roll}]{r_str}{w_str}\n"
            f"Итог: <b>{total}</b>{crit_note}"
        )
        return formula, html_msg

    # Fallback for custom multi-dice weapon expression
    expr_with_react = (
        f"{weapon.attack_expr}+{reaction}"
        if reaction > 0
        else (f"{weapon.attack_expr}{reaction}" if reaction < 0 else weapon.attack_expr)
    )
    res = roll_expression(expr_with_react, rng=rng)
    html_msg = (
        f"🎯 Атака <b>{html.escape(weapon.name)}</b> (🪪 {html.escape(char.name)})\n"
        + format_roll_html(res)
    )
    return res.expression.normalized_expr, html_msg


def normalize_damage_expr(raw: str) -> str:
    """Validate and normalize a damage dice formula like '1d8+3'."""
    text = raw.strip()
    if not text:
        return ""
    try:
        parsed = parse_dice_expression(text)
    except DiceParseError as exc:
        raise CharacterError(f"Неверная формула урона: {exc}") from exc
    return parsed.normalized_expr


def _format_single_item_line(
    idx: int, it: InventoryItem, reaction: int | None = None
) -> tuple[str, int]:
    qty_s = f" ×<b>{it.qty}</b>" if it.qty > 1 else ""
    item_val = it.price * it.qty
    price_s = f" — 💰 {item_val} кр." if it.price > 0 else ""

    details: list[str] = []
    if it.slot == "weapon":
        w_parts: list[str] = []
        if it.attack_expr:
            w_parts.append(f"🎯 Точность: {format_weapon_accuracy_display(it.attack_expr, reaction)}")
        if it.damage_expr:
            w_parts.append(f"💥 Урон: <code>{html.escape(it.damage_expr)}</code>")
        if it.max_ammo > 0:
            modes_s: list[str] = []
            if it.allow_single:
                modes_s.append("один. -1")
            if it.allow_burst:
                modes_s.append(f"очер. -{it.burst_cost}")
            if it.allow_auto:
                modes_s.append(f"авто -{it.auto_cost}")
            modes_lbl = f" ({', '.join(modes_s)})" if modes_s else ""
            cal_lbl = f"[{html.escape(it.ammo_type)}] " if it.ammo_type else ""
            w_parts.append(f"🔫 {cal_lbl}<b>{it.ammo}/{it.max_ammo}</b>{modes_lbl}")
        if w_parts:
            details.append(" | ".join(w_parts))
    elif it.slot == "mag" or (it.max_ammo > 0 and it.slot != "weapon"):
        cal_lbl = f"[{html.escape(it.ammo_type)}] " if it.ammo_type else ""
        details.append(f"🔫 Магазин {cal_lbl}<b>{it.ammo}/{it.max_ammo}</b> патр.")
    elif it.rig_slots > 0:
        slot_summaries: list[str] = []
        for s_i in range(it.rig_slots):
            raw_s = it.rig_items[s_i] if s_i < len(it.rig_items) else None
            if raw_s is None:
                slot_summaries.append(f"[{s_i + 1}: пусто]")
            else:
                s_item = InventoryItem.from_dict(raw_s)
                if s_item.max_ammo > 0:
                    slot_summaries.append(f"[{s_i + 1}: {html.escape(s_item.name)} {s_item.ammo}/{s_item.max_ammo}]")
                else:
                    slot_summaries.append(f"[{s_i + 1}: {html.escape(s_item.name)}]")
        if it.armor_def:
            details.append(f"🛡 Защита: <i>{html.escape(it.armor_def)}</i>")
        details.append(f"🦺 Слоты ({it.rig_slots}): " + " ".join(slot_summaries))
    elif it.armor_def or it.armor_kz > 0:
        eff_kz = effective_armor_kz(it.armor_kz, it.durability, it.max_durability)
        if it.max_durability > 0:
            if it.durability <= 0:
                dur_status = "💥 Сломана"
            elif it.durability * 2 <= it.max_durability:
                dur_status = f"⚠️ Повреждена (КЗ {eff_kz})"
            else:
                dur_status = f"КЗ {eff_kz}"
            details.append(
                f"🛡 Защита: <b>{dur_status}</b> • ПБ <b>{it.durability}/{it.max_durability}</b>"
                + (
                    f" <i>({html.escape(it.armor_def)})</i>"
                    if it.armor_def and not it.armor_def.strip().isdigit()
                    else ""
                )
            )
        else:
            details.append(f"🛡 Защита: <i>{html.escape(it.armor_def)}</i>")

    if it.upgrades:
        up_short = [
            next(
                (o[1].split("(")[0].strip() for opts in UPGRADE_OPTIONS.values() for o in opts if o[0] == uk),
                uk,
            )
            for uk in it.upgrades
        ]
        details.append(f"🛠 <i>{html.escape(', '.join(up_short))}</i>")
    tags_str = format_material_tags(it.tags, rarity=it.rarity, price=it.price)
    meta_parts = [p for p in (it.condition, it.note) if p]
    sub_parts: list[str] = []
    if meta_parts:
        sub_parts.append(f"<i>{html.escape(' • '.join(meta_parts))}</i>")
    if tags_str:
        sub_parts.append(f"<code>{html.escape(tags_str)}</code>")
    if sub_parts:
        details.append(" | ".join(sub_parts))

    sub_s = "".join(f"\n    {d}" for d in details)
    return f"{idx}. <b>{html.escape(it.name)}</b>{qty_s}{price_s}{sub_s}", item_val


def format_inventory_html(
    char: Character,
    bucket: str = "backpack",
    page: int | None = None,
    per_page: int = 8,
) -> str:
    """Format a character's credits and selected container (backpack/stash/equipment) in Telegram HTML."""
    b_icon, b_title, _ = BUCKET_META.get(bucket, BUCKET_META["backpack"])
    items = char.get_bucket_items(bucket)
    limit_hdr = f" ({len(items)}/{get_backpack_soft_limit(char)})" if bucket == "backpack" else ""
    lines = [
        f"{b_icon} <b>{b_title}{limit_hdr} — 🪪 {html.escape(char.name)}</b>",
        f"💰 Кредиты: <b>{char.credits} кр.</b>",
    ]
    if bucket == "backpack" and len(items) >= get_backpack_soft_limit(char):
        lines.append("⚠️ <i>Рюкзак заполнен! Переложите лишнее в 📦 Схрон.</i>")
    lines.append("")
    if not items:
        lines.append(f"<i>{b_title} пуст.</i>")
        return "\n".join(lines)

    total_val = 0
    reaction = char.stats.get("Реакция", 0)
    if page is not None and len(items) > per_page:
        total_pages = max(1, (len(items) + per_page - 1) // per_page)
        safe_page = max(0, min(page, total_pages - 1))
        start_i = safe_page * per_page
        end_i = start_i + per_page
        total_val = sum(max(0, it.price) * max(1, it.qty) for it in items)
        lines.append(f"<i>Страница {safe_page + 1}/{total_pages} (всего позиций: {len(items)})</i>")
        for idx, it in enumerate(items[start_i:end_i], start=start_i + 1):
            line, _ = _format_single_item_line(idx, it, reaction=reaction)
            lines.append(line)
    elif bucket == "equipment":
        slot_groups = (
            ("weapon", "🔫 <b>Оружие:</b>"),
            ("armor", "🛡 <b>Бронежилет:</b>"),
            ("helmet", "🪖 <b>Шлем:</b>"),
            ("clothing", "🧥 <b>Одежда:</b>"),
            ("", "📦 <b>Прочее:</b>"),
        )
        seen_indices: set[int] = set()
        for slot_key, group_hdr in slot_groups:
            group_entries = [
                (idx + 1, it) for idx, it in enumerate(items) if it.slot == slot_key
            ]
            if not group_entries:
                continue
            lines.append(group_hdr)
            for idx, it in group_entries:
                seen_indices.add(idx - 1)
                line, val = _format_single_item_line(idx, it, reaction=reaction)
                total_val += val
                lines.append(line)
            lines.append("")
        other_entries = [(idx + 1, it) for idx, it in enumerate(items) if idx not in seen_indices]
        if other_entries:
            lines.append("📦 <b>Расходники и прочее:</b>")
            for idx, it in other_entries:
                line, val = _format_single_item_line(idx, it, reaction=reaction)
                total_val += val
                lines.append(line)
            lines.append("")
        if lines[-1] == "":
            lines.pop()
    else:
        shown_count = 0
        for idx, it in enumerate(items, start=1):
            line, val = _format_single_item_line(idx, it, reaction=reaction)
            total_val += val
            cand = "\n".join([*lines, line])
            if len(cand) > 3750:
                rem = len(items) - shown_count
                lines.append(f"<i>… и ещё {rem} поз. (откройте инвентарь постранично)</i>")
                break
            lines.append(line)
            shown_count += 1

    if total_val > 0:
        lines.extend(["", f"📦 Оценка ({b_title.lower()}): <b>{total_val} кр.</b>"])
    return "\n".join(lines)[:4090]


WPN_SHOT_CB_PREFIX = "wshot:"
WPN_DMG_CB_PREFIX = "wdmg:"
WPN_RELOAD_CB_PREFIX = "wreload:"


class AttackStore:
    """SQLite persistence for inline/chat weapon attack logs edited in-place by the owner."""

    def __init__(self, db_path: Path = DEFAULT_DB_PATH) -> None:
        self.db_path = db_path
        self._init_db()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(self.db_path, isolation_level=None)
        conn.row_factory = sqlite3.Row
        return conn

    def _init_db(self) -> None:
        with self._connect() as conn:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS attack_logs (
                    attack_id TEXT PRIMARY KEY,
                    owner_user_id INTEGER NOT NULL,
                    char_id INTEGER NOT NULL,
                    item_idx INTEGER NOT NULL,
                    weapon_name TEXT NOT NULL,
                    base_html TEXT NOT NULL,
                    ammo_cur INTEGER NOT NULL,
                    ammo_max INTEGER NOT NULL,
                    burst_cost INTEGER NOT NULL,
                    auto_cost INTEGER NOT NULL DEFAULT 10,
                    allow_single INTEGER NOT NULL DEFAULT 1,
                    allow_burst INTEGER NOT NULL DEFAULT 1,
                    allow_auto INTEGER NOT NULL DEFAULT 1,
                    damage_expr TEXT NOT NULL,
                    events_json TEXT NOT NULL,
                    created_at TEXT NOT NULL
                )
                """
            )
            cols = {
                row["name"]
                for row in conn.execute("PRAGMA table_info(attack_logs)").fetchall()
            }
            if "auto_cost" not in cols:
                conn.execute(
                    "ALTER TABLE attack_logs ADD COLUMN auto_cost INTEGER NOT NULL DEFAULT 10"
                )
            for col_name in ("allow_single", "allow_burst", "allow_auto"):
                if col_name not in cols:
                    conn.execute(
                        f"ALTER TABLE attack_logs ADD COLUMN {col_name} INTEGER NOT NULL DEFAULT 1"
                    )

    def create_attack(
        self,
        *,
        owner_user_id: int,
        char_id: int,
        item_idx: int,
        weapon_name: str,
        base_html: str,
        ammo_cur: int,
        ammo_max: int,
        burst_cost: int,
        auto_cost: int = 10,
        allow_single: bool = True,
        allow_burst: bool = True,
        allow_auto: bool = True,
        damage_expr: str,
    ) -> str:
        attack_id = uuid.uuid4().hex[:8]
        now = datetime.now(timezone.utc).isoformat(timespec="seconds")
        with self._connect() as conn:
            conn.execute(
                """
                INSERT INTO attack_logs (
                    attack_id, owner_user_id, char_id, item_idx, weapon_name,
                    base_html, ammo_cur, ammo_max, burst_cost, auto_cost,
                    allow_single, allow_burst, allow_auto, damage_expr,
                    events_json, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, '[]', ?)
                """,
                (
                    attack_id,
                    owner_user_id,
                    char_id,
                    item_idx,
                    weapon_name,
                    base_html,
                    ammo_cur,
                    ammo_max,
                    burst_cost,
                    auto_cost,
                    1 if allow_single else 0,
                    1 if allow_burst else 0,
                    1 if allow_auto else 0,
                    damage_expr,
                    now,
                ),
            )
        return attack_id

    @staticmethod
    def render_message(row: sqlite3.Row | dict[str, object]) -> tuple[str, list[list[tuple[str, str]]] | None]:
        attack_id = str(row["attack_id"])
        base_html = str(row["base_html"])
        ammo_cur = int(row["ammo_cur"])
        ammo_max = int(row["ammo_max"])
        burst_cost = int(row["burst_cost"])
        keys = row.keys()  # type: ignore[union-attr]
        auto_cost = int(row["auto_cost"]) if "auto_cost" in keys else 10
        allow_single = bool(row["allow_single"]) if "allow_single" in keys else True
        allow_burst = bool(row["allow_burst"]) if "allow_burst" in keys else True
        allow_auto = bool(row["allow_auto"]) if "allow_auto" in keys else True
        damage_expr = str(row["damage_expr"])
        events: list[str] = json.loads(str(row["events_json"]))

        lines = [base_html]
        if ammo_max > 0:
            lines.append(f"🔫 Патроны: <b>{ammo_cur}/{ammo_max}</b>")
        if events:
            lines.append("")
            lines.extend(events)

        rows: list[list[tuple[str, str]]] = []
        if ammo_max > 0:
            shot_row: list[tuple[str, str]] = []
            if allow_single:
                shot_row.append(("🔫 Выстрел (-1)", f"{WPN_SHOT_CB_PREFIX}{attack_id}:1"))
            if allow_burst:
                shot_row.append((f"💥 Очередь (-{burst_cost})", f"{WPN_SHOT_CB_PREFIX}{attack_id}:{burst_cost}"))
            if allow_auto:
                shot_row.append((f"🔥 Авто (-{auto_cost})", f"{WPN_SHOT_CB_PREFIX}{attack_id}:{auto_cost}"))
            wpn_label_l = (str(row["weapon_name"]) if "weapon_name" in keys else base_html).lower()
            if allow_single and not any(kw in wpn_label_l for kw in ("дробовик", "ружь", "обрез")):
                shot_row.append(("💀 В голову (-1)", f"{WPN_SHOT_CB_PREFIX}{attack_id}:1:h"))
            if shot_row:
                rows.append(shot_row)

        second_row: list[tuple[str, str]] = []
        if damage_expr:
            second_row.append(("🩸 Урон", f"{WPN_DMG_CB_PREFIX}{attack_id}"))
        if ammo_max > 0:
            second_row.append(("🔄 Перезарядка", f"{WPN_RELOAD_CB_PREFIX}{attack_id}"))
        if second_row:
            rows.append(second_row)
        return "\n".join(lines), (rows or None)

    def apply_shot(
        self,
        attack_id: str,
        clicker_user_id: int,
        cost: int,
        char_store: CharacterStore,
        headshot: bool = False,
        rng: random.Random | None = None,
    ) -> tuple[bool, str, str | None, list[list[tuple[str, str]]] | None]:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM attack_logs WHERE attack_id = ?", (attack_id,)
            ).fetchone()
        if not row:
            return False, "Запись атаки не найдена.", None, None
        if int(row["owner_user_id"]) != clicker_user_id:
            return False, "⛔ Управлять атакой может только владелец персонажа!", None, None

        ok, msg, updated_char, weapon = char_store.spend_weapon_ammo(
            clicker_user_id, int(row["char_id"]), int(row["item_idx"]), cost
        )
        if not ok or weapon is None:
            return False, msg, None, None

        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            fresh = conn.execute(
                "SELECT * FROM attack_logs WHERE attack_id = ?", (attack_id,)
            ).fetchone()
            events: list[str] = json.loads(fresh["events_json"])
            inj = get_injury_debuffs(updated_char.injuries if updated_char is not None else None)
            if headshot and inj.block_aim_head:
                conn.execute("ROLLBACK")
                return False, "⚠️ Травма глаз или пальцев не позволяет целиться в голову!", None, None
            if headshot and (weapon.max_ammo <= 0 or is_shotgun_weapon(weapon)):
                conn.execute("ROLLBACK")
                return False, "⚠️ Прицел в голову недоступен для дробовиков и ближнего боя.", None, None
            auto_c = int(fresh["auto_cost"]) if "auto_cost" in fresh.keys() else 8
            is_auto = cost >= auto_c and cost > 1 and not headshot
            is_burst = cost > 1 and not is_auto and not headshot
            mode_mod = -5 if headshot else (-2 if is_auto else (-1 if is_burst else 0))
            reaction = min(
                COMBAT_REACTION_CAP,
                updated_char.stats.get("Реакция", 0) if updated_char is not None else 0,
            )
            strength = get_effective_strength(updated_char) if updated_char is not None else 0
            if weapon.max_ammo <= 0:
                base_stat = strength if is_heavy_melee_weapon(weapon) else max(reaction, strength)
            else:
                base_stat = reaction
            wpn_bonus = _extract_simple_weapon_bonus(weapon.attack_expr) or 0
            if is_auto and is_lmg_weapon(weapon):
                heavy_str_pen = -1 if strength <= 0 else 0
            else:
                heavy_str_pen = -1 if (strength < 0 and is_two_handed_weapon(weapon)) else 0
            inj_atk = (
                inj.atk_pen
                + (inj.aim_head_pen if headshot else 0)
                + (inj.two_handed_atk_pen if is_two_handed_weapon(weapon) else 0)
            )
            tot_mod = base_stat + wpn_bonus + mode_mod + inj_atk + heavy_str_pen
            atk_expr = f"1d20+{tot_mod}" if tot_mod > 0 else (f"1d20{tot_mod}" if tot_mod < 0 else "1d20")
            atk_res = roll_expression(atk_expr, rng=rng)
            if atk_res.is_d20_fumble:
                roll_tag = "💥 Осечка (1)!"
            elif atk_res.is_d20_crit:
                roll_tag = f"🎯 <b>{atk_res.total}</b> (Крит 20!)"
            else:
                roll_tag = f"🎲 <b>{atk_res.total}</b> (<code>{atk_expr}</code>)"

            if headshot:
                shot_word = "💀 В голову"
                dmg_expr_h = str(fresh["damage_expr"] or "")
                head_dmg_hint = (
                    f" • урон: <code>{html.escape(boost_headshot_damage_expr(dmg_expr_h))}</code>"
                    if dmg_expr_h
                    else ""
                )
            else:
                shot_word = (
                    "Автоогонь" if is_auto else ("Очередь" if is_burst else "Выстрел")
                )
                head_dmg_hint = ""
            events.append(
                f"• 🔫 <b>{shot_word} (-{cost})</b> → {roll_tag}{head_dmg_hint} — осталось <b>{weapon.ammo}/{weapon.max_ammo}</b>"
            )
            events_json = json.dumps(events, ensure_ascii=False)
            conn.execute(
                "UPDATE attack_logs SET ammo_cur = ?, ammo_max = ?, events_json = ? WHERE attack_id = ?",
                (weapon.ammo, weapon.max_ammo, events_json, attack_id),
            )
            updated_row = conn.execute(
                "SELECT * FROM attack_logs WHERE attack_id = ?", (attack_id,)
            ).fetchone()
            conn.execute("COMMIT")
            text_html, kb_rows = self.render_message(updated_row)
            return True, msg, text_html, kb_rows
        except Exception:
            conn.execute("ROLLBACK")
            raise
        finally:
            conn.close()

    def apply_damage(
        self,
        attack_id: str,
        clicker_user_id: int,
        rng: random.Random | None = None,
    ) -> tuple[bool, str, str | None, list[list[tuple[str, str]]] | None]:
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            row = conn.execute(
                "SELECT * FROM attack_logs WHERE attack_id = ?", (attack_id,)
            ).fetchone()
            if not row:
                conn.execute("ROLLBACK")
                return False, "Запись атаки не найдена.", None, None
            if int(row["owner_user_id"]) != clicker_user_id:
                conn.execute("ROLLBACK")
                return False, "⛔ Управлять атакой может только владелец персонажа!", None, None

            dmg_expr = str(row["damage_expr"])
            if not dmg_expr:
                conn.execute("ROLLBACK")
                return False, "У этого оружия не задан урон.", None, None

            res = roll_expression(dmg_expr, rng=rng)
            # Extract concise dice breakdown from format_roll_html or roll result
            rolls_parts: list[str] = []
            for idx, item in enumerate(res.rolled_terms):
                sign = item.term.sign if hasattr(item, "term") else item.sign
                pref = ("-" if sign < 0 else "") if idx == 0 else (" - " if sign < 0 else " + ")
                if hasattr(item, "rolls"):
                    rolls_parts.append(f"{pref}[{', '.join(str(v) for v in item.rolls)}]")
                else:
                    rolls_parts.append(f"{pref}{item.value}")
            breakdown = "".join(rolls_parts)

            events: list[str] = json.loads(row["events_json"])
            events.append(
                f"• 🩸 <b>Урон ({html.escape(dmg_expr)})</b>: {breakdown} = <b>{res.total}</b>"
            )
            events_json = json.dumps(events, ensure_ascii=False)
            conn.execute(
                "UPDATE attack_logs SET events_json = ? WHERE attack_id = ?",
                (events_json, attack_id),
            )
            updated_row = conn.execute(
                "SELECT * FROM attack_logs WHERE attack_id = ?", (attack_id,)
            ).fetchone()
            conn.execute("COMMIT")
            text_html, kb_rows = self.render_message(updated_row)
            return True, f"💥 Урон: {res.total}", text_html, kb_rows
        except Exception:
            conn.execute("ROLLBACK")
            raise
        finally:
            conn.close()

    def apply_reload(
        self,
        attack_id: str,
        clicker_user_id: int,
        char_store: CharacterStore,
    ) -> tuple[bool, str, str | None, list[list[tuple[str, str]]] | None]:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT * FROM attack_logs WHERE attack_id = ?", (attack_id,)
            ).fetchone()
        if not row:
            return False, "Запись атаки не найдена.", None, None
        if int(row["owner_user_id"]) != clicker_user_id:
            return False, "⛔ Управлять атакой может только владелец персонажа!", None, None

        ok, msg, _, weapon = char_store.reload_weapon_from_rig(
            clicker_user_id, int(row["char_id"]), int(row["item_idx"])
        )
        if not ok or weapon is None:
            return False, msg, None, None

        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            fresh = conn.execute(
                "SELECT * FROM attack_logs WHERE attack_id = ?", (attack_id,)
            ).fetchone()
            events: list[str] = json.loads(fresh["events_json"])
            events.append(
                f"• 🔄 <b>Перезарядка из разгрузки</b> — патроны: <b>{weapon.ammo}/{weapon.max_ammo}</b>"
            )
            events_json = json.dumps(events, ensure_ascii=False)
            conn.execute(
                "UPDATE attack_logs SET ammo_cur = ?, ammo_max = ?, events_json = ? WHERE attack_id = ?",
                (weapon.ammo, weapon.max_ammo, events_json, attack_id),
            )
            updated_row = conn.execute(
                "SELECT * FROM attack_logs WHERE attack_id = ?", (attack_id,)
            ).fetchone()
            conn.execute("COMMIT")
            text_html, kb_rows = self.render_message(updated_row)
            return True, msg, text_html, kb_rows
        except Exception:
            conn.execute("ROLLBACK")
            raise
        finally:
            conn.close()


def build_weapon_inline_entries(
    char: Character,
    mode: str = "all",  # "all", "attack", "damage"
    filter_text: str = "",
    attack_store: AttackStore | None = None,
) -> list[tuple[str, str, str, list[list[tuple[str, str]]] | None]]:
    """Return (title, desc, html_msg, keyboard_rows) for equipped weapons' attack & damage rolls."""
    weapons = [
        (idx, it)
        for idx, it in enumerate(char.equipment_items)
        if it.slot == "weapon" or it.attack_expr or it.damage_expr
    ]
    if not weapons:
        return []

    q = filter_text.strip().lower()
    if q:
        matched = [(idx, w) for idx, w in weapons if q in w.name.lower()]
        if matched:
            weapons = matched

    entries: list[tuple[str, str, str, list[list[tuple[str, str]]] | None]] = []
    reaction = char.stats.get("Реакция", 0)
    for idx, w in weapons:
        cal_note = f" [{w.ammo_type}]" if w.ammo_type else ""
        ammo_note = f" | 🔫{cal_note} {w.ammo}/{w.max_ammo}" if w.max_ammo > 0 else cal_note
        if mode in ("all", "attack") and (w.attack_expr or w.slot == "weapon"):
            formula, base_msg = _roll_weapon_attack(w, char)
            if w.upgrades:
                up_short = [
                    next((o[1].split("(")[0].strip() for opts in UPGRADE_OPTIONS.values() for o in opts if o[0] == uk), uk)
                    for uk in w.upgrades
                ]
                base_msg += f"\n🛠 <i>{html.escape(', '.join(up_short))}</i>"
            if attack_store is not None and (w.max_ammo > 0 or w.damage_expr):
                atk_id = attack_store.create_attack(
                    owner_user_id=char.user_id,
                    char_id=char.id,
                    item_idx=idx,
                    weapon_name=w.name,
                    base_html=base_msg,
                    ammo_cur=w.ammo,
                    ammo_max=w.max_ammo,
                    burst_cost=w.burst_cost,
                    auto_cost=w.auto_cost,
                    allow_single=w.allow_single,
                    allow_burst=w.allow_burst,
                    allow_auto=w.allow_auto,
                    damage_expr=w.damage_expr,
                )
                msg, kb_rows = AttackStore.render_message(
                    {
                        "attack_id": atk_id,
                        "base_html": base_msg,
                        "ammo_cur": w.ammo,
                        "ammo_max": w.max_ammo,
                        "burst_cost": w.burst_cost,
                        "auto_cost": w.auto_cost,
                        "allow_single": w.allow_single,
                        "allow_burst": w.allow_burst,
                        "allow_auto": w.allow_auto,
                        "damage_expr": w.damage_expr,
                        "events_json": "[]",
                    }
                )
            else:
                msg = base_msg + (f"\n🔫 Патроны: <b>{w.ammo}/{w.max_ammo}</b>" if w.max_ammo > 0 else "")
                kb_rows = None

            r_lbl = f"Реакция {'+' if reaction > 0 else ''}{reaction}"
            w_lbl = f", оружие {w.attack_expr}" if w.attack_expr else ""
            entries.append(
                (
                    f"🎯 Атака: {w.name} ({formula})",
                    f"{char.name} ({r_lbl}{w_lbl}){ammo_note}",
                    msg,
                    kb_rows,
                )
            )
        if mode in ("all", "damage") and w.damage_expr:
            res = roll_expression(w.damage_expr)
            msg = f"💥 Урон <b>{html.escape(w.name)}</b> (🪪 {html.escape(char.name)})\n" + format_roll_html(res)
            entries.append(
                (
                    f"💥 Урон: {w.name} ({w.damage_expr})",
                    f"{char.name}{ammo_note}",
                    msg,
                    None,
                )
            )
    return entries


def build_stat_check_inline_entries(char: Character, raw_args: str = "") -> list[tuple[str, str, str]]:
    """Return (title, description, html_msg) items for inline stat checks of a character."""
    stat_name, extra_mod, comment = parse_stat_check_query(raw_args)
    extra_lbl = f" ({'+' if extra_mod > 0 else ''}{extra_mod})" if extra_mod != 0 else ""

    if stat_name is None:
        entries: list[tuple[str, str, str]] = []
        for s_name in STAT_NAMES:
            s_val = char.stats.get(s_name, 0)
            s_lbl = _format_stat_mod(s_val)
            desc = comment if comment else f"{char.name}: 1d20{s_lbl}{extra_lbl}"
            entries.append(
                (
                    f"🎲 {s_name} ({s_lbl}){extra_lbl} — {char.name}",
                    desc,
                    format_stat_check_html(char, s_name, extra_mod=extra_mod, comment=comment),
                )
            )
        return entries

    s_val = char.stats.get(stat_name, 0)
    s_lbl = _format_stat_mod(s_val)
    base_desc = comment if comment else f"{char.name}: 1d20{s_lbl}{extra_lbl}"
    return [
        (
            f"🎲 {stat_name} ({s_lbl}){extra_lbl} — {char.name}",
            base_desc,
            format_stat_check_html(char, stat_name, extra_mod=extra_mod, comment=comment),
        ),
        (
            f"✨ {stat_name} ({s_lbl}){extra_lbl} с преимуществом — {char.name}",
            base_desc,
            format_stat_check_html(
                char, stat_name, extra_mod=extra_mod, advantage=True, comment=comment
            ),
        ),
        (
            f"💀 {stat_name} ({s_lbl}){extra_lbl} с помехой — {char.name}",
            base_desc,
            format_stat_check_html(
                char, stat_name, extra_mod=extra_mod, advantage=False, comment=comment
            ),
        ),
    ]
