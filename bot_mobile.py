"""Zero-dependency Telegram dice bot for running on a phone (Termux, Pydroid 3, a-Shell, etc.)."""

from __future__ import annotations

import json
import logging
import os
import time
import urllib.error
import urllib.request
import uuid
from pathlib import Path
from typing import Any

from char_wizard import CHAR_CB_PREFIX, BotAction, CharacterFlow
from characters import (
    BACKPACK_SOFT_LIMIT,
    BUCKET_META,
    ENERGY_LOOT_COST,
    TAKE_CB_PREFIX,
    WPN_DMG_CB_PREFIX,
    WPN_RELOAD_CB_PREFIX,
    WPN_SHOT_CB_PREFIX,
    AttackStore,
    Character,
    CharacterStore,
    InventoryItem,
    LootDropStore,
    build_stat_check_inline_entries,
    build_weapon_inline_entries,
    format_character_html,
    format_inventory_html,
    get_backpack_soft_limit,
    get_injury_debuffs,
    render_loot_drop_message,
)
from encounters import (
    ENC_CB_PREFIX,
    EncounterStore,
    build_encounter_inline_entries,
    handle_encounter_callback,
    parse_encounter_query,
    render_constructor_message,
    render_encounter_message,
)
from dice import (
    DiceParseError,
    ParsedExpression,
    format_roll_html,
    make_d20_variant,
    parse_dice_expression,
    roll_expression,
)
from loot import (
    CATALOG_CB_PREFIX,
    LootError,
    build_help_html,
    build_inline_command_hints,
    build_loot_inline_entries,
    classify_inline_query,
    format_categories_help_html,
    format_loot_header_html,
    loot_items_to_dicts,
    parse_loot_query,
    render_catalog_view,
    resolve_char_bucket_arg,
    roll_loot,
)

PRESET_DICE = (("1d20", "Проверка / атака (d20)"),)

BASE_DIR = Path(__file__).resolve().parent
ENV_PATH = BASE_DIR / ".env"
PLACEHOLDER_TOKEN = "your_telegram_bot_token_here"

logger = logging.getLogger("roll_bot_mobile")

char_store = CharacterStore()
drop_store = LootDropStore()
attack_store = AttackStore()
encounter_store = EncounterStore()
char_flow = CharacterFlow(char_store)


def load_token(env_path: Path = ENV_PATH) -> str:
    """Load BOT_TOKEN from environment or .env file; prompt interactively if missing."""
    token = os.getenv("BOT_TOKEN", "").strip()
    if token and token != PLACEHOLDER_TOKEN:
        return token

    if env_path.exists():
        for line in env_path.read_text(encoding="utf-8").splitlines():
            stripped = line.strip()
            if not stripped or stripped.startswith("#") or "=" not in stripped:
                continue
            key, _, val = stripped.partition("=")
            if key.strip() == "BOT_TOKEN":
                candidate = val.strip().strip('"').strip("'")
                if candidate and candidate != PLACEHOLDER_TOKEN:
                    return candidate

    print("Токен BOT_TOKEN не найден.")
    entered = input("Вставьте токен от @BotFather и нажмите Enter: ").strip()
    if not entered or entered == PLACEHOLDER_TOKEN:
        raise RuntimeError("Не указан корректный BOT_TOKEN.")

    env_path.write_text(f"BOT_TOKEN={entered}\n", encoding="utf-8")
    print(f"Токен сохранён в {env_path}")
    return entered


class TelegramAPI:
    """Minimal pure-stdlib Telegram Bot API client."""

    def __init__(self, token: str, timeout: int = 40) -> None:
        self.base_url = f"https://api.telegram.org/bot{token}"
        self.timeout = timeout

    def call(self, method: str, payload: dict[str, Any] | None = None) -> Any:
        url = f"{self.base_url}/{method}"
        data = json.dumps(payload or {}).encode("utf-8")
        req = urllib.request.Request(
            url,
            data=data,
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=self.timeout) as resp:
            body = json.loads(resp.read().decode("utf-8"))
        if not body.get("ok"):
            raise RuntimeError(f"Telegram API error in {method}: {body}")
        return body.get("result")


