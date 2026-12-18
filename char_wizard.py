"""Interactive character creation wizard, editor, and callback router."""

from __future__ import annotations

import html
import json
import math
import re
import time
from dataclasses import dataclass, field
from typing import Any, Callable

from characters import (
    BACKPACK_SOFT_LIMIT,
    BUCKET_META,
    CRAFT_CATEGORIES,
    CRAFT_RECIPES,
    IMPLANT_ZONES,
    IMPLANTS_CATALOG,
    INJURY_PARTS,
    INJURY_ZONES,
    MECH_MODULES,
    MECH_SLOTS,
    SHOP_CATALOG,
    SHOP_CATEGORIES,
    SHIP_HULL_LEVELS,
    SHIP_MAX_SLOTS,
    SHIP_MODULES,
    STAT_MAX,
    STAT_MIN,
    STAT_NAMES,
    STAT_POINTS_LIMIT,
    UPGRADE_OPTIONS,
    Character,
    CharacterError,
    CharacterStore,
    InventoryItem,
    apply_numeric_change,
    calc_implant_surgeon_price,
    calc_injury_heal_price,
    calc_shop_buy_price,
    calc_shop_sell_price,
    craft_difficulty_label,
    default_stats,
    effective_armor_kz,
    format_character_html,
    format_injuries_detailed,
    format_inventory_html,
    format_material_tags,
    format_stat_check_html,
    get_effective_charisma,
    get_implant_key_from_item,
    get_implant_slots_limit,
    get_mech_effective_stats,
    get_ship_medbay_level,
    parse_mech_data,
    format_weapon_accuracy_display,
    get_charisma_shop_rates,
    get_craft_difficulty,
    get_effective_charisma,
    get_effective_intellect,
    get_injury_debuffs,
    parse_injuries,
    get_item_material_units,
    get_stash_materials,
    normalize_attack_expr,
    normalize_damage_expr,
    parse_armor_kz,
    parse_ship_data,
    parse_stats_input,
    render_corvette_ascii,
)

CHAR_CB_PREFIX = "chr:"
_CHARS_PER_PAGE = 6

_FIELD_PROMPTS: dict[str, str] = {
    "name": "✏️ Введите новое <b>имя</b> персонажа:",
    "age": "🎂 Введите новый <b>возраст</b> персонажа (или <code>-</code> чтобы очистить):",
    "height": "📏 Введите новый <b>рост</b> персонажа (например: <code>180 см</code>, или <code>-</code> чтобы очистить):",
    "summary": "📝 Введите новую <b>информационную сводку</b> (описание, предыстория):",
    "stats": (
        f"📊 Введите новые <b>характеристики</b> (от <code>{STAT_MIN}</code> до <code>+{STAT_MAX}</code>, "
        f"сумма ≤ <code>{STAT_POINTS_LIMIT}</code>).\n"
        f"Порядок: <i>{', '.join(STAT_NAMES)}</i>\n"
        "Пример: <code>2 1 2 -1 1</code>"
    ),
    "hp": "❤️ Введите новое <b>Здоровье (ХП)</b> — точное число (<code>18</code>) или изменение (<code>+5</code>, <code>-7</code>):",
    "max_hp": "💗 Введите новое <b>максимальное ХП</b> (точное число или <code>+2</code> / <code>-2</code>):",
    "credits": "💰 Введите <b>кредиты</b> — точное число (<code>500</code>) или изменение (<code>+157</code>, <code>-40</code>):",
    "photo": "🖼 Отправьте новую <b>фотографию</b> персонажа (как фото, не файлом):",
}

_INV_ITEMS_PER_PAGE = 6
CLEAR_DELAY_SECONDS = 3.0
CLEAR_EXPIRE_SECONDS = 25.0
_BUCKET_TO_CODE = {"backpack": "b", "stash": "s", "equipment": "e"}
_CODE_TO_BUCKET = {"b": "backpack", "s": "stash", "e": "equipment"}
_INV_EDIT_PROMPTS: dict[str, str] = {
    "name": "✏️ Введите новое <b>название</b> предмета:",
    "qty": "🔢 Введите <b>количество</b> (точное число <code>3</code> или изменение <code>+1</code> / <code>-1</code>):",
    "price": "💰 Введите <b>цену</b> за штуку в кр. (точное число или <code>+10</code> / <code>-10</code>):",
    "note": "📝 Введите <b>заметку</b> к предмету (или <code>-</code> чтобы очистить):",
    "attack": "🎯 Введите <b>бонус точности</b> оружия (например: <code>+1</code>, <code>0</code>, <code>-1</code>; Реакция прибавится автоматически):",
    "damage": "💥 Введите формулу <b>урона</b> (например: <code>1d8+3</code> или <code>2d6</code>):",
    "ammo": "🔫 Введите <b>патроны</b> — текущие (<code>12</code>, <code>+5</code>, <code>-3</code>) или <code>12/30</code> для смены ёмкости магазина:",
    "burst": "💥 Введите расход патронов на <b>очередь</b> (например: <code>3</code>):",
    "armor_def": "🛡 Введите <b>защиту / характеристики</b> брони (например: <code>КЗ 3</code>, или <code>-</code> чтобы очистить):",
}


@dataclass
class WizardSession:
    mode: str  # "create" or "edit"
    step: str
    data: dict[str, Any] = field(default_factory=dict)


@dataclass
class BotAction:
    text: str
    photo_file_id: str | None = None
    keyboard_rows: list[list[tuple[str, str]]] | None = None
    edit_current: bool = False
    alert_text: str | None = None


class CharacterFlow:
    """Manages /newchar, /char, /chars, editing, and callback actions."""

    def __init__(
        self,
        store: CharacterStore,
        now_fn: Callable[[], float] = time.monotonic,
    ) -> None:
        self.store = store
        self.now_fn = now_fn
        self.sessions: dict[int, WizardSession] = {}
        self.clear_timers: dict[tuple[int, int, str], tuple[float, float]] = {}

    def has_active_session(self, user_id: int) -> bool:
        return user_id in self.sessions

    def cancel_session(self, user_id: int) -> None:
        self.sessions.pop(user_id, None)

    @staticmethod
    def _wizard_keyboard(skippable: bool = True) -> list[list[tuple[str, str]]]:
        row: list[tuple[str, str]] = []
        if skippable:
            row.append(("⏭ Пропустить", f"{CHAR_CB_PREFIX}wiz:skip"))
        row.append(("❌ Отмена", f"{CHAR_CB_PREFIX}wiz:cancel"))
        return [row]

    @staticmethod
    def build_character_keyboard(char: Character) -> list[list[tuple[str, str]]]:
        # Stat check buttons (2 rows of 3+2)
        stat_row_1 = [
            (f"🎲 {STAT_NAMES[i]}", f"{CHAR_CB_PREFIX}roll:{char.id}:{i}")
            for i in range(3)
        ]
        stat_row_2 = [
            (f"🎲 {STAT_NAMES[i]}", f"{CHAR_CB_PREFIX}roll:{char.id}:{i}")
            for i in range(3, len(STAT_NAMES))
        ]
        inv_row = [
            ("🎒 Рюкзак", f"{CHAR_CB_PREFIX}inv:{char.id}:b:0"),
            ("📦 Схрон", f"{CHAR_CB_PREFIX}inv:{char.id}:s:0"),
            ("⚔️ Снаряжение", f"{CHAR_CB_PREFIX}inv:{char.id}:e:0"),
        ]
        combat_row = [
            ("🛡 Удар по мне", f"{CHAR_CB_PREFIX}armorhit:{char.id}"),
            ("🏪 Магазин", f"{CHAR_CB_PREFIX}shop:{char.id}:buy:armor:0"),
            ("🔨 Крафт", f"{CHAR_CB_PREFIX}craft:{char.id}:meds:0"),
        ]
        actions_row = [
            ("✏️ Править", f"{CHAR_CB_PREFIX}editmenu:{char.id}"),
            ("🔄 Персы", f"{CHAR_CB_PREFIX}list:0"),
            ("🗑", f"{CHAR_CB_PREFIX}delask:{char.id}"),
        ]
        rows = [stat_row_1, stat_row_2, inv_row, combat_row]
        extra_row: list[tuple[str, str]] = [
            ("⚡ Восст. энергию", f"{CHAR_CB_PREFIX}restenergy:{char.id}"),
            ("🧬 Импланты", f"{CHAR_CB_PREFIX}implants:{char.id}:0"),
            ("🤖 Мех", f"{CHAR_CB_PREFIX}mech:{char.id}"),
        ]
        if char.has_ship:
            extra_row.append(("🚀 Корабль", f"{CHAR_CB_PREFIX}ship:{char.id}"))
        rows.append(extra_row[:2])
        if len(extra_row) > 2:
            rows.append(extra_row[2:])
        rows.append(actions_row)
        return rows

    @staticmethod
    def build_edit_keyboard(char_id: int) -> list[list[tuple[str, str]]]:
        return [
            [
                ("✏️ Имя", f"{CHAR_CB_PREFIX}edit:{char_id}:name"),
                ("🎂 Возраст", f"{CHAR_CB_PREFIX}edit:{char_id}:age"),
                ("📏 Рост", f"{CHAR_CB_PREFIX}edit:{char_id}:height"),
            ],
            [
                ("📝 Сводка", f"{CHAR_CB_PREFIX}edit:{char_id}:summary"),
                ("📊 Статы", f"{CHAR_CB_PREFIX}edit:{char_id}:stats"),
                ("🖼 Фото", f"{CHAR_CB_PREFIX}edit:{char_id}:photo"),
            ],
            [
                ("❤️ ХП", f"{CHAR_CB_PREFIX}edit:{char_id}:hp"),
                ("💗 Макс. ХП", f"{CHAR_CB_PREFIX}edit:{char_id}:max_hp"),
                ("💰 Кредиты", f"{CHAR_CB_PREFIX}edit:{char_id}:credits"),
            ],
            [
                ("🎒 Рюкзак", f"{CHAR_CB_PREFIX}inv:{char_id}:b:0"),
                ("📦 Схрон", f"{CHAR_CB_PREFIX}inv:{char_id}:s:0"),
                ("⚔️ Снаряжение", f"{CHAR_CB_PREFIX}inv:{char_id}:e:0"),
            ],
            [("⬅️ Назад", f"{CHAR_CB_PREFIX}view:{char_id}")],
        ]

    def build_inventory_action(
        self,
        char: Character,
        bucket: str = "backpack",
        page: int = 0,
        edit_current: bool = True,
    ) -> BotAction:
        b_code = _BUCKET_TO_CODE.get(bucket, "b")
        items = char.get_bucket_items(bucket)
        total_pages = max(1, (len(items) + _INV_ITEMS_PER_PAGE - 1) // _INV_ITEMS_PER_PAGE)
        page = max(0, min(page, total_pages - 1))
        start = page * _INV_ITEMS_PER_PAGE
        chunk = items[start : start + _INV_ITEMS_PER_PAGE]

        rows: list[list[tuple[str, str]]] = [
            [
                (
                    f"{'• ' if b == bucket else ''}{BUCKET_META[b][0]} {BUCKET_META[b][1]}",
                    f"{CHAR_CB_PREFIX}inv:{char.id}:{_BUCKET_TO_CODE[b]}:0",
                )
                for b in ("backpack", "stash", "equipment")
            ]
        ]
        for offset, it in enumerate(chunk):
            idx = start + offset
            short = it.name if len(it.name) <= 24 else it.name[:22].rstrip() + "…"
            qty_lbl = f" ×{it.qty}" if it.qty > 1 else ""
            rows.append(
                [(f"{idx + 1}. {short}{qty_lbl}", f"{CHAR_CB_PREFIX}invitem:{char.id}:{b_code}:{idx}")]
            )

        nav_row: list[tuple[str, str]] = []
        if page > 0:
            nav_row.append(("◀️", f"{CHAR_CB_PREFIX}inv:{char.id}:{b_code}:{page - 1}"))
        if page + 1 < total_pages:
            nav_row.append(("▶️", f"{CHAR_CB_PREFIX}inv:{char.id}:{b_code}:{page + 1}"))
        if nav_row:
            rows.append(nav_row)

        if bucket == "backpack" and items:
            rows.append([("📦 Всё в схрон", f"{CHAR_CB_PREFIX}invall:{char.id}:b:s")])
        elif bucket == "stash":
            has_junk = any(
                it.slot in ("", "misc")
                and "ремнабор" not in it.name.lower()
                and get_item_material_units(it)
                for it in items
            )
            stash_tools: list[tuple[str, str]] = [
                ("🔨 Крафт", f"{CHAR_CB_PREFIX}craft:{char.id}:meds:0"),
            ]
            if has_junk:
                stash_tools.append(("♻️ Разобрать хлам", f"{CHAR_CB_PREFIX}salvageall:{char.id}"))
            rows.append(stash_tools)

        bottom_row: list[tuple[str, str]] = [
            ("➕ Добавить", f"{CHAR_CB_PREFIX}invadd:{char.id}:{b_code}"),
        ]
        if bucket in ("backpack", "equipment") and items:
            bottom_row.append(("🗑 Очистить всё", f"{CHAR_CB_PREFIX}invclr:{char.id}:{b_code}"))
        bottom_row.append(("⬅️ Чарник", f"{CHAR_CB_PREFIX}view:{char.id}"))
        rows.append(bottom_row)

        return BotAction(
            text=format_inventory_html(char, bucket=bucket, page=page, per_page=_INV_ITEMS_PER_PAGE),
            keyboard_rows=rows,
            edit_current=edit_current,
        )

    def build_inventory_item_action(
        self, char: Character, bucket: str, item_idx: int
    ) -> BotAction:
        items = char.get_bucket_items(bucket)
        if not (0 <= item_idx < len(items)):
            return self.build_inventory_action(char, bucket=bucket, page=0, edit_current=True)
        b_code = _BUCKET_TO_CODE.get(bucket, "b")
        b_icon, b_title, _ = BUCKET_META[bucket]
        it = items[item_idx]
        tags_s = format_material_tags(it.tags, rarity=it.rarity, price=it.price)
        lines = [
            f"{b_icon} <i>{b_title}</i>",
            f"📦 <b>{html.escape(it.name)}</b>",
            f"Количество: <b>{it.qty}</b> | Цена за шт.: <b>{it.price} кр.</b>",
        ]
        if it.condition:
            lines.append(f"Состояние: <i>{html.escape(it.condition)}</i>")
        if it.slot == "weapon":
            reaction = char.stats.get("Реакция", 0)
            if it.attack_expr:
                lines.append(
                    f"🎯 Точность: {format_weapon_accuracy_display(it.attack_expr, reaction)} "
                    f"(с Реакцией {'+' if reaction > 0 else ''}{reaction})"
                )
            if it.damage_expr:
                lines.append(f"💥 Урон: <code>{html.escape(it.damage_expr)}</code>")
            if it.max_ammo > 0:
                lines.append(
                    f"🔫 Патроны: <b>{it.ammo}/{it.max_ammo}</b> (очер.: -{it.burst_cost} | авто: -{it.auto_cost})"
                )
        elif it.slot == "mag" or (it.max_ammo > 0 and it.slot != "weapon"):
            lines.append(f"🔫 Патроны в магазине: <b>{it.ammo}/{it.max_ammo}</b>")
        elif it.rig_slots > 0:
            lines.append(f"🦺 Слоты разгрузки: <b>{it.rig_slots}</b>")
            for s_i in range(it.rig_slots):
                raw_s = it.rig_items[s_i] if s_i < len(it.rig_items) else None
                if raw_s is None:
                    lines.append(f"  {s_i + 1}. <i>[Пусто]</i>")
                else:
                    s_it = InventoryItem.from_dict(raw_s)
                    if s_it.max_ammo > 0:
                        lines.append(f"  {s_i + 1}. <b>{html.escape(s_it.name)}</b> ({s_it.ammo}/{s_it.max_ammo})")
                    else:
                        lines.append(f"  {s_i + 1}. <b>{html.escape(s_it.name)}</b>")
        elif it.armor_def or it.armor_kz > 0:
            eff_kz = effective_armor_kz(it.armor_kz, it.durability, it.max_durability)
            if it.max_durability > 0:
                lines.append(
                    f"🛡 Порог (КЗ): <b>{eff_kz}/{it.armor_kz}</b> • Прочность: <b>{it.durability}/{it.max_durability}</b>"
                )
            else:
                lbl = "🧥 Свойства" if it.slot == "clothing" else "🛡 Защита"
                lines.append(f"{lbl}: <i>{html.escape(it.armor_def)}</i>")
        if it.upgrades:
            up_labels = []
            for uk in it.upgrades:
                lbl = next(
                    (o[1] for opts in UPGRADE_OPTIONS.values() for o in opts if o[0] == uk),
                    uk,
                )
                up_labels.append(lbl)
            lines.append(f"🛠 Улучшения: <i>{html.escape(', '.join(up_labels))}</i>")
        if it.note:
            lines.append(f"Заметка: <i>{html.escape(it.note)}</i>")
        if tags_s:
            lines.append(f"Материалы: <code>{html.escape(tags_s)}</code>")

        move_targets = [
            (
                f"➡️ {BUCKET_META[dst][0]} {BUCKET_META[dst][1]}",
                f"{CHAR_CB_PREFIX}invmove:{char.id}:{b_code}:{item_idx}:{_BUCKET_TO_CODE[dst]}",
            )
            for dst in ("backpack", "stash", "equipment")
            if dst != bucket
        ]

        rows: list[list[tuple[str, str]]] = []
        if bucket == "equipment" and it.slot == "weapon":
            if it.max_ammo > 0:
                shot_btns: list[tuple[str, str]] = []
                if it.allow_single:
                    shot_btns.append(("🔫 Выстрел (-1)", f"{CHAR_CB_PREFIX}shoot:{char.id}:{item_idx}:1"))
                if it.allow_burst:
                    shot_btns.append((f"💥 Очередь (-{it.burst_cost})", f"{CHAR_CB_PREFIX}shoot:{char.id}:{item_idx}:{it.burst_cost}"))
                if it.allow_auto:
                    shot_btns.append((f"🔥 Авто (-{it.auto_cost})", f"{CHAR_CB_PREFIX}shoot:{char.id}:{item_idx}:{it.auto_cost}"))
                if shot_btns:
                    rows.append(shot_btns)
                rows.append([("🔄 Перезарядить (из разгрузки)", f"{CHAR_CB_PREFIX}reload:{char.id}:{item_idx}")])
                rows.append(
                    [
                        (f"{'✅' if it.allow_single else '❌'} Одиночный", f"{CHAR_CB_PREFIX}wmode:{char.id}:{item_idx}:single"),
                        (f"{'✅' if it.allow_burst else '❌'} Очередь", f"{CHAR_CB_PREFIX}wmode:{char.id}:{item_idx}:burst"),
                        (f"{'✅' if it.allow_auto else '❌'} Авто", f"{CHAR_CB_PREFIX}wmode:{char.id}:{item_idx}:auto"),
                    ]
                )
            rows.append(
                [
                    ("🎯 Атака", f"{CHAR_CB_PREFIX}invedit:{char.id}:{b_code}:{item_idx}:attack"),
                    ("💥 Урон", f"{CHAR_CB_PREFIX}invedit:{char.id}:{b_code}:{item_idx}:damage"),
                    ("🔫 Патроны", f"{CHAR_CB_PREFIX}invedit:{char.id}:{b_code}:{item_idx}:ammo"),
                ]
            )
        elif it.slot == "mag" or (it.max_ammo > 0 and it.slot != "weapon"):
            rows.append(
                [
                    ("🔫 Зарядить вручную", f"{CHAR_CB_PREFIX}magload:{char.id}:{b_code}:{item_idx}"),
                    ("📥 Из пачки", f"{CHAR_CB_PREFIX}magpack:{char.id}:{b_code}:{item_idx}"),
                ]
            )
        elif bucket == "equipment" and it.rig_slots > 0:
            slot_btns = []
            for s_i in range(it.rig_slots):
                raw_s = it.rig_items[s_i] if s_i < len(it.rig_items) else None
                lbl = f"Слот {s_i + 1}: {'Пусто' if raw_s is None else InventoryItem.from_dict(raw_s).name[:12]}"
                slot_btns.append((lbl, f"{CHAR_CB_PREFIX}rigslot:{char.id}:{item_idx}:{s_i}"))
            rows.append(slot_btns)
        elif bucket == "equipment" and (it.slot in ("armor", "helmet", "clothing") or it.armor_kz > 0):
            arm_lbl = "🧥 Свойства" if it.slot == "clothing" else "🛡 Защита"
            arm_row = [(arm_lbl, f"{CHAR_CB_PREFIX}invedit:{char.id}:{b_code}:{item_idx}:armor_def")]
            if it.max_durability > 0 and it.durability < it.max_durability:
                arm_row.append(("🔧 Починить (+ПБ)", f"{CHAR_CB_PREFIX}armorfix:{char.id}:{item_idx}"))
            rows.append(arm_row)
            if it.max_durability > 0 and it.durability < it.max_durability:
                rows.append([("🧰 Починить ремнабором", f"{CHAR_CB_PREFIX}repair:{char.id}:{item_idx}")])

        if bucket in ("backpack", "stash"):
            low_tags = {t.strip().lstrip("#").lower() for t in it.tags}
            if low_tags & {"еда", "вода"}:
                rows.append([("🍽 Употребить", f"{CHAR_CB_PREFIX}eat:{char.id}:{b_code}:{item_idx}")])
            is_med_item = (
                it.slot in ("medkit", "stim")
                or ("медицина" in low_tags and not (low_tags & {"еда", "вода"}))
            ) and "ремнабор" not in it.name.lower()
            if is_med_item:
                rows.append([("🩹 Применить", f"{CHAR_CB_PREFIX}usemed:{char.id}:{b_code}:{item_idx}")])
            if get_implant_key_from_item(it) is not None:
                rows.append([("🧬 Установить (🏥 Медблок)", f"{CHAR_CB_PREFIX}impuse:{char.id}:{b_code}:{item_idx}:inv")])

        if bucket == "stash":
            if it.slot in ("weapon", "mag", "armor", "helmet"):
                rows.append([("🛠 Улучшить (из схрона)", f"{CHAR_CB_PREFIX}upmenu:{char.id}:{item_idx}")])
            if it.slot != "material" and get_item_material_units(it):
                sal_row = [("♻️ Разобрать (1 шт.)", f"{CHAR_CB_PREFIX}salvage:{char.id}:{item_idx}:0")]
                if it.qty > 1:
                    sal_row.append(("♻️ Разобрать всё", f"{CHAR_CB_PREFIX}salvage:{char.id}:{item_idx}:1"))
                rows.append(sal_row)

        extra_rows: list[list[tuple[str, str]]] = [move_targets]
        if it.qty > 1 and bucket in ("backpack", "stash"):
            move1_targets = [
                (
                    f"➡️ 1 шт. в {BUCKET_META[dst][0]} {BUCKET_META[dst][1]}",
                    f"{CHAR_CB_PREFIX}invmove1:{char.id}:{b_code}:{item_idx}:{_BUCKET_TO_CODE[dst]}",
                )
                for dst in ("backpack", "stash")
                if dst != bucket
            ]
            if move1_targets:
                extra_rows.append(move1_targets)
        rows.extend(
            [
                *extra_rows,
                [
                    ("✏️ Название", f"{CHAR_CB_PREFIX}invedit:{char.id}:{b_code}:{item_idx}:name"),
                    ("🔢 Кол-во", f"{CHAR_CB_PREFIX}invedit:{char.id}:{b_code}:{item_idx}:qty"),
                ],
                [
                    ("💰 Цена", f"{CHAR_CB_PREFIX}invedit:{char.id}:{b_code}:{item_idx}:price"),
                    ("📝 Заметка", f"{CHAR_CB_PREFIX}invedit:{char.id}:{b_code}:{item_idx}:note"),
                ],
                [
                    ("🗑 Удалить", f"{CHAR_CB_PREFIX}invdel:{char.id}:{b_code}:{item_idx}"),
                    ("⬅️ Назад", f"{CHAR_CB_PREFIX}inv:{char.id}:{b_code}:0"),
                ],
            ]
        )
        return BotAction(text="\n".join(lines), keyboard_rows=rows, edit_current=True)

    def build_character_action(self, char: Character, edit_current: bool = False) -> BotAction:
        has_photo = bool(char.photo_file_id)
        text = format_character_html(char, for_caption=has_photo)
        return BotAction(
            text=text,
            photo_file_id=char.photo_file_id,
            keyboard_rows=self.build_character_keyboard(char),
            edit_current=edit_current,
        )

    def start_creation(self, user_id: int) -> BotAction:
        self.sessions[user_id] = WizardSession(mode="create", step="name", data={})
        return BotAction(
            text=(
                "🪪 <b>Создание нового персонажа (шаг 1/6)</b>\n\n"
                "Введите <b>имя</b> (или позывной) персонажа:"
            ),
            keyboard_rows=self._wizard_keyboard(skippable=False),
        )

    def show_active_character(
        self, user_id: int, bucket: str | None = None
    ) -> BotAction:
        char = self.store.get_active_character(user_id)
        if char is None:
            return BotAction(
                text="У вас пока нет ни одного персонажа.\nСоздайте первого прямо сейчас!",
                keyboard_rows=[[("➕ Создать персонажа", f"{CHAR_CB_PREFIX}new")]],
            )
        if bucket in ("backpack", "stash", "equipment"):
            return self.build_inventory_action(char, bucket=bucket, edit_current=False)
        return self.build_character_action(char)

    def show_shop(self, user_id: int) -> BotAction:
        char = self.store.get_active_character(user_id)
        if char is None:
            return BotAction(
                text="У вас пока нет ни одного персонажа.\nСоздайте персонажа, чтобы зайти в магазин!",
                keyboard_rows=[[("➕ Создать персонажа", f"{CHAR_CB_PREFIX}new")]],
            )
        return self.build_shop_action(char, mode="buy", tab="armor", page=0, edit_current=False)

    def build_shop_action(
        self,
        char: Character,
        mode: str = "buy",
        tab: str = "armor",
        page: int = 0,
        edit_current: bool = True,
        alert_text: str | None = None,
    ) -> BotAction:
        cha = get_effective_charisma(char)
        buy_mult, sell_mult = get_charisma_shop_rates(cha)
        cha_str = f"{cha:+d}" if cha != 0 else "0"
        lines = [
            f"🏪 <b>Магазин — {html.escape(char.name)}</b>",
            f"💰 Баланс: <b>{char.credits} кр.</b> | 🗣 Харизма <b>{cha_str}</b> (покупка <b>{round(buy_mult * 100)}%</b>, продажа <b>{round(sell_mult * 100)}%</b>)",
            "",
        ]
        rows: list[list[tuple[str, str]]] = [
            [
                (
                    "• 🛒 Купить •" if mode == "buy" else "🛒 Купить",
                    f"{CHAR_CB_PREFIX}shop:{char.id}:buy:armor:0",
                ),
                (
                    "• 💰 Продать •" if mode == "sell" else "💰 Продать",
                    f"{CHAR_CB_PREFIX}shop:{char.id}:sell:b:0",
                ),
                (
                    "• 🏥 Хирург •" if mode == "med" else "🏥 Хирург",
                    f"{CHAR_CB_PREFIX}shop:{char.id}:med:all:0",
                ),
            ]
        ]

        if mode == "med":
            inj = parse_injuries(char.injuries)
            if not inj:
                lines.append("🩺 <i>Травм нет — персонаж полностью здоров!</i>")
            else:
                lines.append("🩺 <b>Активные травмы и лечение у хирурга:</b>")
                lines.extend(format_injuries_detailed(inj))
                lines.append("")
                total_raw = 0
                for pk, info in inj.items():
                    _, ic, ttl, _, _ = INJURY_PARTS[pk]
                    sev = int(info["sev"])
                    cost = calc_injury_heal_price(sev, cha)
                    total_raw += cost
                    sev_lbl = "тяж." if sev >= 2 else "лёгк."
                    rows.append(
                        [
                            (
                                f"🏥 Вылечить {ic} {ttl} ({sev_lbl}) — {cost} кр.",
                                f"{CHAR_CB_PREFIX}shopheal:{char.id}:{pk}",
                            )
                        ]
                    )
                if len(inj) > 1:
                    all_cost = max(1, round(total_raw * 0.85))
                    rows.append(
                        [
                            (
                                f"💉 Вылечить всё (-15% скидка) — {all_cost} кр.",
                                f"{CHAR_CB_PREFIX}shopheal:{char.id}:all",
                            )
                        ]
                    )
        elif mode == "buy":
            if tab not in SHOP_CATALOG:
                tab = "armor"
            cat_btns = [
                (
                    f"• {c_lbl} •" if c_key == tab else c_lbl,
                    f"{CHAR_CB_PREFIX}shop:{char.id}:buy:{c_key}:0",
                )
                for c_key, c_lbl in SHOP_CATEGORIES
            ]
            rows.append(cat_btns[:2])
            rows.append(cat_btns[2:])

            entries = SHOP_CATALOG.get(tab, ())
            per_page = 6
            total_pages = max(1, (len(entries) + per_page - 1) // per_page)
            page = max(0, min(page, total_pages - 1))
            chunk = entries[page * per_page : (page + 1) * per_page]

            for key, desc, tmpl in chunk:
                pack_cost = calc_shop_buy_price(tmpl.price * max(1, tmpl.qty), cha)
                lines.append(
                    f"• <b>{html.escape(tmpl.name)}</b> — 💰 <b>{pack_cost} кр.</b>\n"
                    f"    <i>{html.escape(desc)}</i>"
                )
                rows.append(
                    [
                        (
                            f"🛒 {tmpl.name[:22]} ({pack_cost} кр.)",
                            f"{CHAR_CB_PREFIX}shopbuy:{char.id}:{tab}:{page}:{key}",
                        )
                    ]
                )

            if total_pages > 1:
                nav: list[tuple[str, str]] = []
                if page > 0:
                    nav.append(("◀️", f"{CHAR_CB_PREFIX}shop:{char.id}:buy:{tab}:{page - 1}"))
                nav.append((f"{page + 1}/{total_pages}", f"{CHAR_CB_PREFIX}shop:{char.id}:buy:{tab}:{page}"))
                if page + 1 < total_pages:
                    nav.append(("▶️", f"{CHAR_CB_PREFIX}shop:{char.id}:buy:{tab}:{page + 1}"))
                rows.append(nav)
        else:
            bucket = _CODE_TO_BUCKET.get(tab, "backpack")
            b_code = _BUCKET_TO_CODE[bucket]
            rows.append(
                [
                    (
                        f"{'• ' if b == bucket else ''}{BUCKET_META[b][0]} {BUCKET_META[b][1]}",
                        f"{CHAR_CB_PREFIX}shop:{char.id}:sell:{_BUCKET_TO_CODE[b]}:0",
                    )
                    for b in ("backpack", "stash", "equipment")
                ]
            )
            items = list(char.get_bucket_items(bucket))
            if not items:
                lines.append(f"<i>В разделе «{BUCKET_META[bucket][1]}» пусто.</i>")
            else:
                per_page = 6
                total_pages = max(1, (len(items) + per_page - 1) // per_page)
                page = max(0, min(page, total_pages - 1))
                start = page * per_page
                chunk = items[start : start + per_page]
                total_val = sum(calc_shop_sell_price(it.price, cha) * max(1, it.qty) for it in items)

                for local_i, it in enumerate(chunk):
                    abs_i = start + local_i
                    unit_sell = calc_shop_sell_price(it.price, cha)
                    qty_s = f" ×<b>{it.qty}</b>" if it.qty > 1 else ""
                    lines.append(
                        f"{abs_i + 1}. <b>{html.escape(it.name)}</b>{qty_s} — 💰 <b>{unit_sell} кр./шт.</b>"
                    )
                    sell_row: list[tuple[str, str]] = [
                        (
                            f"💰 {it.name[:16]} (+{unit_sell})",
                            f"{CHAR_CB_PREFIX}shopsell:{char.id}:{b_code}:{page}:{abs_i}:0",
                        )
                    ]
                    if it.qty > 1:
                        sell_row.append(
                            (
                                f"Все ×{it.qty} (+{unit_sell * it.qty})",
                                f"{CHAR_CB_PREFIX}shopsell:{char.id}:{b_code}:{page}:{abs_i}:1",
                            )
                        )
                    rows.append(sell_row)

                if total_pages > 1:
                    nav = []
                    if page > 0:
                        nav.append(("◀️", f"{CHAR_CB_PREFIX}shop:{char.id}:sell:{b_code}:{page - 1}"))
                    nav.append((f"{page + 1}/{total_pages}", f"{CHAR_CB_PREFIX}shop:{char.id}:sell:{b_code}:{page}"))
                    if page + 1 < total_pages:
                        nav.append(("▶️", f"{CHAR_CB_PREFIX}shop:{char.id}:sell:{b_code}:{page + 1}"))
                    rows.append(nav)

                rows.append(
                    [
                        (
                            f"💥 Продать всё здесь (+{total_val} кр.)",
                            f"{CHAR_CB_PREFIX}shopsellall:{char.id}:{b_code}",
                        )
                    ]
                )

        rows.append([("🪪 К персонажу", f"{CHAR_CB_PREFIX}view:{char.id}")])
        return BotAction(
            text="\n".join(lines),
            keyboard_rows=rows,
            edit_current=edit_current,
            alert_text=alert_text,
        )

    def show_craft(self, user_id: int) -> BotAction:
        char = self.store.get_active_character(user_id)
        if char is None:
            return BotAction(
                text="У вас пока нет ни одного персонажа.\nСоздайте персонажа, чтобы открыть верстак!",
                keyboard_rows=[[("➕ Создать персонажа", f"{CHAR_CB_PREFIX}new")]],
            )
        return self.build_craft_action(char, cat="meds", page=0, edit_current=False)

    def build_craft_action(
        self,
        char: Character,
        cat: str = "meds",
        page: int = 0,
        edit_current: bool = True,
        alert_text: str | None = None,
        crafted_recipe: tuple[str, str, int] | None = None,
    ) -> BotAction:
        if cat not in CRAFT_RECIPES:
            cat = "meds"
        avail = get_stash_materials(char)
        inj = get_injury_debuffs(char.injuries)
        int_mod = get_effective_intellect(char) + inj.craft_pen
        int_str = f"{int_mod:+d}" if int_mod != 0 else "0"
        lines = [
            f"🔨 <b>Крафт (только из 📦 Схрона) — {html.escape(char.name)}</b>",
            f"🧠 Интеллект: <b>{int_str}</b> (проверка <code>1d20{int_str}</code> против СЛ)",
        ]
        if avail:
            top_mats = sorted(avail.items(), key=lambda kv: (-kv[1], kv[0]))[:10]
            mats_str = ", ".join(f"#{html.escape(m)} ×{c}" for m, c in top_mats)
            lines.append(f"🧰 Материалы в схроне: {mats_str}")
        else:
            lines.append("🧰 В схроне пока нет материалов с тегами (#металл, #ткань и т.д.).")
        if cat == "implants":
            med_lvl = get_ship_medbay_level(char)
            if med_lvl >= 1:
                lines.append(f"🏥 Медблок на корабле: <b>Ур. {med_lvl}</b> — скрафченные импланты можно установить")
            else:
                lines.append("🏥 Медблок на корабле: <b>отсутствует</b> (для установки нужен медотсек)")
        lines.append("")

        rows: list[list[tuple[str, str]]] = [
            [
                (
                    f"• {c_lbl} •" if c_key == cat else c_lbl,
                    f"{CHAR_CB_PREFIX}craft:{char.id}:{c_key}:0",
                )
                for c_key, c_lbl in CRAFT_CATEGORIES[:2]
            ],
            [
                (
                    f"• {c_lbl} •" if c_key == cat else c_lbl,
                    f"{CHAR_CB_PREFIX}craft:{char.id}:{c_key}:0",
                )
                for c_key, c_lbl in CRAFT_CATEGORIES[2:]
            ],
        ]

        entries = CRAFT_RECIPES.get(cat, ())
        per_page = 5
        total_pages = max(1, (len(entries) + per_page - 1) // per_page)
        page = max(0, min(page, total_pages - 1))
        chunk = entries[page * per_page : (page + 1) * per_page]

        for r_key, desc, reqs, tmpl in chunk:
            can_craft = all(avail.get(m, 0) >= need for m, need in reqs.items())
            icon = "✅" if can_craft else "🔒"
            dc = get_craft_difficulty(r_key)
            dc_lbl = craft_difficulty_label(dc)
            req_parts = [
                f"#{html.escape(m)} {avail.get(m, 0)}/{need}"
                for m, need in reqs.items()
            ]
            lines.append(
                f"{icon} <b>{html.escape(tmpl.name)}</b> [СЛ <b>{dc}</b> · {dc_lbl}] — <i>{html.escape(desc)}</i>\n"
                f"    Нужно: {', '.join(req_parts)}"
            )
            rows.append(
                [
                    (
                        f"{icon} {tmpl.name[:20]} (СЛ {dc})",
                        f"{CHAR_CB_PREFIX}craftdo:{char.id}:{cat}:{page}:{r_key}",
                    )
                ]
            )

        if total_pages > 1:
            nav: list[tuple[str, str]] = []
            if page > 0:
                nav.append(("◀️", f"{CHAR_CB_PREFIX}craft:{char.id}:{cat}:{page - 1}"))
            nav.append((f"{page + 1}/{total_pages}", f"{CHAR_CB_PREFIX}craft:{char.id}:{cat}:{page}"))
            if page + 1 < total_pages:
                nav.append(("▶️", f"{CHAR_CB_PREFIX}craft:{char.id}:{cat}:{page + 1}"))
            rows.append(nav)

        if crafted_recipe is not None:
            c_name, c_slot, c_idx = crafted_recipe
            q_row = [("🎒 В рюкзак: " + c_name[:14], f"{CHAR_CB_PREFIX}craftmove:{char.id}:{c_idx}:b")]
            if c_slot in ("weapon", "armor", "helmet", "clothing"):
                q_row.append(("⚔️ Сразу надеть", f"{CHAR_CB_PREFIX}craftmove:{char.id}:{c_idx}:e"))
            elif c_slot == "implant":
                q_row.append(("🧬 Установить", f"{CHAR_CB_PREFIX}impuse:{char.id}:s:{c_idx}:craft"))
            rows.append(q_row)

        rows.append(
            [
                ("📦 Схрон", f"{CHAR_CB_PREFIX}inv:{char.id}:s:0"),
                ("🪪 К персонажу", f"{CHAR_CB_PREFIX}view:{char.id}"),
            ]
        )
        return BotAction(
            text="\n".join(lines),
            keyboard_rows=rows,
            edit_current=edit_current,
            alert_text=alert_text,
        )

    def build_upgrade_item_action(
        self,
        char: Character,
        item_idx: int,
        alert_text: str | None = None,
    ) -> BotAction:
        stash_items = char.stash_items
        if not (0 <= item_idx < len(stash_items)):
            return self.build_inventory_action(char, bucket="stash", page=0, edit_current=True)
        target = stash_items[item_idx]
        cat = "weapon" if target.slot in ("weapon", "mag") else ("armor" if target.slot in ("armor", "helmet") else "")
        opts = UPGRADE_OPTIONS.get(cat, ())
        if target.slot == "mag":
            opts = tuple(o for o in opts if o[0] == "up_mag")

        # Exclude target item's own tags when displaying available upgrade materials
        avail: dict[str, int] = {}
        for i, it in enumerate(stash_items):
            if i == item_idx:
                continue
            q = max(1, it.qty)
            for mat, amt in get_item_material_units(it).items():
                avail[mat] = avail.get(mat, 0) + amt * q

        lines = [
            f"🛠 <b>Улучшение: {html.escape(target.name)}</b>",
            "<i>Используются материалы только из 📦 Схрона (проверка 1d20 + Интеллект ≥ 12).</i>",
            "",
        ]
        rows: list[list[tuple[str, str]]] = []
        for up_key, up_label, reqs in opts:
            installed = up_key in target.upgrades
            if up_key == "up_mag" and target.max_ammo <= 0:
                continue
            can_up = (not installed) and all(avail.get(m, 0) >= need for m, need in reqs.items())
            icon = "✅" if installed else ("🛠" if can_up else "🔒")
            req_parts = [f"#{html.escape(m)} {avail.get(m, 0)}/{need}" for m, need in reqs.items()]
            status_s = " <b>[Установлено]</b>" if installed else ""
            lines.append(f"{icon} <b>{html.escape(up_label)}</b>{status_s}\n    Нужно: {', '.join(req_parts)}")
            if not installed:
                rows.append(
                    [
                        (
                            f"{icon} {up_label[:28]}",
                            f"{CHAR_CB_PREFIX}updo:{char.id}:{item_idx}:{up_key}",
                        )
                    ]
                )

        rows.append([("⬅️ К предмету", f"{CHAR_CB_PREFIX}invitem:{char.id}:s:{item_idx}")])
        return BotAction(
            text="\n".join(lines),
            keyboard_rows=rows,
            edit_current=True,
            alert_text=alert_text,
        )

    def build_ship_action(
        self,
        char: Character,
        alert_text: str | None = None,
        edit_current: bool = True,
    ) -> BotAction:
        if not char.has_ship:
            return BotAction(
                text="🚀 У этого персонажа нет доступа к космическому корвету.",
                alert_text="Нет доступа к кораблю",
            )
        ship = parse_ship_data(char.ship_data)
        hull = int(ship["hull_level"])
        hull_cfg = SHIP_HULL_LEVELS[hull]
        unlocked = int(hull_cfg["slots"])
        base_armor = int(hull_cfg["armor"])
        base_shield = int(hull_cfg["shield"])
        slots = list(ship["slots"])  # type: ignore[arg-type]

        reactor_bonus = 0
        has_medbay = False
        has_workshop = False
        workshop_lvl = 0
        has_cargo = False
        has_armory = False
        mod_map = {m[0]: m for m in SHIP_MODULES}
        for s in slots[:unlocked]:
            if isinstance(s, dict) and not s.get("broken"):
                k = str(s.get("key"))
                lvl = int(s.get("level", 1))
                if k == "reactor":
                    reactor_bonus += {1: 30, 2: 60, 3: 100}.get(lvl, 30)
                elif k == "medbay":
                    has_medbay = True
                elif k == "workshop":
                    has_workshop = True
                    workshop_lvl = max(workshop_lvl, lvl)
                elif k == "cargo":
                    has_cargo = True
                elif k == "armory":
                    has_armory = True

        ascii_map = render_corvette_ascii(ship)
        lines = [
            f"<pre>{html.escape(ascii_map)}</pre>",
            f"🚀 <b>{html.escape(str(ship['name']))}</b> — Корпус <b>Ур. {hull}/3</b>",
            f"🛡 Броня: <b>{base_armor}</b> | ⚡ Щиты: <b>{base_shield + reactor_bonus}</b> | 💰 <b>{char.credits} кр.</b>",
            "",
            "<b>Отсеки корвета:</b>",
        ]
        slot_btns: list[tuple[str, str]] = []
        for idx in range(SHIP_MAX_SLOTS):
            if idx >= unlocked:
                need_hull = 2 if idx == 3 else 3
                lines.append(f"  {idx + 1}. 🔒 <i>Закрыт (нужен Корпус Ур. {need_hull})</i>")
                continue
            s = slots[idx]
            if not isinstance(s, dict):
                lines.append(f"  {idx + 1}. <i>[Пусто — можно построить]</i>")
                slot_btns.append((f"➕ Слот {idx + 1}", f"{CHAR_CB_PREFIX}shipslot:{char.id}:{idx}"))
            else:
                k = str(s.get("key"))
                lvl = int(s.get("level", 1))
                mod = mod_map.get(k)
                title = mod[2] if mod else k
                desc = mod[3] if mod else ""
                broken_badge = " ⚠️ <b>[НЕ РАБОТАЕТ]</b>" if s.get("broken") else ""
                lines.append(f"  {idx + 1}. <b>{html.escape(title)} (Ур. {lvl}/3)</b>{broken_badge} — <i>{html.escape(desc)}</i>")
                btn_icon = "🔧" if s.get("broken") else "⚙️"
                slot_btns.append((f"{btn_icon} {idx + 1}. {title[:12]}", f"{CHAR_CB_PREFIX}shipslot:{char.id}:{idx}"))

        rows: list[list[tuple[str, str]]] = []
        for i in range(0, len(slot_btns), 2):
            rows.append(slot_btns[i : i + 2])

        action_row: list[tuple[str, str]] = []
        if has_medbay:
            action_row.append(("💉 Лечиться (Медблок)", f"{CHAR_CB_PREFIX}shipheal:{char.id}"))
        if has_workshop:
            action_row.append(("🔨 Верстак", f"{CHAR_CB_PREFIX}craft:{char.id}:meds:0"))
            if workshop_lvl >= 2:
                action_row.append(("🔧 Ремонт (#металл×1)", f"{CHAR_CB_PREFIX}shipwsrepair:{char.id}"))
        if has_cargo:
            action_row.append(("📦 Трюм (Схрон)", f"{CHAR_CB_PREFIX}inv:{char.id}:s:0"))
        if has_armory:
            action_row.append(("⚔️ Оружейная", f"{CHAR_CB_PREFIX}inv:{char.id}:e:0"))
        if action_row:
            rows.append(action_row[:2])
            if len(action_row) > 2:
                rows.append(action_row[2:])

        if hull < 3:
            nxt = hull + 1
            ncfg = SHIP_HULL_LEVELS[nxt]
            mats_s = ", ".join(f"#{m} ×{v}" for m, v in dict(ncfg["mats"]).items())  # type: ignore[arg-type]
            lines.append("")
            lines.append(
                f"⬆️ <b>Улучшение корпуса до Ур. {nxt}:</b> {ncfg['credits']} кр., {mats_s}"
            )
            rows.append([(f"⬆️ Улучшить корпус (Ур. {nxt})", f"{CHAR_CB_PREFIX}shiphull:{char.id}")])

        rows.append(
            [
                ("✏️ Название", f"{CHAR_CB_PREFIX}shiprename:{char.id}"),
                ("🪪 К персонажу", f"{CHAR_CB_PREFIX}view:{char.id}"),
            ]
        )
        return BotAction(
            text="\n".join(lines),
            keyboard_rows=rows,
            edit_current=edit_current,
            alert_text=alert_text,
        )

    def build_implants_action(
        self,
        char: Character,
        use_medbay: bool = False,
        alert_text: str | None = None,
        edit_current: bool = True,
    ) -> BotAction:
        con = char.stats.get("Телосложение", 0)
        slot_lim = get_implant_slots_limit(con)
        cha = get_effective_charisma(char)
        cur_imp = list(char.implants)
        med_lvl = 0
        if char.has_ship:
            ship = parse_ship_data(char.ship_data)
            med_lvl = max(
                (int(s.get("level", 1)) for s in ship["slots"] if isinstance(s, dict) and s.get("key") == "medbay"),  # type: ignore[union-attr]
                default=0,
            )
        lines = [
            f"🧬 <b>Импланты — {html.escape(char.name)}</b>",
            f"Кибернагрузка: <b>{len(cur_imp)}/{slot_lim}</b> слотов (Тел {con:+d}) | 💰 {char.credits} кр.",
            f"<i>Режим: {'🏥 Медблок Корвета (#медицина ×2 или 50% цены, СЛ 12)' if use_medbay else '🩺 Хирург в магазине (+10% за каждый имплант)'}</i>",
            "",
        ]
        if cur_imp:
            lines.append("<b>Установлено:</b>")
            for k in cur_imp:
                nm, zk, _, desc, _ = IMPLANTS_CATALOG[k]
                lines.append(f"• {IMPLANT_ZONES[zk]}: <b>{html.escape(nm)}</b> — {html.escape(desc)}")
        else:
            lines.append("<i>Установленных имплантов нет.</i>")
        lines.append("")
        lines.append("<b>Каталог имплантов:</b>")

        rows: list[list[tuple[str, str]]] = []
        if med_lvl >= 2:
            rows.append([
                (
                    f"{'✅ ' if not use_medbay else ''}🩺 Хирург",
                    f"{CHAR_CB_PREFIX}implants:{char.id}:0",
                ),
                (
                    f"{'✅ ' if use_medbay else ''}🏥 Медблок (50%/#мед×2)",
                    f"{CHAR_CB_PREFIX}implants:{char.id}:1",
                ),
            ])
        for k, (nm, zk, base_p, desc, _) in IMPLANTS_CATALOG.items():
            full_p = calc_implant_surgeon_price(base_p, cha, len(cur_imp))
            eff_p = max(1, round(full_p * 0.5)) if use_medbay else full_p
            if k in cur_imp:
                rows.append([(f"🗑 Удалить: {nm}", f"{CHAR_CB_PREFIX}imprem:{char.id}:{k}:{1 if use_medbay else 0}")])
            else:
                lines.append(f"• {IMPLANT_ZONES[zk]} — <b>{html.escape(nm)}</b> ({eff_p} кр.): {html.escape(desc)}")
                rows.append([(f"➕ {nm} ({eff_p} кр.)", f"{CHAR_CB_PREFIX}impinst:{char.id}:{k}:{1 if use_medbay else 0}")])
        for bucket_name, b_code, b_lbl in (("stash", "s", "Схрон"), ("backpack", "b", "Рюкзак")):
            for idx, st_it in enumerate(char.get_bucket_items(bucket_name)):
                imp_k = get_implant_key_from_item(st_it)
                if imp_k is not None and imp_k not in cur_imp:
                    rows.append([
                        (
                            f"🧬 Установить ({b_lbl}): {st_it.name[:16]}",
                            f"{CHAR_CB_PREFIX}impuse:{char.id}:{b_code}:{idx}:imp",
                        )
                    ])
        rows.append([("🪪 К персонажу", f"{CHAR_CB_PREFIX}view:{char.id}")])
        return BotAction(text="\n".join(lines), keyboard_rows=rows, edit_current=edit_current, alert_text=alert_text)

    def build_mech_action(
        self,
        char: Character,
        alert_text: str | None = None,
        edit_current: bool = True,
    ) -> BotAction:
        mech = parse_mech_data(char.mech_data)
        eff = get_mech_effective_stats(char, mech)
        lines = [f"🤖 <b>Ангар меха — {html.escape(char.name)}</b> (💰 {char.credits} кр.)", ""]
        if eff is None:
            lines.append("<i>Шасси не установлено. Установите Корпус, чтобы собрать экзоскелет или мех.</i>")
        else:
            cls_lbl = {"exo": "Экзоскелет", "suit": "Боевой костюм", "light_mech": "Лёгкий мех"}.get(
                str(eff["mech_class"]), "Мех"
            )
            lines.extend([
                f"Класс: <b>{cls_lbl}</b> «{html.escape(str(eff['name']))}»",
                f"❤️ HP корпуса: <b>{eff['hp']}/{eff['max_hp']}</b> | 🛡 КЗ: <b>{eff['kz']}</b> (ПБ {eff['pb']}/{eff['max_pb']})",
                f"💪 Сила в мехе: <b>{int(eff['str']):+d}</b> | ⚡ Реакция: <b>{int(eff['rea']):+d}</b>",
            ])
        lines.append("")
        rows: list[list[tuple[str, str]]] = []
        slot_btns: list[tuple[str, str]] = []
        for sk, slbl in MECH_SLOTS:
            mk = str(mech.get(sk) or "")
            m_title = MECH_MODULES[mk][1] if mk in MECH_MODULES else "Пусто"
            lines.append(f"• {slbl}: <b>{html.escape(m_title)}</b>")
            slot_btns.append((slbl, f"{CHAR_CB_PREFIX}mechslot:{char.id}:{sk}"))
        for i in range(0, len(slot_btns), 2):
            rows.append(slot_btns[i : i + 2])
        if eff is not None and (int(eff["hp"]) < int(eff["max_hp"]) or int(eff["pb"]) < int(eff["max_pb"])):
            rep_row = [("🔧 Починить в поле (#мет×3, #тит×1, #эл×1)", f"{CHAR_CB_PREFIX}mechrepair:{char.id}:0")]
            if char.has_ship:
                rep_row.append(("🚀 Мастерская корвета (#мет×2, #эл×1)", f"{CHAR_CB_PREFIX}mechrepair:{char.id}:1"))
            rows.append(rep_row)
        rows.append([("🪪 К персонажу", f"{CHAR_CB_PREFIX}view:{char.id}")])
        return BotAction(text="\n".join(lines), keyboard_rows=rows, edit_current=edit_current, alert_text=alert_text)

    def build_mech_slot_action(
        self,
        char: Character,
        slot_key: str,
        alert_text: str | None = None,
        edit_current: bool = True,
    ) -> BotAction:
        cha = get_effective_charisma(char)
        mech = parse_mech_data(char.mech_data)
        slbl = dict(MECH_SLOTS).get(slot_key, slot_key)
        lines = [f"🤖 <b>Слот меха: {slbl}</b> (💰 {char.credits} кр.)", ""]
        rows: list[list[tuple[str, str]]] = []
        cur_k = str(mech.get(slot_key) or "")
        for mk, (sk, title, _, base_p, _, desc) in MECH_MODULES.items():
            if sk != slot_key:
                continue
            price = calc_shop_buy_price(base_p, cha)
            mark = "✅ " if mk == cur_k else ""
            lines.append(f"• {mark}<b>{html.escape(title)}</b> ({price} кр.) — {html.escape(desc)}")
            if mk != cur_k:
                rows.append([(f"Установить {title} ({price} кр.)", f"{CHAR_CB_PREFIX}mechmod:{char.id}:{mk}")])
        rows.append([("⬅️ Назад к меху", f"{CHAR_CB_PREFIX}mech:{char.id}")])
        return BotAction(text="\n".join(lines), keyboard_rows=rows, edit_current=edit_current, alert_text=alert_text)

    def build_ship_slot_action(
        self,
        char: Character,
        slot_idx: int,
        alert_text: str | None = None,
    ) -> BotAction:
        if not char.has_ship:
            return BotAction(text="🚀 Нет доступа к кораблю.", alert_text="Нет доступа")
        ship = parse_ship_data(char.ship_data)
        hull = int(ship["hull_level"])
        unlocked = int(SHIP_HULL_LEVELS[hull]["slots"])
        if not (0 <= slot_idx < unlocked):
            return self.build_ship_action(char, alert_text="Слот закрыт!")
        slots = list(ship["slots"])  # type: ignore[arg-type]
        cur = slots[slot_idx]
        avail = get_stash_materials(char)
        rows: list[list[tuple[str, str]]] = []

        if cur is None:
            lines = [
                f"🏗 <b>Слот корвета #{slot_idx + 1} (пусто)</b>",
                f"💰 Баланс: <b>{char.credits} кр.</b> | Выберите отсек (материалы из 📦 Схрона):",
                "",
            ]
            for m_key, _, title, desc, cred, reqs in SHIP_MODULES:
                if m_key in ("bridge", "palimpsest"):
                    continue
                can = char.credits >= cred and all(avail.get(m, 0) >= n for m, n in reqs.items())
                icon = "✅" if can else "🔒"
                req_s = ", ".join(f"#{m} {avail.get(m, 0)}/{n}" for m, n in reqs.items())
                lines.append(f"{icon} <b>{html.escape(title)}</b> — {cred} кр., {req_s}\n    <i>{html.escape(desc)}</i>")
                rows.append([(f"{icon} Построить: {title[:22]}", f"{CHAR_CB_PREFIX}shipbuild:{char.id}:{slot_idx}:{m_key}")])
        else:
            m_key = str(cur["key"])  # type: ignore[index]
            lvl = int(cur.get("level", 1))  # type: ignore[union-attr]
            mod = next((m for m in SHIP_MODULES if m[0] == m_key), None)
            title = mod[2] if mod else m_key
            desc = mod[3] if mod else ""
            lines = [
                f"⚙️ <b>Слот #{slot_idx + 1}: {html.escape(title)} (Ур. {lvl}/3)</b>",
                f"<i>{html.escape(desc)}</i>",
                f"💰 Баланс: <b>{char.credits} кр.</b>",
            ]
            if cur.get("broken"):
                req_mats = dict(mod[5]) if mod is not None else {"транс_материя": 1}
                can_fix = all(avail.get(m, 0) >= n for m, n in req_mats.items())
                fix_icon = "✅" if can_fix else "🔒"
                req_s = ", ".join(f"#{m} {avail.get(m, 0)}/{n}" for m, n in req_mats.items())
                lines.append("")
                lines.append("⚠️ <b>Состояние: Не работает</b>")
                lines.append(f"🔧 <b>Починка:</b> {req_s}")
                rows.append([(f"{fix_icon} Починить ({req_s})", f"{CHAR_CB_PREFIX}shipmodfix:{char.id}:{slot_idx}")])
            elif lvl < 3 and mod is not None:
                nxt = lvl + 1
                cred_cost = mod[4] * nxt
                mat_reqs = {m: v + (nxt - 1) for m, v in mod[5].items()}
                req_s = ", ".join(f"#{m} {avail.get(m, 0)}/{n}" for m, n in mat_reqs.items())
                lines.append("")
                lines.append(f"⬆️ <b>Улучшение до Ур. {nxt}:</b> {cred_cost} кр., {req_s}")
                rows.append([(f"⬆️ Улучшить до Ур. {nxt}", f"{CHAR_CB_PREFIX}shipmodup:{char.id}:{slot_idx}")])
            if slot_idx != 0 and m_key != "bridge":
                rows.append([("♻️ Разобрать / заменить отсек", f"{CHAR_CB_PREFIX}shipmoddel:{char.id}:{slot_idx}")])

        rows.append([("⬅️ Назад к кораблю", f"{CHAR_CB_PREFIX}ship:{char.id}")])
        return BotAction(
            text="\n".join(lines),
            keyboard_rows=rows,
            edit_current=True,
            alert_text=alert_text,
        )

    def show_character_list(self, user_id: int, page: int = 0, edit_current: bool = False) -> BotAction:
        chars = self.store.list_characters(user_id)
        if not chars:
            return BotAction(
                text="У вас пока нет персонажей.",
                keyboard_rows=[[("➕ Создать персонажа", f"{CHAR_CB_PREFIX}new")]],
                edit_current=edit_current,
            )

        total_pages = max(1, (len(chars) + _CHARS_PER_PAGE - 1) // _CHARS_PER_PAGE)
        page = max(0, min(page, total_pages - 1))
        chunk = chars[page * _CHARS_PER_PAGE : (page + 1) * _CHARS_PER_PAGE]

        lines = [f"👥 <b>Ваши персонажи ({len(chars)}):</b>", ""]
        rows: list[list[tuple[str, str]]] = []
        for c in chunk:
            mark = "✅ " if c.is_active else ""
            lines.append(
                f"• {mark}<b>{html.escape(c.name)}</b> — ❤️ {c.hp}/{c.max_hp} | 💰 {c.credits} кр."
            )
            rows.append([(f"{mark}{c.name}", f"{CHAR_CB_PREFIX}switch:{c.id}")])

        nav_row: list[tuple[str, str]] = []
        if page > 0:
            nav_row.append(("◀️ Назад", f"{CHAR_CB_PREFIX}list:{page - 1}"))
        if page + 1 < total_pages:
            nav_row.append(("Вперёд ▶️", f"{CHAR_CB_PREFIX}list:{page + 1}"))
        if nav_row:
            rows.append(nav_row)

        rows.append([("➕ Новый персонаж", f"{CHAR_CB_PREFIX}new")])
        return BotAction(
            text="\n".join(lines),
            keyboard_rows=rows,
            edit_current=edit_current,
        )

    def _prompt_for_step(self, step: str) -> BotAction:
        if step == "age":
            return BotAction(
                text="🎂 <b>Шаг 2/6 — Возраст</b>\nВведите возраст персонажа (например: <code>27</code>):",
                keyboard_rows=self._wizard_keyboard(skippable=True),
            )
        if step == "height":
            return BotAction(
                text="📏 <b>Шаг 3/6 — Рост</b>\nВведите рост персонажа (например: <code>182 см</code>):",
                keyboard_rows=self._wizard_keyboard(skippable=True),
            )
        if step == "summary":
            return BotAction(
                text=(
                    "📝 <b>Шаг 4/6 — Информационная сводка</b>\n"
                    "Опишите внешность, характер, профессию или предысторию:"
                ),
                keyboard_rows=self._wizard_keyboard(skippable=True),
            )
        if step == "stats":
            return BotAction(
                text=(
                    "📊 <b>Шаг 5/6 — Характеристики</b>\n"
                    f"Распределите до <b>+{STAT_POINTS_LIMIT} очков</b> (каждая от <code>{STAT_MIN}</code> до <code>+{STAT_MAX}</code>).\n"
                    f"Порядок: <b>{', '.join(STAT_NAMES)}</b>\n\n"
                    "Например: <code>2 1 2 -1 1</code> (или <code>1 1 1 1 1</code>)\n"
                    "<i>Если пропустить — все характеристики будут по 0.</i>"
                ),
                keyboard_rows=self._wizard_keyboard(skippable=True),
            )
        return BotAction(
            text=(
                "🖼 <b>Шаг 6/6 — Фотография</b>\n"
                "Отправьте картинку/портрет персонажа в этот чат (как фото), "
                "или нажмите «Пропустить»."
            ),
            keyboard_rows=self._wizard_keyboard(skippable=True),
        )

    def _finish_creation(self, user_id: int, session: WizardSession) -> BotAction:
        d = session.data
        char = self.store.create_character(
            user_id=user_id,
            name=d["name"],
            age=d.get("age", ""),
            height=d.get("height", ""),
            summary=d.get("summary", ""),
            stats=d.get("stats", default_stats()),
            photo_file_id=d.get("photo_file_id"),
        )
        self.sessions.pop(user_id, None)
        action = self.build_character_action(char)
        action.text = "✅ <b>Персонаж создан!</b>\n\n" + action.text
        return action

    def handle_user_input(
        self,
        user_id: int,
        text: str | None = None,
        photo_file_id: str | None = None,
    ) -> BotAction | None:
        session = self.sessions.get(user_id)
        if session is None:
            return None

        clean_text = (text or "").strip()

        if session.mode == "create":
            step = session.step
            if step == "name":
                if not clean_text:
                    return BotAction(
                        text="⚠️ Введите имя персонажа текстом:",
                        keyboard_rows=self._wizard_keyboard(skippable=False),
                    )
                session.data["name"] = clean_text
                session.step = "age"
                return self._prompt_for_step("age")
            if step == "age":
                if not clean_text:
                    return BotAction(
                        text="⚠️ Введите возраст текстом или нажмите «Пропустить».",
                        keyboard_rows=self._wizard_keyboard(skippable=True),
                    )
                session.data["age"] = clean_text
                session.step = "height"
                return self._prompt_for_step("height")
            if step == "height":
                if not clean_text:
                    return BotAction(
                        text="⚠️ Введите рост текстом или нажмите «Пропустить».",
                        keyboard_rows=self._wizard_keyboard(skippable=True),
                    )
                session.data["height"] = clean_text
                session.step = "summary"
                return self._prompt_for_step("summary")
            if step == "summary":
                if not clean_text:
                    return BotAction(
                        text="⚠️ Введите сводку текстом или нажмите «Пропустить».",
                        keyboard_rows=self._wizard_keyboard(skippable=True),
                    )
                session.data["summary"] = clean_text
                session.step = "stats"
                return self._prompt_for_step("stats")
            if step == "stats":
                try:
                    session.data["stats"] = parse_stats_input(clean_text)
                except CharacterError as exc:
                    return BotAction(
                        text=f"⚠️ {exc}",
                        keyboard_rows=self._wizard_keyboard(skippable=True),
                    )
                session.step = "photo"
                return self._prompt_for_step("photo")
            if step == "photo":
                if not photo_file_id:
                    return BotAction(
                        text="⚠️ Отправьте изображение как фото, или нажмите «Пропустить».",
                        keyboard_rows=self._wizard_keyboard(skippable=True),
                    )
                session.data["photo_file_id"] = photo_file_id
                return self._finish_creation(user_id, session)

        # Inventory add / item edit modes
        if session.mode == "inv_add":
            char_id = int(session.data["char_id"])
            bucket = str(session.data.get("bucket", "backpack"))
            cancel_kb = [[("❌ Отмена", f"{CHAR_CB_PREFIX}wiz:cancel")]]
            if not clean_text:
                return BotAction(text="⚠️ Введите название предмета:", keyboard_rows=cancel_kb)
            parts = [p.strip() for p in clean_text.split("|")]
            item_name = parts[0]
            if not item_name:
                return BotAction(text="⚠️ Название не может быть пустым.", keyboard_rows=cancel_kb)
            qty = 1
            price = 0
            tags: tuple[str, ...] = ()
            try:
                if len(parts) >= 2 and parts[1]:
                    qty = max(1, int(parts[1]))
                if len(parts) >= 3 and parts[2]:
                    price = max(0, int(parts[2]))
            except ValueError:
                return BotAction(
                    text="⚠️ Количество и цена должны быть числами (пр.: <code>Аптечка | 2 | 35</code>).",
                    keyboard_rows=cancel_kb,
                )
            if len(parts) >= 4 and parts[3]:
                tags = tuple(t.strip().lstrip("#") for t in re.split(r"[,;\s]+", parts[3]) if t.strip())
            updated = self.store.add_inventory_item(
                user_id,
                char_id,
                InventoryItem(name=item_name, qty=qty, price=price, tags=tags),
                bucket=bucket,
            )
            self.sessions.pop(user_id, None)
            if updated is None:
                return BotAction(text="⚠️ Персонаж не найден.")
            return self.build_inventory_action(updated, bucket=bucket, page=0, edit_current=False)

        if session.mode == "ship_rename":
            char_id = int(session.data["char_id"])
            updated = self.store.rename_ship(user_id, char_id, clean_text)
            self.sessions.pop(user_id, None)
            if updated is None:
                return BotAction(text="⚠️ Корабль не найден.")
            return self.build_ship_action(updated, alert_text="✏️ Название обновлено!", edit_current=False)

        if session.mode == "inv_add_weapon":
            char_id = int(session.data["char_id"])
            cancel_kb = [[("❌ Отмена", f"{CHAR_CB_PREFIX}wiz:cancel")]]
            parts = [p.strip() for p in clean_text.split("|")]
            w_name = parts[0] if parts else ""
            if not w_name:
                return BotAction(text="⚠️ Укажите название оружия:", keyboard_rows=cancel_kb)
            try:
                atk = normalize_attack_expr(parts[1]) if len(parts) >= 2 and parts[1] else "0"
                dmg = normalize_damage_expr(parts[2]) if len(parts) >= 3 and parts[2] else ""
                max_ammo = int(parts[3]) if len(parts) >= 4 and parts[3] else 0
                price = max(0, int(parts[4])) if len(parts) >= 5 and parts[4] else 0
            except (ValueError, CharacterError) as exc:
                return BotAction(
                    text=f"⚠️ {exc}\nПример: <code>АК-74 | +1 | 1d8+1 | 30 | 280</code>",
                    keyboard_rows=cancel_kb,
                )
            updated = self.store.add_inventory_item(
                user_id,
                char_id,
                InventoryItem(
                    name=w_name,
                    price=price,
                    slot="weapon",
                    attack_expr=atk,
                    damage_expr=dmg,
                    ammo=max(0, max_ammo),
                    max_ammo=max(0, max_ammo),
                    burst_cost=3,
                    auto_cost=8 if "пулем" in w_name.lower() else 6,
                ),
                bucket="equipment",
            )
            self.sessions.pop(user_id, None)
            if updated is None:
                return BotAction(text="⚠️ Персонаж не найден.")
            return self.build_inventory_action(updated, bucket="equipment", page=0, edit_current=False)

        if session.mode == "inv_add_gear":
            char_id = int(session.data["char_id"])
            slot = str(session.data.get("slot", "armor"))
            cancel_kb = [[("❌ Отмена", f"{CHAR_CB_PREFIX}wiz:cancel")]]
            parts = [p.strip() for p in clean_text.split("|")]
            g_name = parts[0] if parts else ""
            if not g_name:
                return BotAction(text="⚠️ Укажите название:", keyboard_rows=cancel_kb)
            armor_def = parts[1] if len(parts) >= 2 else ""
            armor_kz = parse_armor_kz(armor_def) if slot in ("armor", "helmet") else 0
            try:
                price = max(0, int(parts[2])) if len(parts) >= 3 and parts[2] else 0
                extra_num = max(0, int(parts[3])) if len(parts) >= 4 and parts[3] else 0
            except ValueError:
                return BotAction(
                    text="⚠️ Цена и параметры должны быть числами (пр.: <code>Бронежилет | КЗ 4 | 170 | 12</code>).",
                    keyboard_rows=cancel_kb,
                )
            rig_slots = min(6, extra_num) if slot == "clothing" else 0
            max_dur = (
                extra_num
                if (slot in ("armor", "helmet") and extra_num > 0)
                else (armor_kz * 3 if armor_kz > 0 else 0)
            )
            updated = self.store.add_inventory_item(
                user_id,
                char_id,
                InventoryItem(
                    name=g_name,
                    price=price,
                    slot=slot,
                    armor_def=armor_def,
                    armor_kz=armor_kz,
                    durability=max_dur,
                    max_durability=max_dur,
                    rig_slots=rig_slots,
                    rig_items=tuple(None for _ in range(rig_slots)),
                ),
                bucket="equipment",
            )
            self.sessions.pop(user_id, None)
            if updated is None:
                return BotAction(text="⚠️ Персонаж не найден.")
            return self.build_inventory_action(updated, bucket="equipment", page=0, edit_current=False)

        if session.mode == "armor_hit":
            char_id = int(session.data["char_id"])
            cancel_kb = [[("❌ Отмена", f"{CHAR_CB_PREFIX}wiz:cancel")]]
            try:
                dmg = max(0, int(clean_text))
            except ValueError:
                return BotAction(text="⚠️ Введите целое число урона (например: <code>7</code>):", keyboard_rows=cancel_kb)
            ok, msg, updated = self.store.apply_incoming_damage_with_armor(user_id, char_id, dmg)
            self.sessions.pop(user_id, None)
            if not ok or updated is None:
                return BotAction(text=f"⚠️ {msg}")
            return BotAction(
                text=msg,
                keyboard_rows=[
                    [
                        ("🛡 Ещё удар", f"{CHAR_CB_PREFIX}armorhit:{char_id}"),
                        ("🪪 К персонажу", f"{CHAR_CB_PREFIX}view:{char_id}"),
                    ]
                ],
            )

        if session.mode == "inv_add_mag":
            char_id = int(session.data["char_id"])
            bucket = str(session.data.get("bucket", "backpack"))
            rig_idx = session.data.get("rig_idx")
            slot_idx = session.data.get("slot_idx")
            cancel_kb = [[("❌ Отмена", f"{CHAR_CB_PREFIX}wiz:cancel")]]
            parts = [p.strip() for p in clean_text.split("|")]
            m_name = parts[0] if parts else ""
            if not m_name:
                return BotAction(text="⚠️ Укажите название магазина:", keyboard_rows=cancel_kb)
            try:
                max_ammo = max(1, int(parts[1])) if len(parts) >= 2 and parts[1] else 30
                cur_ammo = max(0, min(max_ammo, int(parts[2]))) if len(parts) >= 3 and parts[2] else max_ammo
                price = max(0, int(parts[3])) if len(parts) >= 4 and parts[3] else 25
            except ValueError:
                return BotAction(
                    text="⚠️ Формат: <code>Название | ёмкость | заряжено | цена</code>\nПример: <code>Магазин АК-74 | 30 | 30 | 35</code>",
                    keyboard_rows=cancel_kb,
                )
            mag = InventoryItem(
                name=m_name,
                price=price,
                slot="mag",
                ammo=cur_ammo,
                max_ammo=max_ammo,
            )
            self.sessions.pop(user_id, None)
            if rig_idx is not None and slot_idx is not None:
                ok, _, updated = self.store.add_new_item_to_rig(
                    user_id, char_id, int(rig_idx), int(slot_idx), mag
                )
                if not ok or updated is None:
                    return BotAction(text="⚠️ Не удалось добавить магазин в слот.")
                return self.build_inventory_item_action(updated, "equipment", int(rig_idx))
            updated = self.store.add_inventory_item(user_id, char_id, mag, bucket=bucket)
            if updated is None:
                return BotAction(text="⚠️ Персонаж не найден.")
            return self.build_inventory_action(updated, bucket=bucket, page=0, edit_current=False)

        if session.mode == "mag_load":
            char_id = int(session.data["char_id"])
            bucket = str(session.data.get("bucket", "backpack"))
            item_idx = int(session.data.get("item_idx", 0))
            rig_idx = session.data.get("rig_idx")
            slot_idx = session.data.get("slot_idx")
            cancel_kb = [[("❌ Отмена", f"{CHAR_CB_PREFIX}wiz:cancel")]]
            ok, msg, updated = self.store.load_magazine_ammo(
                user_id,
                char_id,
                clean_text,
                bucket=bucket,
                item_idx=item_idx,
                rig_idx=int(rig_idx) if rig_idx is not None else None,
                slot_idx=int(slot_idx) if slot_idx is not None else None,
            )
            if not ok or updated is None:
                return BotAction(text=f"⚠️ {msg}", keyboard_rows=cancel_kb)
            self.sessions.pop(user_id, None)
            if rig_idx is not None:
                act = self.build_inventory_item_action(updated, "equipment", int(rig_idx))
                act.edit_current = False
                return act
            act = self.build_inventory_item_action(updated, bucket, item_idx)
            act.edit_current = False
            return act

        if session.mode == "inv_edit":
            char_id = int(session.data["char_id"])
            bucket = str(session.data.get("bucket", "backpack"))
            item_idx = int(session.data["item_idx"])
            field_name = session.step
            cancel_kb = [[("❌ Отмена", f"{CHAR_CB_PREFIX}wiz:cancel")]]
            char = self.store.get_character(user_id, char_id)
            bucket_items = char.get_bucket_items(bucket) if char else ()
            if char is None or not (0 <= item_idx < len(bucket_items)):
                self.sessions.pop(user_id, None)
                return BotAction(text="⚠️ Предмет не найден.")
            old_item = bucket_items[item_idx]

            if field_name == "name":
                if not clean_text:
                    return BotAction(text="⚠️ Название не может быть пустым.", keyboard_rows=cancel_kb)
                updated = self.store.update_inventory_item(
                    user_id, char_id, item_idx, bucket=bucket, name=clean_text
                )
            elif field_name == "qty":
                try:
                    new_qty = apply_numeric_change(old_item.qty, clean_text, minimum=1, maximum=9999)
                except CharacterError as exc:
                    return BotAction(text=f"⚠️ {exc}", keyboard_rows=cancel_kb)
                updated = self.store.update_inventory_item(
                    user_id, char_id, item_idx, bucket=bucket, qty=new_qty
                )
            elif field_name == "price":
                try:
                    new_price = apply_numeric_change(old_item.price, clean_text, minimum=0)
                except CharacterError as exc:
                    return BotAction(text=f"⚠️ {exc}", keyboard_rows=cancel_kb)
                updated = self.store.update_inventory_item(
                    user_id, char_id, item_idx, bucket=bucket, price=new_price
                )
            elif field_name == "attack":
                try:
                    atk = normalize_attack_expr(clean_text)
                except CharacterError as exc:
                    return BotAction(text=f"⚠️ {exc}", keyboard_rows=cancel_kb)
                updated = self.store.update_inventory_item(
                    user_id, char_id, item_idx, bucket=bucket, attack_expr=atk
                )
            elif field_name == "damage":
                try:
                    dmg = normalize_damage_expr(clean_text)
                except CharacterError as exc:
                    return BotAction(text=f"⚠️ {exc}", keyboard_rows=cancel_kb)
                updated = self.store.update_inventory_item(
                    user_id, char_id, item_idx, bucket=bucket, damage_expr=dmg
                )
            elif field_name == "ammo":
                if "/" in clean_text:
                    cur_s, _, max_s = clean_text.partition("/")
                    try:
                        cur_v = max(0, int(cur_s.strip()))
                        max_v = max(0, int(max_s.strip()))
                    except ValueError:
                        return BotAction(
                            text="⚠️ Формат: <code>12/30</code> или <code>+5</code> / <code>-3</code>.",
                            keyboard_rows=cancel_kb,
                        )
                    updated = self.store.update_inventory_item(
                        user_id, char_id, item_idx, bucket=bucket, ammo=cur_v, max_ammo=max_v
                    )
                else:
                    try:
                        max_lim = old_item.max_ammo if old_item.max_ammo > 0 else 9999
                        new_ammo = apply_numeric_change(old_item.ammo, clean_text, minimum=0, maximum=max_lim)
                    except CharacterError as exc:
                        return BotAction(text=f"⚠️ {exc}", keyboard_rows=cancel_kb)
                    new_max = old_item.max_ammo if old_item.max_ammo > 0 else new_ammo
                    updated = self.store.update_inventory_item(
                        user_id, char_id, item_idx, bucket=bucket, ammo=new_ammo, max_ammo=new_max
                    )
            elif field_name == "armor_def":
                val = "" if clean_text == "-" else clean_text
                updated = self.store.update_inventory_item(
                    user_id, char_id, item_idx, bucket=bucket, armor_def=val
                )
            else:
                note_val = "" if clean_text == "-" else clean_text
                updated = self.store.update_inventory_item(
                    user_id, char_id, item_idx, bucket=bucket, note=note_val
                )

            self.sessions.pop(user_id, None)
            if updated is None:
                return BotAction(text="⚠️ Не удалось обновить предмет.")
            act = self.build_inventory_item_action(updated, bucket, item_idx)
            act.edit_current = False
            return act

        # Edit mode
        char_id = int(session.data["char_id"])
        char = self.store.get_character(user_id, char_id)
        if char is None:
            self.sessions.pop(user_id, None)
            return BotAction(text="⚠️ Персонаж не найден.")

        field_name = session.step
        cancel_kb = [[("❌ Отмена", f"{CHAR_CB_PREFIX}wiz:cancel")]]

        if field_name == "photo":
            if not photo_file_id:
                return BotAction(text="⚠️ Отправьте новое фото (не текстом).", keyboard_rows=cancel_kb)
            updated = self.store.update_field(user_id, char_id, "photo_file_id", photo_file_id)
        elif field_name == "stats":
            try:
                new_stats = parse_stats_input(clean_text)
            except CharacterError as exc:
                return BotAction(text=f"⚠️ {exc}", keyboard_rows=cancel_kb)
            updated = self.store.update_field(
                user_id, char_id, "stats_json", json.dumps(new_stats, ensure_ascii=False)
            )
        elif field_name == "hp":
            try:
                new_hp = apply_numeric_change(char.hp, clean_text, minimum=0, maximum=char.max_hp)
            except CharacterError as exc:
                return BotAction(text=f"⚠️ {exc}", keyboard_rows=cancel_kb)
            updated = self.store.update_field(user_id, char_id, "hp", new_hp)
        elif field_name == "max_hp":
            try:
                new_max = apply_numeric_change(char.max_hp, clean_text, minimum=1, maximum=9999)
            except CharacterError as exc:
                return BotAction(text=f"⚠️ {exc}", keyboard_rows=cancel_kb)
            updated = self.store.update_field(user_id, char_id, "max_hp", new_max)
            if updated and updated.hp > updated.max_hp:
                updated = self.store.update_field(user_id, char_id, "hp", updated.max_hp)
        elif field_name == "credits":
            try:
                new_credits = apply_numeric_change(char.credits, clean_text, minimum=0)
            except CharacterError as exc:
                return BotAction(text=f"⚠️ {exc}", keyboard_rows=cancel_kb)
            updated = self.store.update_field(user_id, char_id, "credits", new_credits)
        elif field_name in ("age", "height", "inventory"):
            val = "" if clean_text == "-" else clean_text
            updated = self.store.update_field(user_id, char_id, field_name, val)
        else:
            if not clean_text:
                return BotAction(text="⚠️ Значение не может быть пустым.", keyboard_rows=cancel_kb)
            updated = self.store.update_field(user_id, char_id, field_name, clean_text)

        self.sessions.pop(user_id, None)
        if updated is None:
            return BotAction(text="⚠️ Не удалось обновить персонажа.")
        return self.build_character_action(updated)

    def handle_callback(self, user_id: int, data: str) -> BotAction:
        payload = data[len(CHAR_CB_PREFIX) :]
        parts = payload.split(":")
        action = parts[0]

        if action == "new":
            return self.start_creation(user_id)

        if action == "wiz":
            sub = parts[1] if len(parts) > 1 else ""
            if sub == "cancel":
                self.sessions.pop(user_id, None)
                return BotAction(text="❌ Действие отменено.", edit_current=True)
            if sub == "skip":
                session = self.sessions.get(user_id)
                if session is None or session.mode != "create":
                    return BotAction(text="Нет активного создания персонажа.", alert_text="Сессия не найдена")
                next_map = {
                    "age": "height",
                    "height": "summary",
                    "summary": "stats",
                    "stats": "photo",
                }
                if session.step == "photo":
                    return self._finish_creation(user_id, session)
                next_step = next_map.get(session.step)
                if next_step:
                    session.step = next_step
                    return self._prompt_for_step(next_step)

        if action == "list":
            page = int(parts[1]) if len(parts) > 1 and parts[1].isdigit() else 0
            return self.show_character_list(user_id, page=page, edit_current=True)

        if action == "switch" and len(parts) >= 2:
            char = self.store.set_active_character(user_id, int(parts[1]))
            if char is None:
                return BotAction(text="⚠️ Персонаж не найден.", alert_text="Персонаж не найден")
            return self.build_character_action(char, edit_current=False)

        if action == "view" and len(parts) >= 2:
            char = self.store.get_character(user_id, int(parts[1]))
            if char is None:
                return BotAction(text="⚠️ Персонаж не найден.", alert_text="Персонаж не найден")
            return self.build_character_action(char, edit_current=True)

        if action == "roll" and len(parts) >= 3:
            char = self.store.get_character(user_id, int(parts[1]))
            stat_idx = int(parts[2])
            if char is None or not (0 <= stat_idx < len(STAT_NAMES)):
                return BotAction(text="⚠️ Персонаж не найден.", alert_text="Не найдено")
            return BotAction(text=format_stat_check_html(char, STAT_NAMES[stat_idx]))

        if action == "editmenu" and len(parts) >= 2:
            char = self.store.get_character(user_id, int(parts[1]))
            if char is None:
                return BotAction(text="⚠️ Персонаж не найден.", alert_text="Персонаж не найден")
            return BotAction(
                text=f"✏️ <b>Редактирование: {html.escape(char.name)}</b>\nВыберите поле:",
                keyboard_rows=self.build_edit_keyboard(char.id),
                edit_current=True,
            )

        if action == "edit" and len(parts) >= 3:
            char_id = int(parts[1])
            field_name = parts[2]
            char = self.store.get_character(user_id, char_id)
            if char is None or field_name not in _FIELD_PROMPTS:
                return BotAction(text="⚠️ Некорректное поле.", alert_text="Ошибка")
            self.sessions[user_id] = WizardSession(
                mode="edit",
                step=field_name,
                data={"char_id": char_id},
            )
            return BotAction(
                text=_FIELD_PROMPTS[field_name],
                keyboard_rows=[[("❌ Отмена", f"{CHAR_CB_PREFIX}wiz:cancel")]],
            )

        if action == "delask" and len(parts) >= 2:
            char = self.store.get_character(user_id, int(parts[1]))
            if char is None:
                return BotAction(text="⚠️ Персонаж не найден.", alert_text="Персонаж не найден")
            return BotAction(
                text=f"🗑 Удалить персонажа <b>{html.escape(char.name)}</b>?",
                keyboard_rows=[
                    [
                        ("✅ Да, удалить", f"{CHAR_CB_PREFIX}delok:{char.id}"),
                        ("❌ Отмена", f"{CHAR_CB_PREFIX}view:{char.id}"),
                    ]
                ],
                edit_current=True,
            )

        if action == "delok" and len(parts) >= 2:
            deleted = self.store.delete_character(user_id, int(parts[1]))
            if not deleted:
                return BotAction(text="⚠️ Персонаж уже удалён.", alert_text="Не найден")
            next_char = self.store.get_active_character(user_id)
            if next_char is None:
                return BotAction(
                    text="🗑 Персонаж удалён. Список персонажей пуст.",
                    keyboard_rows=[[("➕ Создать персонажа", f"{CHAR_CB_PREFIX}new")]],
                )
            action_res = self.build_character_action(next_char)
            action_res.text = "🗑 Персонаж удалён. Активный теперь:\n\n" + action_res.text
            return action_res

        if action == "inv" and len(parts) >= 2:
            char = self.store.get_character(user_id, int(parts[1]))
            bucket = _CODE_TO_BUCKET.get(parts[2], "backpack") if len(parts) >= 3 else "backpack"
            page = int(parts[3]) if len(parts) >= 4 and parts[3].isdigit() else 0
            if char is None:
                return BotAction(text="⚠️ Персонаж не найден.", alert_text="Не найден")
            return self.build_inventory_action(char, bucket=bucket, page=page, edit_current=True)

        if action == "invitem" and len(parts) >= 4:
            char = self.store.get_character(user_id, int(parts[1]))
            bucket = _CODE_TO_BUCKET.get(parts[2], "backpack")
            item_idx = int(parts[3])
            if char is None:
                return BotAction(text="⚠️ Персонаж не найден.", alert_text="Не найден")
            return self.build_inventory_item_action(char, bucket, item_idx)

        if action == "invmove" and len(parts) >= 5:
            char_id = int(parts[1])
            from_bucket = _CODE_TO_BUCKET.get(parts[2], "backpack")
            item_idx = int(parts[3])
            to_bucket = _CODE_TO_BUCKET.get(parts[4], "stash")
            char = self.store.move_inventory_item(user_id, char_id, from_bucket, item_idx, to_bucket)
            if char is None:
                return BotAction(text="⚠️ Предмет не найден.", alert_text="Не найден")
            dst_title = BUCKET_META[to_bucket][1]
            act = self.build_inventory_action(char, bucket=from_bucket, page=0, edit_current=True)
            if to_bucket == "backpack" and len(char.inventory_items) >= BACKPACK_SOFT_LIMIT:
                act.alert_text = f"Переложено в {dst_title} (⚠️ Рюкзак: {len(char.inventory_items)}/{BACKPACK_SOFT_LIMIT})"
            else:
                act.alert_text = f"Переложено в {dst_title}"
            return act

        if action == "invmove1" and len(parts) >= 5:
            char_id = int(parts[1])
            from_bucket = _CODE_TO_BUCKET.get(parts[2], "backpack")
            item_idx = int(parts[3])
            to_bucket = _CODE_TO_BUCKET.get(parts[4], "stash")
            char = self.store.move_inventory_item(user_id, char_id, from_bucket, item_idx, to_bucket, qty=1)
            if char is None:
                return BotAction(text="⚠️ Предмет не найден.", alert_text="Не найден")
            dst_title = BUCKET_META[to_bucket][1]
            act = self.build_inventory_action(char, bucket=from_bucket, page=0, edit_current=True)
            if to_bucket == "backpack" and len(char.inventory_items) >= BACKPACK_SOFT_LIMIT:
                act.alert_text = f"1 шт. → {dst_title} (⚠️ Рюкзак: {len(char.inventory_items)}/{BACKPACK_SOFT_LIMIT})"
            else:
                act.alert_text = f"1 шт. переложено в {dst_title}"
            return act

        if action == "invall" and len(parts) >= 4:
            char_id = int(parts[1])
            from_bucket = _CODE_TO_BUCKET.get(parts[2], "backpack")
            to_bucket = _CODE_TO_BUCKET.get(parts[3], "stash")
            char = self.store.move_all_bucket(user_id, char_id, from_bucket, to_bucket)
            if char is None:
                return BotAction(text="⚠️ Персонаж не найден.", alert_text="Не найден")
            act = self.build_inventory_action(char, bucket=to_bucket, page=0, edit_current=True)
            act.alert_text = "✅ Всё переложено в схрон!"
            return act

        if action == "invdel" and len(parts) >= 4:
            bucket = _CODE_TO_BUCKET.get(parts[2], "backpack")
            char = self.store.delete_inventory_item(
                user_id, int(parts[1]), int(parts[3]), bucket=bucket
            )
            if char is None:
                return BotAction(text="⚠️ Предмет не найден.", alert_text="Не найден")
            return self.build_inventory_action(char, bucket=bucket, page=0, edit_current=True)

        if action == "invclr" and len(parts) >= 3:
            char_id = int(parts[1])
            bucket = _CODE_TO_BUCKET.get(parts[2], "backpack")
            if bucket not in ("backpack", "equipment"):
                return BotAction(text="⚠️ Очистка доступна только для Рюкзака и Снаряжения.", alert_text="Недоступно")
            char = self.store.get_character(user_id, char_id)
            if char is None:
                return BotAction(text="⚠️ Персонаж не найден.", alert_text="Не найден")
            items = char.get_bucket_items(bucket)
            b_icon, b_title, _ = BUCKET_META[bucket]
            b_code = _BUCKET_TO_CODE[bucket]
            now = self.now_fn()
            self.clear_timers[(user_id, char_id, bucket)] = (
                now + CLEAR_DELAY_SECONDS,
                now + CLEAR_EXPIRE_SECONDS,
            )
            return BotAction(
                text=(
                    f"⚠️ <b>Вы точно хотите полностью очистить {b_icon} {b_title}?</b>\n"
                    f"Будет удалено предметов: <b>{len(items)}</b>.\n\n"
                    f"⏳ <i>Защита от случайного нажатия: подождите {int(CLEAR_DELAY_SECONDS)} сек. "
                    f"и нажмите «Да, очистить» (действует {int(CLEAR_EXPIRE_SECONDS)} сек.).</i>"
                ),
                keyboard_rows=[
                    [
                        ("✅ Да, очистить", f"{CHAR_CB_PREFIX}invclrok:{char_id}:{b_code}"),
                        ("❌ Отмена", f"{CHAR_CB_PREFIX}inv:{char_id}:{b_code}:0"),
                    ]
                ],
                edit_current=True,
            )

        if action == "invclrok" and len(parts) >= 3:
            char_id = int(parts[1])
            bucket = _CODE_TO_BUCKET.get(parts[2], "backpack")
            timer = self.clear_timers.get((user_id, char_id, bucket))
            now = self.now_fn()
            if timer is None:
                char = self.store.get_character(user_id, char_id)
                if char is None:
                    return BotAction(text="⚠️ Персонаж не найден.", alert_text="Не найден")
                act = self.build_inventory_action(char, bucket=bucket, page=0, edit_current=True)
                act.alert_text = "Запрос очистки устарел. Нажмите «Очистить всё» снова."
                return act

            unlock_at, expires_at = timer
            if now < unlock_at:
                wait_sec = math.ceil(unlock_at - now)
                return BotAction(
                    text="",
                    alert_text=f"⏳ Подождите ещё {wait_sec} сек. (защита от случайного нажатия)",
                )
            if now > expires_at:
                self.clear_timers.pop((user_id, char_id, bucket), None)
                char = self.store.get_character(user_id, char_id)
                if char is None:
                    return BotAction(text="⚠️ Персонаж не найден.", alert_text="Не найден")
                act = self.build_inventory_action(char, bucket=bucket, page=0, edit_current=True)
                act.alert_text = "⌛ Время подтверждения истекло. Попробуйте снова."
                return act

            self.clear_timers.pop((user_id, char_id, bucket), None)
            char = self.store.clear_inventory_bucket(user_id, char_id, bucket)
            if char is None:
                return BotAction(text="⚠️ Персонаж не найден.", alert_text="Не найден")
            act = self.build_inventory_action(char, bucket=bucket, page=0, edit_current=True)
            act.alert_text = f"🗑 {BUCKET_META[bucket][1]} очищен!"
            return act

        if action == "invadd" and len(parts) >= 2:
            char_id = int(parts[1])
            bucket = _CODE_TO_BUCKET.get(parts[2], "backpack") if len(parts) >= 3 else "backpack"
            if bucket == "equipment":
                return BotAction(
                    text="⚔️ <b>Что добавить в Снаряжение?</b>",
                    keyboard_rows=[
                        [
                            ("🔫 Оружие", f"{CHAR_CB_PREFIX}invaddslot:{char_id}:weapon"),
                            ("🛡 Бронежилет", f"{CHAR_CB_PREFIX}invaddslot:{char_id}:armor"),
                        ],
                        [
                            ("🪖 Шлем", f"{CHAR_CB_PREFIX}invaddslot:{char_id}:helmet"),
                            ("🧥 Одежда", f"{CHAR_CB_PREFIX}invaddslot:{char_id}:clothing"),
                        ],
                        [("⬅️ Назад", f"{CHAR_CB_PREFIX}inv:{char_id}:e:0")],
                    ],
                    edit_current=True,
                )
            b_title = BUCKET_META[bucket][1]
            b_code = _BUCKET_TO_CODE[bucket]
            self.sessions[user_id] = WizardSession(
                mode="inv_add", step="item", data={"char_id": char_id, "bucket": bucket}
            )
            return BotAction(
                text=(
                    f"➕ <b>Добавление предмета ({b_title})</b>\n"
                    "Введите название, или через <code>|</code>: <code>Название | кол-во | цена | теги</code>\n"
                    "Пример: <code>Резиновый коврик | 1 | 25 | резина</code>"
                ),
                keyboard_rows=[
                    [("🔫 Добавить магазин", f"{CHAR_CB_PREFIX}invaddmag:{char_id}:{b_code}")],
                    [("❌ Отмена", f"{CHAR_CB_PREFIX}wiz:cancel")],
                ],
            )

        if action == "invaddmag" and len(parts) >= 3:
            char_id = int(parts[1])
            bucket = _CODE_TO_BUCKET.get(parts[2], "backpack")
            self.sessions[user_id] = WizardSession(
                mode="inv_add_mag", step="mag", data={"char_id": char_id, "bucket": bucket}
            )
            return BotAction(
                text=(
                    "🔫 <b>Добавление магазина</b>\n"
                    "Формат: <code>Название | ёмкость | заряжено | цена</code>\n"
                    "Пример: <code>Магазин АК-74 | 30 | 30 | 35</code>"
                ),
                keyboard_rows=[[("❌ Отмена", f"{CHAR_CB_PREFIX}wiz:cancel")]],
            )

        if action == "invaddslot" and len(parts) >= 3:
            char_id = int(parts[1])
            slot = parts[2]
            if slot == "weapon":
                self.sessions[user_id] = WizardSession(
                    mode="inv_add_weapon", step="weapon", data={"char_id": char_id}
                )
                return BotAction(
                    text=(
                        "🔫 <b>Добавление оружия</b>\n"
                        "Формат: <code>Название | точность | урон | патроны | цена</code>\n"
                        "<i>Реакция персонажа прибавляется к точности автоматически!</i>\n"
                        "Примеры:\n"
                        "• <code>АК-74 | +1 | 1d8+1 | 30 | 280</code>\n"
                        "• <code>Боевой нож | +1 | 1d4+1</code> (без патронов)"
                    ),
                    keyboard_rows=[[("❌ Отмена", f"{CHAR_CB_PREFIX}wiz:cancel")]],
                )
            if slot == "rig":
                updated = self.store.add_inventory_item(
                    user_id,
                    char_id,
                    InventoryItem(
                        name="Тактическая разгрузка",
                        price=120,
                        slot="clothing",
                        armor_def="3 подсумка",
                        rig_slots=3,
                        rig_items=(None, None, None),
                    ),
                    bucket="equipment",
                )
                if updated is None:
                    return BotAction(text="⚠️ Персонаж не найден.", alert_text="Не найден")
                return self.build_inventory_action(updated, bucket="equipment", page=0, edit_current=True)
            self.sessions[user_id] = WizardSession(
                mode="inv_add_gear", step=slot, data={"char_id": char_id, "slot": slot}
            )
            if slot == "clothing":
                return BotAction(
                    text=(
                        "🧥 <b>Добавление одежды / разгрузки</b>\n"
                        "Формат: <code>Название | описание или бонус | цена | слотов</code>\n"
                        "Бонусы вроде <code>+1 к инициативе</code>, <code>+1 к поиску лута</code>, <code>+1 к уклонению</code>, <code>+1 к атаке</code> учитываются автоматически.\n"
                        "Примеры:\n"
                        "• <code>Разгрузка | 3 подсумка | 120 | 3</code>\n"
                        "• <code>Наушники | +1 к инициативе | 100</code>"
                    ),
                    keyboard_rows=[
                        [("🦺 Быстро: Разгрузка (3 слота)", f"{CHAR_CB_PREFIX}invaddslot:{char_id}:rig")],
                        [("❌ Отмена", f"{CHAR_CB_PREFIX}wiz:cancel")],
                    ],
                )
            if slot == "helmet":
                return BotAction(
                    text=(
                        "🪖 <b>Добавление шлема</b>\n"
                        "Формат: <code>Название | КЗ | цена | [прочность]</code>\n"
                        "Пример: <code>Тактический шлем | КЗ 4 | 155</code>"
                    ),
                    keyboard_rows=[[("❌ Отмена", f"{CHAR_CB_PREFIX}wiz:cancel")]],
                )
            return BotAction(
                text=(
                    "🛡 <b>Добавление брони</b>\n"
                    "Формат: <code>Название | КЗ | цена | [прочность]</code>\n"
                    "Примеры:\n"
                    "• <code>Бронежилет | КЗ 4 | 170</code> (ПБ авто: 12)\n"
                    "• <code>Штурмовая броня | КЗ 6 | 320 | 16</code>"
                ),
                keyboard_rows=[[("❌ Отмена", f"{CHAR_CB_PREFIX}wiz:cancel")]],
            )

        if action == "armorhit" and len(parts) == 2:
            char_id = int(parts[1])
            char = self.store.get_character(user_id, char_id)
            if char is None:
                return BotAction(text="⚠️ Персонаж не найден.", alert_text="Не найден")
            return BotAction(
                text=(
                    f"🛡 <b>Входящий удар по «{html.escape(char.name)}»</b>\n"
                    "Выберите силу входящего удара или введите своё число.\n"
                    "<i>Если урон меньше КЗ брони — пуля отскочит (-1 прочность)!</i>"
                ),
                keyboard_rows=[
                    [
                        ("💥 3", f"{CHAR_CB_PREFIX}armorhit:{char_id}:3"),
                        ("💥 5", f"{CHAR_CB_PREFIX}armorhit:{char_id}:5"),
                        ("💥 7", f"{CHAR_CB_PREFIX}armorhit:{char_id}:7"),
                        ("💥 10", f"{CHAR_CB_PREFIX}armorhit:{char_id}:10"),
                        ("💥 14", f"{CHAR_CB_PREFIX}armorhit:{char_id}:14"),
                    ],
                    [
                        ("✏️ Ввести урон", f"{CHAR_CB_PREFIX}armorhitask:{char_id}"),
                        ("⬅️ Назад", f"{CHAR_CB_PREFIX}view:{char_id}"),
                    ],
                ],
                edit_current=True,
            )

        if action == "armorhit" and len(parts) == 3 and parts[2].isdigit():
            char_id = int(parts[1])
            dmg = int(parts[2])
            ok, msg, updated = self.store.apply_incoming_damage_with_armor(user_id, char_id, dmg)
            if not ok or updated is None:
                return BotAction(text=f"⚠️ {msg}", alert_text=msg)
            return BotAction(
                text=msg,
                keyboard_rows=[
                    [
                        ("🛡 Ещё удар", f"{CHAR_CB_PREFIX}armorhit:{char_id}"),
                        ("🪪 К персонажу", f"{CHAR_CB_PREFIX}view:{char_id}"),
                    ]
                ],
                edit_current=True,
            )

        if action == "armorhitask" and len(parts) == 2:
            char_id = int(parts[1])
            self.sessions[user_id] = WizardSession(
                mode="armor_hit", step="dmg", data={"char_id": char_id}
            )
            return BotAction(
                text="💥 Введите величину входящего урона (целое число, например <code>8</code>):",
                keyboard_rows=[[("❌ Отмена", f"{CHAR_CB_PREFIX}wiz:cancel")]],
            )

        if action == "armorfix" and len(parts) == 3 and parts[2].isdigit():
            char_id = int(parts[1])
            item_idx = int(parts[2])
            ok, msg, updated = self.store.repair_armor(user_id, char_id, item_idx)
            if not ok or updated is None:
                return BotAction(text=f"⚠️ {msg}", alert_text=msg)
            act = self.build_inventory_item_action(updated, "equipment", item_idx)
            return BotAction(
                text=act.text,
                keyboard_rows=act.keyboard_rows,
                edit_current=True,
                alert_text=msg,
            )

        if action == "wmode" and len(parts) >= 4:
            char_id = int(parts[1])
            item_idx = int(parts[2])
            mode = parts[3]
            updated = self.store.toggle_weapon_mode(user_id, char_id, item_idx, mode)
            if updated is None:
                return BotAction(text="⚠️ Оружие не найдено.", alert_text="Не найдено")
            return self.build_inventory_item_action(updated, "equipment", item_idx)

        if action == "shoot" and len(parts) >= 4:
            char_id = int(parts[1])
            item_idx = int(parts[2])
            cost = int(parts[3])
            ok, msg, updated, _ = self.store.spend_weapon_ammo(user_id, char_id, item_idx, cost)
            if not ok or updated is None:
                return BotAction(text="", alert_text=msg)
            act = self.build_inventory_item_action(updated, "equipment", item_idx)
            act.alert_text = msg
            return act

        if action == "reload" and len(parts) >= 3:
            char_id = int(parts[1])
            item_idx = int(parts[2])
            ok, msg, updated, _ = self.store.reload_weapon_from_rig(user_id, char_id, item_idx)
            if not ok or updated is None:
                return BotAction(text="", alert_text=msg)
            act = self.build_inventory_item_action(updated, "equipment", item_idx)
            act.alert_text = msg
            return act

        if action == "rigslot" and len(parts) >= 4:
            char_id = int(parts[1])
            rig_idx = int(parts[2])
            slot_idx = int(parts[3])
            char = self.store.get_character(user_id, char_id)
            if char is None or not (0 <= rig_idx < len(char.equipment_items)):
                return BotAction(text="⚠️ Разгрузка не найдена.", alert_text="Не найдено")
            rig = char.equipment_items[rig_idx]
            if not (0 <= slot_idx < rig.rig_slots):
                return BotAction(text="⚠️ Неверный слот.", alert_text="Ошибка")

            raw_s = rig.rig_items[slot_idx]
            if raw_s is None:
                bp_items = char.inventory_items
                rows: list[list[tuple[str, str]]] = []
                for b_i, b_it in enumerate(bp_items[:8]):
                    rows.append(
                        [
                            (
                                f"📥 {b_it.name}",
                                f"{CHAR_CB_PREFIX}rigput:{char_id}:{rig_idx}:{slot_idx}:b:{b_i}",
                            )
                        ]
                    )
                rows.append([("➕ Новый магазин в слот", f"{CHAR_CB_PREFIX}rignewmag:{char_id}:{rig_idx}:{slot_idx}")])
                rows.append(
                    [
                        ("💣 Граната", f"{CHAR_CB_PREFIX}rignewitem:{char_id}:{rig_idx}:{slot_idx}:grenade"),
                        ("🩹 Аптечка", f"{CHAR_CB_PREFIX}rignewitem:{char_id}:{rig_idx}:{slot_idx}:medkit"),
                        ("💉 Стим", f"{CHAR_CB_PREFIX}rignewitem:{char_id}:{rig_idx}:{slot_idx}:stim"),
                    ]
                )
                rows.append([("⬅️ К разгрузке", f"{CHAR_CB_PREFIX}invitem:{char_id}:e:{rig_idx}")])
                bp_hint = "Выберите предмет из Рюкзака или добавьте магазин:" if bp_items else "Рюкзак пуст. Добавьте магазин в слот:"
                return BotAction(
                    text=f"🦺 <b>{html.escape(rig.name)} — Слот {slot_idx + 1} (пусто)</b>\n{bp_hint}",
                    keyboard_rows=rows,
                    edit_current=True,
                )

            s_it = InventoryItem.from_dict(raw_s)
            lines = [f"🦺 <b>{html.escape(rig.name)} — Слот {slot_idx + 1}</b>", f"📦 <b>{html.escape(s_it.name)}</b>"]
            rows = []
            if s_it.max_ammo > 0:
                lines.append(f"🔫 Патроны: <b>{s_it.ammo}/{s_it.max_ammo}</b>")
                rows.append(
                    [
                        ("🔫 Зарядить вручную", f"{CHAR_CB_PREFIX}rigmagload:{char_id}:{rig_idx}:{slot_idx}"),
                        ("📥 Из пачки", f"{CHAR_CB_PREFIX}rigmagpack:{char_id}:{rig_idx}:{slot_idx}"),
                    ]
                )
            rows.append(
                [
                    ("🎒 Убрать в рюкзак", f"{CHAR_CB_PREFIX}rigout:{char_id}:{rig_idx}:{slot_idx}"),
                    ("⬅️ К разгрузке", f"{CHAR_CB_PREFIX}invitem:{char_id}:e:{rig_idx}"),
                ]
            )
            return BotAction(text="\n".join(lines), keyboard_rows=rows, edit_current=True)

        if action == "rigput" and len(parts) >= 6:
            char_id = int(parts[1])
            rig_idx = int(parts[2])
            slot_idx = int(parts[3])
            from_bucket = _CODE_TO_BUCKET.get(parts[4], "backpack")
            item_idx = int(parts[5])
            ok, msg, updated = self.store.put_item_in_rig(
                user_id, char_id, rig_idx, slot_idx, from_bucket, item_idx
            )
            if not ok or updated is None:
                return BotAction(text="", alert_text=msg)
            act = self.build_inventory_item_action(updated, "equipment", rig_idx)
            act.alert_text = msg
            return act

        if action == "rigout" and len(parts) >= 4:
            char_id = int(parts[1])
            rig_idx = int(parts[2])
            slot_idx = int(parts[3])
            ok, msg, updated = self.store.remove_item_from_rig(user_id, char_id, rig_idx, slot_idx)
            if not ok or updated is None:
                return BotAction(text="", alert_text=msg)
            act = self.build_inventory_item_action(updated, "equipment", rig_idx)
            act.alert_text = msg
            return act

        if action == "rignewitem" and len(parts) >= 5:
            char_id = int(parts[1])
            rig_idx = int(parts[2])
            slot_idx = int(parts[3])
            kind = parts[4]
            presets = {
                "grenade": InventoryItem(
                    name="Осколочная граната",
                    price=90,
                    slot="grenade",
                    damage_expr="2d6",
                    note="2d6 по 2 целям",
                    tags=("взрывчатка", "сталь"),
                ),
                "medkit": InventoryItem(
                    name="Полевая аптечка",
                    price=85,
                    slot="medkit",
                    note="Лечение +6 HP",
                    tags=("медицина",),
                ),
                "stim": InventoryItem(
                    name="Боевой стимулятор",
                    price=110,
                    slot="stim",
                    note="+4 HP и +2 к следующей атаке",
                    tags=("медицина", "стимулятор"),
                ),
            }
            preset_item = presets.get(kind)
            if preset_item is None:
                return BotAction(text="⚠️ Неизвестный предмет.", alert_text="Ошибка")
            ok, msg, updated = self.store.add_new_item_to_rig(
                user_id, char_id, rig_idx, slot_idx, preset_item
            )
            if not ok or updated is None:
                return BotAction(text=f"⚠️ {msg}", alert_text=msg)
            act = self.build_inventory_item_action(updated, "equipment", rig_idx)
            return BotAction(
                text=act.text,
                keyboard_rows=act.keyboard_rows,
                edit_current=True,
                alert_text=msg,
            )

        if action == "rignewmag" and len(parts) >= 4:
            char_id = int(parts[1])
            rig_idx = int(parts[2])
            slot_idx = int(parts[3])
            self.sessions[user_id] = WizardSession(
                mode="inv_add_mag",
                step="mag",
                data={"char_id": char_id, "rig_idx": rig_idx, "slot_idx": slot_idx},
            )
            return BotAction(
                text=(
                    f"🔫 <b>Новый магазин в слот {slot_idx + 1}</b>\n"
                    "Формат: <code>Название | ёмкость | заряжено | цена</code>\n"
                    "Пример: <code>Магазин АК-74 | 30 | 30 | 35</code>"
                ),
                keyboard_rows=[[("❌ Отмена", f"{CHAR_CB_PREFIX}wiz:cancel")]],
            )

        if action == "rigmagpack" and len(parts) >= 4:
            char_id = int(parts[1])
            rig_idx = int(parts[2])
            slot_idx = int(parts[3])
            ok, msg, updated = self.store.load_magazine_from_pack(
                user_id, char_id, rig_idx=rig_idx, slot_idx=slot_idx
            )
            if not ok or updated is None:
                return BotAction(text=f"⚠️ {msg}", alert_text=msg)
            act = self.build_inventory_item_action(updated, "equipment", rig_idx)
            return BotAction(text=act.text, keyboard_rows=act.keyboard_rows, edit_current=True, alert_text=msg)

        if action == "magpack" and len(parts) >= 4:
            char_id = int(parts[1])
            b_code = parts[2]
            bucket = _CODE_TO_BUCKET.get(b_code, "backpack")
            item_idx = int(parts[3])
            ok, msg, updated = self.store.load_magazine_from_pack(
                user_id, char_id, bucket=bucket, item_idx=item_idx
            )
            if not ok or updated is None:
                return BotAction(text=f"⚠️ {msg}", alert_text=msg)
            act = self.build_inventory_item_action(updated, bucket, item_idx)
            return BotAction(text=act.text, keyboard_rows=act.keyboard_rows, edit_current=True, alert_text=msg)

        if action == "rigmagload" and len(parts) >= 4:
            char_id = int(parts[1])
            rig_idx = int(parts[2])
            slot_idx = int(parts[3])
            self.sessions[user_id] = WizardSession(
                mode="mag_load",
                step="ammo",
                data={"char_id": char_id, "rig_idx": rig_idx, "slot_idx": slot_idx},
            )
            return BotAction(
                text="🔫 Введите количество патронов для этого магазина (<code>+15</code> добавить, <code>20</code> установить, <code>-5</code> вынуть):",
                keyboard_rows=[[("❌ Отмена", f"{CHAR_CB_PREFIX}wiz:cancel")]],
            )

        if action == "magload" and len(parts) >= 4:
            char_id = int(parts[1])
            bucket = _CODE_TO_BUCKET.get(parts[2], "backpack")
            item_idx = int(parts[3])
            self.sessions[user_id] = WizardSession(
                mode="mag_load",
                step="ammo",
                data={"char_id": char_id, "bucket": bucket, "item_idx": item_idx},
            )
            return BotAction(
                text="🔫 Введите количество патронов для этого магазина (<code>+15</code> добавить, <code>20</code> установить, <code>-5</code> вынуть):",
                keyboard_rows=[[("❌ Отмена", f"{CHAR_CB_PREFIX}wiz:cancel")]],
            )

        if action == "invedit" and len(parts) >= 5:
            char_id = int(parts[1])
            bucket = _CODE_TO_BUCKET.get(parts[2], "backpack")
            item_idx = int(parts[3])
            field_name = parts[4]
            if field_name not in _INV_EDIT_PROMPTS:
                return BotAction(text="⚠️ Некорректное поле.", alert_text="Ошибка")
            self.sessions[user_id] = WizardSession(
                mode="inv_edit",
                step=field_name,
                data={"char_id": char_id, "bucket": bucket, "item_idx": item_idx},
            )
            return BotAction(
                text=_INV_EDIT_PROMPTS[field_name],
                keyboard_rows=[[("❌ Отмена", f"{CHAR_CB_PREFIX}wiz:cancel")]],
            )

        if action == "shop" and len(parts) >= 5:
            char_id = int(parts[1])
            mode = parts[2]
            tab = parts[3]
            page = int(parts[4]) if parts[4].isdigit() else 0
            char = self.store.get_character(user_id, char_id)
            if char is None:
                return BotAction(text="⚠️ Персонаж не найден.", alert_text="Не найден")
            return self.build_shop_action(char, mode=mode, tab=tab, page=page, edit_current=True)

        if action == "shopbuy" and len(parts) >= 5:
            char_id = int(parts[1])
            tab = parts[2]
            page = int(parts[3]) if parts[3].isdigit() else 0
            item_key = parts[4]
            ok, msg, updated = self.store.buy_shop_item(user_id, char_id, tab, item_key)
            if updated is None:
                return BotAction(text=f"⚠️ {msg}", alert_text=msg)
            return self.build_shop_action(
                updated, mode="buy", tab=tab, page=page, edit_current=True, alert_text=msg
            )

        if action == "shopsell" and len(parts) >= 6:
            char_id = int(parts[1])
            b_code = parts[2]
            bucket = _CODE_TO_BUCKET.get(b_code, "backpack")
            page = int(parts[3]) if parts[3].isdigit() else 0
            item_idx = int(parts[4]) if parts[4].isdigit() else 0
            sell_all = parts[5] == "1"
            ok, msg, updated = self.store.sell_inventory_item(
                user_id, char_id, bucket, item_idx, sell_all=sell_all
            )
            if updated is None:
                return BotAction(text=f"⚠️ {msg}", alert_text=msg)
            return self.build_shop_action(
                updated, mode="sell", tab=b_code, page=page, edit_current=True, alert_text=msg
            )

        if action == "shopsellall" and len(parts) >= 3:
            char_id = int(parts[1])
            b_code = parts[2]
            bucket = _CODE_TO_BUCKET.get(b_code, "backpack")
            ok, msg, updated = self.store.sell_all_bucket_items(user_id, char_id, bucket)
            if updated is None:
                return BotAction(text=f"⚠️ {msg}", alert_text=msg)
            return self.build_shop_action(
                updated, mode="sell", tab=b_code, page=0, edit_current=True, alert_text=msg
            )

        if action == "shopheal" and len(parts) >= 3:
            char_id = int(parts[1])
            target_part = parts[2]
            ok, msg, updated = self.store.heal_injury_at_surgeon(user_id, char_id, target_part)
            if updated is None:
                return BotAction(text=f"⚠️ {msg}", alert_text=msg)
            return self.build_shop_action(
                updated, mode="med", tab="all", page=0, edit_current=True, alert_text=msg
            )

        if action == "craft" and len(parts) >= 4:
            char_id = int(parts[1])
            cat = parts[2]
            page = int(parts[3]) if parts[3].isdigit() else 0
            char = self.store.get_character(user_id, char_id)
            if char is None:
                return BotAction(text="⚠️ Персонаж не найден.", alert_text="Не найден")
            return self.build_craft_action(char, cat=cat, page=page, edit_current=True)

        if action == "craftdo" and len(parts) >= 5:
            char_id = int(parts[1])
            cat = parts[2]
            page = int(parts[3]) if parts[3].isdigit() else 0
            recipe_key = parts[4]
            ok, msg, updated = self.store.craft_from_stash(user_id, char_id, cat, recipe_key)
            if updated is None:
                return BotAction(text=f"⚠️ {msg}", alert_text=msg)
            crafted_info: tuple[str, str, int] | None = None
            if ok:
                entry = next((r for r in CRAFT_RECIPES.get(cat, ()) if r[0] == recipe_key), None)
                if entry is not None:
                    out_name = entry[3].name
                    for idx, st_it in enumerate(updated.stash_items):
                        if st_it.name == out_name:
                            crafted_info = (st_it.name, st_it.slot, idx)
            return self.build_craft_action(
                updated, cat=cat, page=page, edit_current=True, alert_text=msg, crafted_recipe=crafted_info
            )

        if action == "craftmove" and len(parts) >= 4:
            char_id = int(parts[1])
            item_idx = int(parts[2])
            to_bucket = _CODE_TO_BUCKET.get(parts[3], "backpack")
            updated = self.store.move_inventory_item(user_id, char_id, "stash", item_idx, to_bucket)
            if updated is None:
                return BotAction(text="⚠️ Предмет не найден.", alert_text="Не найден")
            dst_title = BUCKET_META[to_bucket][1]
            return self.build_craft_action(
                updated, cat="meds", page=0, edit_current=True, alert_text=f"📦 Переложено в {dst_title}!"
            )

        if action == "restenergy" and len(parts) >= 2:
            char_id = int(parts[1])
            updated = self.store.restore_full_energy(user_id, char_id)
            if updated is None:
                return BotAction(text="⚠️ Персонаж не найден.", alert_text="Не найден")
            act = self.build_character_action(updated, edit_current=True)
            act.alert_text = f"⚡ Энергия восстановлена: {updated.energy}/{updated.max_energy}!"
            return act

        if action == "eat" and len(parts) >= 4:
            char_id = int(parts[1])
            b_code = parts[2]
            bucket = _CODE_TO_BUCKET.get(b_code, "backpack")
            item_idx = int(parts[3])
            ok, msg, updated = self.store.consume_food_item(user_id, char_id, bucket, item_idx)
            if updated is None:
                return BotAction(text=f"⚠️ {msg}", alert_text=msg)
            act = self.build_inventory_action(updated, bucket=bucket, page=0, edit_current=True)
            act.alert_text = msg
            return act

        if action == "usemed" and len(parts) >= 4:
            char_id = int(parts[1])
            b_code = parts[2]
            bucket = _CODE_TO_BUCKET.get(b_code, "backpack")
            item_idx = int(parts[3])
            ok, msg, updated = self.store.apply_medical_item(user_id, char_id, bucket, item_idx)
            if updated is None:
                return BotAction(text=f"⚠️ {msg}", alert_text=msg)
            act = self.build_inventory_action(updated, bucket=bucket, page=0, edit_current=True)
            act.alert_text = msg
            return act

        if action == "repair" and len(parts) >= 3:
            char_id = int(parts[1])
            item_idx = int(parts[2])
            ok, msg, updated = self.store.repair_armor_with_kit(user_id, char_id, item_idx)
            if updated is None:
                return BotAction(text=f"⚠️ {msg}", alert_text=msg)
            act = self.build_inventory_item_action(updated, "equipment", min(item_idx, max(0, len(updated.equipment_items) - 1)))
            act.alert_text = msg
            return act

        if action == "salvage" and len(parts) >= 4:
            char_id = int(parts[1])
            item_idx = int(parts[2])
            salvage_all = parts[3] == "1"
            ok, msg, updated = self.store.salvage_stash_item(user_id, char_id, item_idx, salvage_all=salvage_all)
            if updated is None:
                return BotAction(text=f"⚠️ {msg}", alert_text=msg)
            act = self.build_inventory_action(updated, bucket="stash", page=0, edit_current=True)
            act.alert_text = msg
            return act

        if action == "salvageall" and len(parts) >= 2:
            char_id = int(parts[1])
            ok, msg, updated = self.store.salvage_all_junk_stash(user_id, char_id)
            if updated is None:
                return BotAction(text=f"⚠️ {msg}", alert_text=msg)
            act = self.build_inventory_action(updated, bucket="stash", page=0, edit_current=True)
            act.alert_text = msg
            return act

        if action == "upmenu" and len(parts) >= 3:
            char_id = int(parts[1])
            item_idx = int(parts[2])
            char = self.store.get_character(user_id, char_id)
            if char is None:
                return BotAction(text="⚠️ Персонаж не найден.", alert_text="Не найден")
            return self.build_upgrade_item_action(char, item_idx)

        if action == "updo" and len(parts) >= 4:
            char_id = int(parts[1])
            item_idx = int(parts[2])
            up_key = parts[3]
            ok, msg, updated = self.store.upgrade_stash_item(user_id, char_id, item_idx, up_key)
            if updated is None:
                return BotAction(text=f"⚠️ {msg}", alert_text=msg)
            return self.build_upgrade_item_action(updated, item_idx, alert_text=msg)

        if action == "implants" and len(parts) >= 2:
            char_id = int(parts[1])
            use_med = len(parts) >= 3 and parts[2] == "1"
            char = self.store.get_character(user_id, char_id)
            if char is None:
                return BotAction(text="⚠️ Персонаж не найден.", alert_text="Не найден")
            return self.build_implants_action(char, use_medbay=use_med)

        if action == "impinst" and len(parts) >= 4:
            char_id = int(parts[1])
            imp_key = parts[2]
            use_med = parts[3] == "1"
            ok, msg, updated = self.store.install_implant(user_id, char_id, imp_key, use_medbay=use_med)
            if updated is None:
                return BotAction(text=f"⚠️ {msg}", alert_text=msg)
            return self.build_implants_action(updated, use_medbay=use_med, alert_text=msg)

        if action == "imprem" and len(parts) >= 4:
            char_id = int(parts[1])
            imp_key = parts[2]
            use_med = parts[3] == "1"
            ok, msg, updated = self.store.remove_implant(user_id, char_id, imp_key)
            if updated is None:
                return BotAction(text=f"⚠️ {msg}", alert_text=msg)
            return self.build_implants_action(updated, use_medbay=use_med, alert_text=msg)

        if action == "impuse" and len(parts) >= 5:
            char_id = int(parts[1])
            b_code = parts[2]
            bucket = _CODE_TO_BUCKET.get(b_code, "stash")
            item_idx = int(parts[3])
            origin = parts[4]
            ok, msg, updated = self.store.install_crafted_implant(user_id, char_id, bucket, item_idx)
            if updated is None:
                return BotAction(text=f"⚠️ {msg}", alert_text=msg)
            if origin == "craft":
                return self.build_craft_action(updated, cat="implants", page=0, edit_current=True, alert_text=msg)
            if origin == "imp":
                return self.build_implants_action(
                    updated, use_medbay=get_ship_medbay_level(updated) >= 2, alert_text=msg
                )
            act = self.build_inventory_action(updated, bucket=bucket, page=0, edit_current=True)
            act.alert_text = msg
            return act

        if action == "mech" and len(parts) >= 2:
            char_id = int(parts[1])
            char = self.store.get_character(user_id, char_id)
            if char is None:
                return BotAction(text="⚠️ Персонаж не найден.", alert_text="Не найден")
            return self.build_mech_action(char)

        if action == "mechslot" and len(parts) >= 3:
            char_id = int(parts[1])
            sk = parts[2]
            char = self.store.get_character(user_id, char_id)
            if char is None:
                return BotAction(text="⚠️ Персонаж не найден.", alert_text="Не найден")
            return self.build_mech_slot_action(char, sk)

        if action == "mechmod" and len(parts) >= 3:
            char_id = int(parts[1])
            mk = parts[2]
            ok, msg, updated = self.store.install_mech_module(user_id, char_id, mk)
            if updated is None:
                return BotAction(text=f"⚠️ {msg}", alert_text=msg)
            return self.build_mech_action(updated, alert_text=msg)

        if action == "mechrepair" and len(parts) >= 3:
            char_id = int(parts[1])
            use_ws = parts[2] == "1"
            ok, msg, updated = self.store.repair_mech(user_id, char_id, use_workshop=use_ws)
            if updated is None:
                return BotAction(text=f"⚠️ {msg}", alert_text=msg)
            return self.build_mech_action(updated, alert_text=msg)

        if action == "ship" and len(parts) >= 2:
            char_id = int(parts[1])
            char = self.store.get_character(user_id, char_id)
            if char is None:
                return BotAction(text="⚠️ Персонаж не найден.", alert_text="Не найден")
            return self.build_ship_action(char)

        if action == "shipslot" and len(parts) >= 3:
            char_id = int(parts[1])
            slot_idx = int(parts[2])
            char = self.store.get_character(user_id, char_id)
            if char is None:
                return BotAction(text="⚠️ Персонаж не найден.", alert_text="Не найден")
            return self.build_ship_slot_action(char, slot_idx)

        if action == "shipbuild" and len(parts) >= 4:
            char_id = int(parts[1])
            slot_idx = int(parts[2])
            mod_key = parts[3]
            ok, msg, updated = self.store.build_ship_module(user_id, char_id, slot_idx, mod_key)
            if updated is None:
                return BotAction(text=f"⚠️ {msg}", alert_text=msg)
            if ok:
                return self.build_ship_action(updated, alert_text=msg)
            return self.build_ship_slot_action(updated, slot_idx, alert_text=msg)

        if action == "shipmodup" and len(parts) >= 3:
            char_id = int(parts[1])
            slot_idx = int(parts[2])
            ok, msg, updated = self.store.upgrade_ship_module(user_id, char_id, slot_idx)
            if updated is None:
                return BotAction(text=f"⚠️ {msg}", alert_text=msg)
            return self.build_ship_slot_action(updated, slot_idx, alert_text=msg)

        if action == "shipmodfix" and len(parts) >= 3:
            char_id = int(parts[1])
            slot_idx = int(parts[2])
            ok, msg, updated = self.store.repair_ship_module(user_id, char_id, slot_idx)
            if updated is None:
                return BotAction(text=f"⚠️ {msg}", alert_text=msg)
            if ok:
                return self.build_ship_action(updated, alert_text=msg)
            return self.build_ship_slot_action(updated, slot_idx, alert_text=msg)

        if action == "shipmoddel" and len(parts) >= 3:
            char_id = int(parts[1])
            slot_idx = int(parts[2])
            ok, msg, updated = self.store.remove_ship_module(user_id, char_id, slot_idx)
            if updated is None:
                return BotAction(text=f"⚠️ {msg}", alert_text=msg)
            return self.build_ship_action(updated, alert_text=msg)

        if action == "shiphull" and len(parts) >= 2:
            char_id = int(parts[1])
            ok, msg, updated = self.store.upgrade_ship_hull(user_id, char_id)
            if updated is None:
                return BotAction(text=f"⚠️ {msg}", alert_text=msg)
            return self.build_ship_action(updated, alert_text=msg)

        if action == "shipheal" and len(parts) >= 2:
            char_id = int(parts[1])
            ok, msg, updated = self.store.heal_in_ship_medbay(user_id, char_id)
            if updated is None:
                return BotAction(text=f"⚠️ {msg}", alert_text=msg)
            return self.build_ship_action(updated, alert_text=msg)

        if action == "shipwsrepair" and len(parts) >= 2:
            char_id = int(parts[1])
            ok, msg, updated = self.store.repair_armor_in_ship_workshop(user_id, char_id)
            if updated is None:
                return BotAction(text=f"⚠️ {msg}", alert_text=msg)
            return self.build_ship_action(updated, alert_text=msg)

        if action == "shiprename" and len(parts) >= 2:
            char_id = int(parts[1])
            char = self.store.get_character(user_id, char_id)
            if char is None or not char.has_ship:
                return BotAction(text="⚠️ Нет доступа к кораблю.", alert_text="Нет доступа")
            self.sessions[user_id] = WizardSession(
                mode="ship_rename", step="name", data={"char_id": char_id}
            )
            return BotAction(
                text="🚀 Введите новое название для вашего корвета:",
                keyboard_rows=[[("❌ Отмена", f"{CHAR_CB_PREFIX}wiz:cancel")]],
            )

        return BotAction(text="⚠️ Неизвестная команда.", alert_text="Неизвестно")