def _article(
    title: str,
    description: str,
    message_text: str,
    reply_markup: dict[str, Any] | None = None,
) -> dict[str, Any]:
    item: dict[str, Any] = {
        "type": "article",
        "id": str(uuid.uuid4()),
        "title": title,
        "description": description,
        "input_message_content": {
            "message_text": message_text,
            "parse_mode": "HTML",
        },
    }
    if reply_markup is not None:
        item["reply_markup"] = reply_markup
    return item


def _roll_article(
    parsed: ParsedExpression,
    title: str,
    description: str,
    label: str | None = None,
) -> dict[str, Any]:
    result = roll_expression(parsed)
    return _article(title, description, format_roll_html(result, label=label))


def _make_char_inline_item(c: Character) -> dict[str, Any]:
    desc = f"❤️ {c.hp}/{c.max_hp} | 💰 {c.credits} кр."
    if c.photo_file_id:
        return {
            "type": "photo",
            "id": str(uuid.uuid4()),
            "photo_file_id": c.photo_file_id,
            "title": f"🪪 {c.name}",
            "description": desc,
            "caption": format_character_html(c, for_caption=True),
            "parse_mode": "HTML",
        }
    return _article(f"🪪 {c.name}", desc, format_character_html(c))


def build_inline_results(
    raw_query: str,
    bot_username: str | None = None,
    user_id: int | None = None,
    store: CharacterStore | None = None,
    atk_store: AttackStore | None = None,
) -> list[dict[str, Any]]:
    """Build Telegram inline query result articles for a user query."""
    active_store = store if store is not None else char_store
    active_atk_store = atk_store if atk_store is not None else attack_store
    kind, args = classify_inline_query(raw_query)
    if kind == "empty":
        items = [
            _roll_article(
                parse_dice_expression(expr_str),
                title=f"🎲 Бросить {expr_str}",
                description=desc,
            )
            for expr_str, desc in PRESET_DICE
        ]
        items.extend(
            _article(title, desc, html_msg)
            for title, desc, html_msg in build_inline_command_hints(bot_username)
        )
        if user_id is not None:
            active_char = active_store.get_active_character(user_id)
            if active_char is not None:
                stat_items = [
                    _article(title, desc, html_msg)
                    for title, desc, html_msg in build_stat_check_inline_entries(active_char)
                ]
                wpn_items = [
                    _article(
                        title,
                        desc,
                        html_msg,
                        reply_markup=_to_inline_keyboard_dict(kb_rows) if kb_rows else None,
                    )
                    for title, desc, html_msg, kb_rows in build_weapon_inline_entries(
                        active_char, mode="attack", attack_store=active_atk_store
                    )
                ]
                items[1:1] = [_make_char_inline_item(active_char), *wpn_items, *stat_items]
        return items[:50]

    if kind in ("wpn_attack", "wpn_damage", "wpn_all"):
        mode_map = {"wpn_attack": "attack", "wpn_damage": "damage", "wpn_all": "all"}
        active_char = active_store.get_active_character(user_id) if user_id is not None else None
        if active_char is None:
            return [
                _article(
                    title="🔫 У вас нет активного персонажа",
                    description="Создайте персонажа командой /newchar в личке с ботом",
                    message_text="ℹ️ Создайте персонажа командой <code>/newchar</code> в личке с ботом.",
                )
            ]
        entries = build_weapon_inline_entries(
            active_char, mode=mode_map[kind], filter_text=args, attack_store=active_atk_store
        )
        if not entries:
            return [
                _article(
                    title="🔫 В снаряжении нет оружия",
                    description="Добавьте оружие в /char -> Снаряжение",
                    message_text="ℹ️ Добавьте оружие в <code>/char</code> → ⚔️ <b>Снаряжение</b>.",
                )
            ]
        return [
            _article(
                title,
                desc,
                html_msg,
                reply_markup=_to_inline_keyboard_dict(kb_rows) if kb_rows else None,
            )
            for title, desc, html_msg, kb_rows in entries[:50]
        ]

    if kind == "check":
        active_char = active_store.get_active_character(user_id) if user_id is not None else None
        if active_char is None:
            return [
                _article(
                    title="🪪 У вас нет активного персонажа",
                    description="Создайте персонажа командой /newchar в личке с ботом",
                    message_text="ℹ️ Создайте персонажа командой <code>/newchar</code> в личных сообщениях с ботом.",
                )
            ]
        return [
            _article(title, desc, html_msg)
            for title, desc, html_msg in build_stat_check_inline_entries(active_char, args)
        ]

    if kind == "char":
        chars = active_store.list_characters(user_id) if user_id is not None else []
        if not chars:
            return [
                _article(
                    title="🪪 У вас пока нет персонажа",
                    description="Напишите боту /newchar в личные сообщения",
                    message_text="ℹ️ Чтобы создать персонажа, напишите боту в личку команду <code>/newchar</code>.",
                )
            ]
        q_filter = args.lower()
        filtered = [c for c in chars if not q_filter or q_filter in c.name.lower()]
        return [_make_char_inline_item(c) for c in (filtered or chars)[:50]]

    if kind == "encounter":
        active_enc_store = encounter_store
        owner_id = user_id if user_id is not None else 0
        return [
            _article(
                title,
                desc,
                html_msg,
                reply_markup=_to_inline_keyboard_dict(kb_rows) if kb_rows else None,
            )
            for title, desc, html_msg, kb_rows in build_encounter_inline_entries(
                active_enc_store, owner_id, args
            )
        ]

    if kind in ("inv_backpack", "inv_stash", "inv_equipment"):
        bucket = kind[4:]
        b_icon, b_title, _ = BUCKET_META[bucket]
        chars = active_store.list_characters(user_id) if user_id is not None else []
        if not chars:
            return [
                _article(
                    title=f"{b_icon} У вас пока нет персонажа",
                    description="Напишите боту /newchar в личные сообщения",
                    message_text="ℹ️ Чтобы создать персонажа, напишите боту в личку команду <code>/newchar</code>.",
                )
            ]
        q_filter = args.lower()
        filtered = [c for c in chars if not q_filter or q_filter in c.name.lower()]
        return [
            _article(
                title=f"{b_icon} {b_title}: {c.name}",
                description=f"Предметов: {len(c.get_bucket_items(bucket))} | 💰 {c.credits} кр.",
                message_text=format_inventory_html(c, bucket=bucket),
            )
            for c in (filtered or chars)[:50]
        ]

    if kind == "catalog":
        text, rows = render_catalog_view(args or None)
        return [
            _article(
                title="📚 Каталог предметов и экономики",
                description=(
                    f"Категория: {args}" if args else "Открыть интерактивный каталог с кнопками"
                ),
                message_text=text,
                reply_markup=_to_inline_keyboard_dict(rows),
            )
        ]

    if kind == "help":
        return [
            _article(
                title="📖 Справка по командам бота",
                description="Отправить в чат список всех команд и примеров",
                message_text=build_help_html(bot_username),
            )
        ]

    if kind == "loot":
        return [
            _article(
                title,
                desc,
                html_msg,
                reply_markup=_to_inline_keyboard_dict(kb_rows) if kb_rows else None,
            )
            for title, desc, html_msg, kb_rows in build_loot_inline_entries(
                args, drop_store=drop_store, render_drop_fn=render_loot_drop_message
            )
        ]

    try:
        parsed = parse_dice_expression(args)
    except DiceParseError as exc:
        return [
            _article(
                title="⚠️ Неверная формула броска",
                description=f"{exc} Пример: 1d20+5 Атака",
                message_text=(
                    "ℹ️ Примеры бросков: <code>1d20</code>, "
                    "<code>1d20+5 Атака</code>, <code>1d100</code>, <code>2d6+3</code>"
                ),
            )
        ]

    desc = parsed.comment if parsed.comment else "Нажмите, чтобы отправить результат броска"
    results = [
        _roll_article(
            parsed=parsed,
            title=f"🎲 Бросить {parsed.normalized_expr}",
            description=desc,
        )
    ]

    adv = make_d20_variant(parsed, advantage=True)
    dis = make_d20_variant(parsed, advantage=False)
    if adv is not None and dis is not None:
        results.append(
            _roll_article(
                parsed=adv,
                title=f"✨ {parsed.normalized_expr} с преимуществом",
                description=parsed.comment if parsed.comment else "Бросок 2d20, берётся лучший",
                label="преимущество",
            )
        )
        results.append(
            _roll_article(
                parsed=dis,
                title=f"💀 {parsed.normalized_expr} с помехой",
                description=parsed.comment if parsed.comment else "Бросок 2d20, берётся худший",
                label="помеха",
            )
        )

    return results


def _to_inline_keyboard_dict(rows: list[list[tuple[str, str]]]) -> dict[str, Any]:
    return {
        "inline_keyboard": [
            [{"text": label, "callback_data": cb} for label, cb in row]
            for row in rows
        ]
    }


def _send_action_mobile(api: TelegramAPI, chat_id: int, action: BotAction) -> None:
    kb = _to_inline_keyboard_dict(action.keyboard_rows) if action.keyboard_rows else None
    if action.photo_file_id:
        payload: dict[str, Any] = {
            "chat_id": chat_id,
            "photo": action.photo_file_id,
            "caption": action.text,
            "parse_mode": "HTML",
        }
        if kb is not None:
            payload["reply_markup"] = kb
        api.call("sendPhoto", payload)
    else:
        payload = {"chat_id": chat_id, "text": action.text, "parse_mode": "HTML"}
        if kb is not None:
            payload["reply_markup"] = kb
        api.call("sendMessage", payload)


def handle_message(
    api: TelegramAPI,
    msg: dict[str, Any],
    bot_username: str | None,
    flow: CharacterFlow | None = None,
) -> None:
    active_flow = flow if flow is not None else char_flow
    text = (msg.get("text") or "").strip()
    photos = msg.get("photo") or []
    photo_id = photos[-1].get("file_id") if photos else None
    chat_id = msg.get("chat", {}).get("id")
    user_id = msg.get("from", {}).get("id")
    if chat_id is None or (not text and not photo_id):
        return

    if not text.startswith("/") and user_id is not None and active_flow.has_active_session(user_id):
        action = active_flow.handle_user_input(user_id, text=text, photo_file_id=photo_id)
        if action is not None:
            _send_action_mobile(api, chat_id, action)
        return

    if not text:
        return

    cmd_part, _, args = text.partition(" ")
    cmd = cmd_part.split("@", 1)[0].lower()
    reply_markup: dict[str, Any] | None = None

    if cmd in ("/start", "/help"):
        reply = build_help_html(bot_username)
    elif cmd in ("/roll", "/r"):
        raw = args.strip()
        if not raw:
            reply = "Укажите формулу, например: <code>/roll 1d20+5 Атака</code>"
        else:
            try:
                reply = format_roll_html(roll_expression(raw))
            except DiceParseError as exc:
                reply = f"⚠️ {exc}\nПример: <code>/roll 1d20+5 Атака</code>"
    elif cmd in ("/loot", "/лут"):
        raw = args.strip()
        if not raw:
            reply = format_categories_help_html()
        else:
            try:
                parsed = parse_loot_query(raw)
                res = roll_loot(
                    parsed.category_key,
                    modifier=parsed.modifier,
                    count_sides=parsed.count_sides,
                    count_bonus=parsed.count_bonus,
                    comment=parsed.comment,
                )
                header_html = format_loot_header_html(res)
                item_dicts = loot_items_to_dicts(res)
                drop_id = drop_store.create_drop(header_html, item_dicts)
                reply, kb_rows = render_loot_drop_message(drop_id, header_html, item_dicts)
                reply_markup = _to_inline_keyboard_dict(kb_rows)
            except LootError as exc:
                reply = f"⚠️ {exc}\n\n{format_categories_help_html()}"
    elif cmd in ("/items", "/catalog"):
        reply, rows = render_catalog_view(args.strip() or None)
        reply_markup = _to_inline_keyboard_dict(rows)
    elif cmd in ("/encounter", "/enc", "/бой"):
        raw_enc = args.strip()
        if raw_enc:
            diff, party, faction, comp = parse_encounter_query(raw_enc)
            st = encounter_store.create_encounter(user_id or 0, diff, party, faction, comp)
            reply, rows = render_encounter_message(st)
        else:
            reply, rows = render_constructor_message()
        reply_markup = _to_inline_keyboard_dict(rows)
    elif cmd == "/newchar" and user_id is not None:
        _send_action_mobile(api, chat_id, active_flow.start_creation(user_id))
        return
    elif cmd in ("/char", "/me") and user_id is not None:
        bucket = resolve_char_bucket_arg(args)
        _send_action_mobile(
            api, chat_id, active_flow.show_active_character(user_id, bucket=bucket)
        )
        return
    elif cmd in ("/chars",) and user_id is not None:
        _send_action_mobile(api, chat_id, active_flow.show_character_list(user_id))
        return
    elif cmd in ("/shop", "/магазин") and user_id is not None:
        _send_action_mobile(api, chat_id, active_flow.show_shop(user_id))
        return
    elif cmd in ("/craft", "/крафт") and user_id is not None:
        _send_action_mobile(api, chat_id, active_flow.show_craft(user_id))
        return
    elif cmd == "/cancel" and user_id is not None:
        if active_flow.has_active_session(user_id):
            active_flow.cancel_session(user_id)
            reply = "❌ Текущее действие отменено."
        else:
            reply = "Нет активного создания или редактирования персонажа."
    else:
        return

    payload: dict[str, Any] = {"chat_id": chat_id, "text": reply, "parse_mode": "HTML"}
    if reply_markup is not None:
        payload["reply_markup"] = reply_markup
    api.call("sendMessage", payload)


def handle_callback_query(
    api: TelegramAPI,
    cb: dict[str, Any],
    flow: CharacterFlow | None = None,
    atk_store: AttackStore | None = None,
    enc_store: EncounterStore | None = None,
) -> None:
    active_flow = flow if flow is not None else char_flow
    active_atk_store = atk_store if atk_store is not None else attack_store
    active_enc_store = enc_store if enc_store is not None else encounter_store
    data = cb.get("data") or ""
    cb_id = cb.get("id")
    user_id = cb.get("from", {}).get("id")
    msg = cb.get("message") or {}
    chat_id = msg.get("chat", {}).get("id")
    message_id = msg.get("message_id")
    inline_message_id = cb.get("inline_message_id")
    alert_text: str | None = None

    if data.startswith(CATALOG_CB_PREFIX) and (
        (chat_id is not None and message_id is not None) or inline_message_id is not None
    ):
        target = data[len(CATALOG_CB_PREFIX) :]
        text, rows = render_catalog_view(target)
        edit_payload: dict[str, Any] = {
            "text": text,
            "parse_mode": "HTML",
            "reply_markup": _to_inline_keyboard_dict(rows),
        }
        if inline_message_id is not None:
            edit_payload["inline_message_id"] = inline_message_id
        else:
            edit_payload["chat_id"] = chat_id
            edit_payload["message_id"] = message_id
        try:
            api.call("editMessageText", edit_payload)
        except urllib.error.HTTPError as exc:
            if exc.code != 400:
                raise
    elif data.startswith(CHAR_CB_PREFIX) and user_id is not None:
        action = active_flow.handle_callback(user_id, data)
        alert_text = action.alert_text
        if not action.text:
            if cb_id is not None:
                api.call(
                    "answerCallbackQuery",
                    {
                        "callback_query_id": cb_id,
                        "text": alert_text or "",
                        "show_alert": bool(alert_text),
                    },
                )
            return
        kb = _to_inline_keyboard_dict(action.keyboard_rows) if action.keyboard_rows else None
        if action.edit_current and chat_id is not None and message_id is not None:
            has_photo = bool(msg.get("photo"))
            method = "editMessageCaption" if has_photo else "editMessageText"
            edit_payload = {
                "chat_id": chat_id,
                "message_id": message_id,
                "parse_mode": "HTML",
            }
            edit_payload["caption" if has_photo else "text"] = action.text
            if kb is not None:
                edit_payload["reply_markup"] = kb
            try:
                api.call(method, edit_payload)
            except urllib.error.HTTPError as exc:
                if exc.code != 400:
                    raise
                _send_action_mobile(api, chat_id, action)
        elif chat_id is not None:
            _send_action_mobile(api, chat_id, action)
    elif data.startswith(TAKE_CB_PREFIX) and user_id is not None:
        parts = data[len(TAKE_CB_PREFIX) :].split(":")
        if len(parts) == 2 and parts[1].isdigit():
            drop_id, item_idx = parts[0], int(parts[1])
            char = char_store.get_active_character(user_id)
            if char is None:
                alert_text = "Сначала создайте персонажа командой /newchar в личке с ботом!"
                if cb_id is not None:
                    api.call(
                        "answerCallbackQuery",
                        {"callback_query_id": cb_id, "text": alert_text, "show_alert": True},
                    )
                return

            inj_loot = get_injury_debuffs(char.injuries)
            loot_cost = ENERGY_LOOT_COST + inj_loot.loot_energy_extra
            if char.energy < loot_cost:
                alert_text = (
                    f"⚠️ Недостаточно энергии ({char.energy}/{char.max_energy} ⚡, нужно {loot_cost} ⚡)! "
                    "Поешьте или восстановите энергию в карточке."
                )
                if cb_id is not None:
                    api.call(
                        "answerCallbackQuery",
                        {"callback_query_id": cb_id, "text": alert_text, "show_alert": True},
                    )
                return

            ok, alert_text, claimed, header_html, all_items = drop_store.claim_item(
                drop_id, item_idx, user_id, char.name
            )
            if ok and claimed is not None and header_html is not None and all_items is not None:
                char_store.spend_energy(user_id, char.id, loot_cost)
                updated_after_take = char_store.add_inventory_item(
                    user_id,
                    char.id,
                    InventoryItem(
                        name=str(claimed["name"]),
                        qty=1,
                        price=int(claimed.get("price", 0)),
                        rarity=str(claimed.get("rarity", "")),
                        condition=str(claimed.get("condition", "")),
                        tags=tuple(str(t) for t in (claimed.get("tags") or ())),
                    ),
                )
                if updated_after_take is not None:
                    bp_lim = get_backpack_soft_limit(updated_after_take)
                    if len(updated_after_take.inventory_items) >= bp_lim:
                        alert_text = f"{alert_text} (⚠️ Рюкзак: {len(updated_after_take.inventory_items)}/{bp_lim})"
                msg_html, kb_rows = render_loot_drop_message(drop_id, header_html, all_items)
                edit_payload = {
                    "text": msg_html,
                    "parse_mode": "HTML",
                    "reply_markup": _to_inline_keyboard_dict(kb_rows),
                }
                if inline_message_id is not None:
                    edit_payload["inline_message_id"] = inline_message_id
                elif chat_id is not None and message_id is not None:
                    edit_payload["chat_id"] = chat_id
                    edit_payload["message_id"] = message_id
                try:
                    api.call("editMessageText", edit_payload)
                except urllib.error.HTTPError as exc:
                    if exc.code != 400:
                        raise
            if cb_id is not None:
                api.call(
                    "answerCallbackQuery",
                    {"callback_query_id": cb_id, "text": alert_text, "show_alert": not ok},
                )
            return
    elif data.startswith(WPN_SHOT_CB_PREFIX) and user_id is not None:
        parts = data[len(WPN_SHOT_CB_PREFIX) :].split(":")
        if len(parts) in (2, 3) and parts[1].isdigit():
            attack_id, cost = parts[0], int(parts[1])
            headshot = len(parts) == 3 and parts[2] == "h"
            ok, msg_alert, new_text, kb_rows = active_atk_store.apply_shot(
                attack_id, user_id, cost, active_flow.store, headshot=headshot
            )
            if ok and new_text is not None:
                edit_payload = {
                    "text": new_text,
                    "parse_mode": "HTML",
                }
                if kb_rows:
                    edit_payload["reply_markup"] = _to_inline_keyboard_dict(kb_rows)
                if inline_message_id is not None:
                    edit_payload["inline_message_id"] = inline_message_id
                elif chat_id is not None and message_id is not None:
                    edit_payload["chat_id"] = chat_id
                    edit_payload["message_id"] = message_id
                try:
                    api.call("editMessageText", edit_payload)
                except urllib.error.HTTPError as exc:
                    if exc.code != 400:
                        raise
            if cb_id is not None:
                api.call(
                    "answerCallbackQuery",
                    {"callback_query_id": cb_id, "text": msg_alert, "show_alert": not ok},
                )
            return
    elif data.startswith(WPN_DMG_CB_PREFIX) and user_id is not None:
        attack_id = data[len(WPN_DMG_CB_PREFIX) :]
        ok, msg_alert, new_text, kb_rows = active_atk_store.apply_damage(attack_id, user_id)
        if ok and new_text is not None:
            edit_payload = {
                "text": new_text,
                "parse_mode": "HTML",
            }
            if kb_rows:
                edit_payload["reply_markup"] = _to_inline_keyboard_dict(kb_rows)
            if inline_message_id is not None:
                edit_payload["inline_message_id"] = inline_message_id
            elif chat_id is not None and message_id is not None:
                edit_payload["chat_id"] = chat_id
                edit_payload["message_id"] = message_id
            try:
                api.call("editMessageText", edit_payload)
            except urllib.error.HTTPError as exc:
                if exc.code != 400:
                    raise

        if cb_id is not None:
            api.call(
                "answerCallbackQuery",
                {"callback_query_id": cb_id, "text": msg_alert, "show_alert": not ok},
            )
        return
    elif data.startswith(WPN_RELOAD_CB_PREFIX) and user_id is not None:
        attack_id = data[len(WPN_RELOAD_CB_PREFIX) :]
        ok, msg_alert, new_text, kb_rows = active_atk_store.apply_reload(
            attack_id, user_id, active_flow.store
        )
        if ok and new_text is not None:
            edit_payload = {
                "text": new_text,
                "parse_mode": "HTML",
            }
            if kb_rows:
                edit_payload["reply_markup"] = _to_inline_keyboard_dict(kb_rows)
            if inline_message_id is not None:
                edit_payload["inline_message_id"] = inline_message_id
            elif chat_id is not None and message_id is not None:
                edit_payload["chat_id"] = chat_id
                edit_payload["message_id"] = message_id
            try:
                api.call("editMessageText", edit_payload)
            except urllib.error.HTTPError as exc:
                if exc.code != 400:
                    raise

        if cb_id is not None:
            api.call(
                "answerCallbackQuery",
                {"callback_query_id": cb_id, "text": msg_alert, "show_alert": not ok},
            )
        return

    elif data.startswith(ENC_CB_PREFIX) and user_id is not None:
        outcome = handle_encounter_callback(
            data,
            user_id,
            active_enc_store,
            drop_store,
            char_store=active_flow.store,
            can_send_message=(chat_id is not None),
        )
        if outcome.ok and outcome.edit_text is not None:
            edit_payload = {
                "text": outcome.edit_text,
                "parse_mode": "HTML",
            }
            if outcome.edit_kb:
                edit_payload["reply_markup"] = _to_inline_keyboard_dict(outcome.edit_kb)
            if inline_message_id is not None:
                edit_payload["inline_message_id"] = inline_message_id
            elif chat_id is not None and message_id is not None:
                edit_payload["chat_id"] = chat_id
                edit_payload["message_id"] = message_id
            try:
                api.call("editMessageText", edit_payload)
            except urllib.error.HTTPError as exc:
                if exc.code != 400:
                    raise
        if outcome.ok and outcome.extra_msg_text is not None and chat_id is not None:
            msg_payload: dict[str, Any] = {
                "chat_id": chat_id,
                "text": outcome.extra_msg_text,
                "parse_mode": "HTML",
            }
            if outcome.extra_msg_kb:
                msg_payload["reply_markup"] = _to_inline_keyboard_dict(outcome.extra_msg_kb)
            api.call("sendMessage", msg_payload)
        if outcome.ok and outcome.notify_user_id is not None and outcome.notify_text:
            try:
                api.call(
                    "sendMessage",
                    {
                        "chat_id": outcome.notify_user_id,
                        "text": outcome.notify_text,
                        "parse_mode": "HTML",
                    },
                )
            except Exception:
                pass
        if cb_id is not None:
            api.call(
                "answerCallbackQuery",
                {
                    "callback_query_id": cb_id,
                    "text": outcome.alert_text,
                    "show_alert": not outcome.ok,
                },
            )
        return

    if cb_id is not None:
        ans_payload: dict[str, Any] = {"callback_query_id": cb_id}
        if alert_text:
            ans_payload["text"] = alert_text
        api.call("answerCallbackQuery", ans_payload)


def run_polling(api: TelegramAPI) -> None:
    me = api.call("getMe")
    bot_username = me.get("username")
    api.call("deleteWebhook", {"drop_pending_updates": True})
    logger.info("Бот @%s запущен (мобильный режим без зависимостей).", bot_username)

    offset = 0
    while True:
        try:
            updates = api.call(
                "getUpdates",
                {
                    "offset": offset,
                    "timeout": 30,
                    "allowed_updates": ["message", "inline_query", "callback_query"],
                },
            )
            for upd in updates or []:
                offset = max(offset, upd["update_id"] + 1)
                if "inline_query" in upd:
                    iq = upd["inline_query"]
                    iq_user_id = iq.get("from", {}).get("id")
                    results = build_inline_results(
                        iq.get("query", ""),
                        bot_username=bot_username,
                        user_id=iq_user_id,
                    )
                    api.call(
                        "answerInlineQuery",
                        {
                            "inline_query_id": iq["id"],
                            "results": results,
                            "cache_time": 0,
                            "is_personal": True,
                        },
                    )
                elif "message" in upd:
                    handle_message(api, upd["message"], bot_username)
                elif "callback_query" in upd:
                    handle_callback_query(api, upd["callback_query"])
        except (urllib.error.URLError, TimeoutError, RuntimeError) as exc:
            logger.warning("Ошибка сети/API: %s. Повтор через 3 сек...", exc)
            time.sleep(3)


def main() -> None:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(levelname)s] %(message)s",
    )
    token = load_token()
    api = TelegramAPI(token)
    try:
        run_polling(api)
    except KeyboardInterrupt:
        logger.info("Остановка бота.")


if __name__ == "__main__":
    main()
