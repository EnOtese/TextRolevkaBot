import asyncio
import logging
import os
import uuid

from typing import Any, Awaitable, Callable

from aiogram import BaseMiddleware, Bot, Dispatcher, F, Router
from aiogram.client.default import DefaultBotProperties
from aiogram.client.session.aiohttp import AiohttpSession
from aiogram.enums import ParseMode
from aiogram.exceptions import TelegramBadRequest
from aiogram.filters import Command, CommandObject, CommandStart
from aiogram.types import (
    BotCommand,
    CallbackQuery,
    InlineKeyboardButton,
    InlineKeyboardMarkup,
    InlineQuery,
    InlineQueryResultArticle,
    InlineQueryResultCachedPhoto,
    InputTextMessageContent,
    Message,
    TelegramObject,
    Update,
    User,
)
from dotenv import load_dotenv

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
    get_clothing_modifiers,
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

router = Router()
char_store = CharacterStore()
drop_store = LootDropStore()
attack_store = AttackStore()
encounter_store = EncounterStore()
char_flow = CharacterFlow(char_store)


async def _send_bot_action(message: Message, action: BotAction) -> None:
    kb = _to_inline_keyboard(action.keyboard_rows) if action.keyboard_rows else None
    if action.photo_file_id:
        await message.answer_photo(
            photo=action.photo_file_id,
            caption=action.text,
            reply_markup=kb,
        )
    else:
        await message.answer(action.text, reply_markup=kb)


def _make_char_inline_item(c: Character) -> InlineQueryResultCachedPhoto | InlineQueryResultArticle:
    desc = f"❤️ {c.hp}/{c.max_hp} | 💰 {c.credits} кр."
    if c.photo_file_id:
        return InlineQueryResultCachedPhoto(
            id=str(uuid.uuid4()),
            photo_file_id=c.photo_file_id,
            title=f"🪪 {c.name}",
            description=desc,
            caption=format_character_html(c, for_caption=True),
        )
    return InlineQueryResultArticle(
        id=str(uuid.uuid4()),
        title=f"🪪 {c.name}",
        description=desc,
        input_message_content=InputTextMessageContent(message_text=format_character_html(c)),
    )


def _make_roll_article(
    parsed: ParsedExpression,
    title: str,
    description: str,
    label: str | None = None,
) -> InlineQueryResultArticle:
    result = roll_expression(parsed)
    return InlineQueryResultArticle(
        id=str(uuid.uuid4()),
        title=title,
        description=description,
        input_message_content=InputTextMessageContent(
            message_text=format_roll_html(result, label=label),
        ),
    )


@router.message(CommandStart())
@router.message(Command("help"))
async def cmd_help(message: Message) -> None:
    me = await message.bot.me()
    await message.answer(build_help_html(me.username))


def _to_inline_keyboard(rows: list[list[tuple[str, str]]]) -> InlineKeyboardMarkup:
    return InlineKeyboardMarkup(
        inline_keyboard=[
            [InlineKeyboardButton(text=label, callback_data=cb) for label, cb in row]
            for row in rows
        ]
    )


@router.message(Command("items", "catalog"))
async def cmd_items(message: Message, command: CommandObject) -> None:
    target = (command.args or "").strip() or None
    text, rows = render_catalog_view(target)
    await message.answer(text, reply_markup=_to_inline_keyboard(rows))


@router.message(Command("newchar"))
async def cmd_newchar(message: Message) -> None:
    if message.from_user is None:
        return
    await _send_bot_action(message, char_flow.start_creation(message.from_user.id))


@router.message(Command("char", "me"))
async def cmd_char(message: Message, command: CommandObject) -> None:
    if message.from_user is None:
        return
    bucket = resolve_char_bucket_arg(command.args or "")
    await _send_bot_action(
        message, char_flow.show_active_character(message.from_user.id, bucket=bucket)
    )


@router.message(Command("chars"))
async def cmd_chars(message: Message) -> None:
    if message.from_user is None:
        return
    await _send_bot_action(message, char_flow.show_character_list(message.from_user.id))


@router.message(Command("shop", "магазин"))
async def cmd_shop(message: Message) -> None:
    if message.from_user is None:
        return
    await _send_bot_action(message, char_flow.show_shop(message.from_user.id))


@router.message(Command("craft", "крафт"))
async def cmd_craft(message: Message) -> None:
    if message.from_user is None:
        return
    await _send_bot_action(message, char_flow.show_craft(message.from_user.id))


@router.message(Command("cancel"))
async def cmd_cancel(message: Message) -> None:
    if message.from_user is None:
        return
    if char_flow.has_active_session(message.from_user.id):
        char_flow.cancel_session(message.from_user.id)
        await message.answer("❌ Текущее действие отменено.")
    else:
        await message.answer("Нет активного создания или редактирования персонажа.")


@router.callback_query(F.data.startswith(CHAR_CB_PREFIX))
async def cb_character(callback: CallbackQuery) -> None:
    if callback.data is None or callback.from_user is None:
        await callback.answer()
        return
    action = char_flow.handle_callback(callback.from_user.id, callback.data)
    kb = _to_inline_keyboard(action.keyboard_rows) if action.keyboard_rows else None

    if not action.text:
        await callback.answer(action.alert_text, show_alert=bool(action.alert_text))
        return

    if action.edit_current and callback.message is not None:
        has_photo = bool(callback.message.photo)
        try:
            if has_photo:
                await callback.message.edit_caption(caption=action.text, reply_markup=kb)
            else:
                await callback.message.edit_text(action.text, reply_markup=kb)
        except TelegramBadRequest as exc:
            if "message is not modified" not in str(exc):
                await _send_bot_action(callback.message, action)
    elif callback.message is not None:
        await _send_bot_action(callback.message, action)

    await callback.answer(action.alert_text)


@router.callback_query(F.data.startswith(CATALOG_CB_PREFIX))
async def cb_catalog(callback: CallbackQuery) -> None:
    if callback.data is None:
        await callback.answer()
        return
    target = callback.data[len(CATALOG_CB_PREFIX) :]
    text, rows = render_catalog_view(target)
    kb = _to_inline_keyboard(rows)
    try:
        if callback.message is not None:
            await callback.message.edit_text(text, reply_markup=kb)
        elif callback.inline_message_id is not None:
            await callback.bot.edit_message_text(
                text=text,
                inline_message_id=callback.inline_message_id,
                reply_markup=kb,
            )
    except TelegramBadRequest as exc:
        if "message is not modified" not in str(exc):
            raise
    await callback.answer()


@router.message(Command("loot"))
async def cmd_loot(message: Message, command: CommandObject) -> None:
    raw = (command.args or "").strip()
    if not raw:
        await message.answer(format_categories_help_html())
        return

    try:
        parsed = parse_loot_query(raw)
        loot_bonus = 0
        if message.from_user is not None:
            active_char = char_store.get_active_character(message.from_user.id)
            if active_char is not None:
                loot_bonus = get_clothing_modifiers(active_char)["loot"]
        result = roll_loot(
            parsed.category_key,
            modifier=parsed.modifier + loot_bonus,
            count_sides=parsed.count_sides,
            count_bonus=parsed.count_bonus,
            comment=parsed.comment,
        )
    except LootError as exc:
        await message.answer(f"⚠️ {exc}\n\n{format_categories_help_html()}")
        return

    header_html = format_loot_header_html(result)
    item_dicts = loot_items_to_dicts(result)
    drop_id = drop_store.create_drop(header_html, item_dicts)
    msg_html, kb_rows = render_loot_drop_message(drop_id, header_html, item_dicts)
    await message.answer(msg_html, reply_markup=_to_inline_keyboard(kb_rows))


@router.callback_query(F.data.startswith(TAKE_CB_PREFIX))
async def cb_take_loot(callback: CallbackQuery) -> None:
    if callback.data is None or callback.from_user is None:
        await callback.answer()
        return
    parts = callback.data[len(TAKE_CB_PREFIX) :].split(":")
    if len(parts) != 2 or not parts[1].isdigit():
        await callback.answer("Некорректные данные.", show_alert=True)
        return
    drop_id, item_idx = parts[0], int(parts[1])

    char = char_store.get_active_character(callback.from_user.id)
    if char is None:
        await callback.answer(
            "Сначала создайте персонажа командой /newchar в личке с ботом!",
            show_alert=True,
        )
        return
    inj_loot = get_injury_debuffs(char.injuries)
    loot_cost = ENERGY_LOOT_COST + inj_loot.loot_energy_extra
    if char.energy < loot_cost:
        await callback.answer(
            f"⚠️ Недостаточно энергии ({char.energy}/{char.max_energy} ⚡, нужно {loot_cost} ⚡)! Поешьте или восстановите энергию в карточке.",
            show_alert=True,
        )
        return

    ok, alert_msg, claimed, header_html, all_items = drop_store.claim_item(
        drop_id, item_idx, callback.from_user.id, char.name
    )
    if ok and claimed is not None and header_html is not None and all_items is not None:
        char_store.spend_energy(callback.from_user.id, char.id, loot_cost)
        updated_after_take = char_store.add_inventory_item(
            callback.from_user.id,
            char.id,
            InventoryItem.from_dict({**claimed, "qty": 1}),
        )
        if updated_after_take is not None:
            bp_lim = get_backpack_soft_limit(updated_after_take)
            if len(updated_after_take.inventory_items) >= bp_lim:
                alert_msg = f"{alert_msg} (⚠️ Рюкзак: {len(updated_after_take.inventory_items)}/{bp_lim})"
        msg_html, kb_rows = render_loot_drop_message(drop_id, header_html, all_items)
        kb = _to_inline_keyboard(kb_rows)
        try:
            if callback.message is not None:
                await callback.message.edit_text(msg_html, reply_markup=kb)
            elif callback.inline_message_id is not None:
                await callback.bot.edit_message_text(
                    text=msg_html,
                    inline_message_id=callback.inline_message_id,
                    reply_markup=kb,
                )
        except TelegramBadRequest as exc:
            if "message is not modified" not in str(exc):
                raise

    await callback.answer(alert_msg, show_alert=not ok)


@router.callback_query(F.data.startswith(WPN_SHOT_CB_PREFIX))
async def cb_weapon_shot(callback: CallbackQuery) -> None:
    if callback.data is None or callback.from_user is None:
        await callback.answer()
        return
    parts = callback.data[len(WPN_SHOT_CB_PREFIX) :].split(":")
    if len(parts) not in (2, 3) or not parts[1].isdigit():
        await callback.answer("Некорректные данные.", show_alert=True)
        return
    attack_id, cost = parts[0], int(parts[1])
    headshot = len(parts) == 3 and parts[2] == "h"
    ok, msg, new_text, kb_rows = attack_store.apply_shot(
        attack_id, callback.from_user.id, cost, char_store, headshot=headshot
    )
    if ok and new_text is not None:
        kb = _to_inline_keyboard(kb_rows) if kb_rows else None
        try:
            if callback.message is not None:
                await callback.message.edit_text(new_text, reply_markup=kb)
            elif callback.inline_message_id is not None:
                await callback.bot.edit_message_text(
                    text=new_text,
                    inline_message_id=callback.inline_message_id,
                    reply_markup=kb,
                )
        except TelegramBadRequest as exc:
            if "message is not modified" not in str(exc):
                raise
    await callback.answer(msg, show_alert=not ok)


async def _edit_attack_callback_message(
    callback: CallbackQuery,
    new_text: str,
    kb_rows: list[list[tuple[str, str]]] | None,
) -> None:
    kb = _to_inline_keyboard(kb_rows) if kb_rows else None
    try:
        if callback.message is not None:
            await callback.message.edit_text(new_text, reply_markup=kb)
        elif callback.inline_message_id is not None:
            await callback.bot.edit_message_text(
                text=new_text,
                inline_message_id=callback.inline_message_id,
                reply_markup=kb,
            )
    except TelegramBadRequest as exc:
        if "message is not modified" not in str(exc):
            raise


@router.callback_query(F.data.startswith(WPN_DMG_CB_PREFIX))
async def cb_weapon_damage(callback: CallbackQuery) -> None:
    if callback.data is None or callback.from_user is None:
        await callback.answer()
        return
    attack_id = callback.data[len(WPN_DMG_CB_PREFIX) :]
    ok, msg, new_text, kb_rows = attack_store.apply_damage(
        attack_id, callback.from_user.id
    )
    if ok and new_text is not None:
        await _edit_attack_callback_message(callback, new_text, kb_rows)
    await callback.answer(msg, show_alert=not ok)


@router.callback_query(F.data.startswith(WPN_RELOAD_CB_PREFIX))
async def cb_weapon_reload(callback: CallbackQuery) -> None:
    if callback.data is None or callback.from_user is None:
        await callback.answer()
        return
    attack_id = callback.data[len(WPN_RELOAD_CB_PREFIX) :]
    ok, msg, new_text, kb_rows = attack_store.apply_reload(
        attack_id, callback.from_user.id, char_store
    )
    if ok and new_text is not None:
        await _edit_attack_callback_message(callback, new_text, kb_rows)
    await callback.answer(msg, show_alert=not ok)


@router.message(Command("encounter", "enc", "бой"))
async def cmd_encounter(message: Message, command: CommandObject) -> None:
    raw = (command.args or "").strip()
    user_id = message.from_user.id if message.from_user else 0
    if raw:
        diff, party, faction, comp = parse_encounter_query(raw)
        state = encounter_store.create_encounter(user_id, diff, party, faction, comp)
        text, kb_rows = render_encounter_message(state)
    else:
        text, kb_rows = render_constructor_message()
    await message.answer(text, reply_markup=_to_inline_keyboard(kb_rows))


@router.callback_query(F.data.startswith(ENC_CB_PREFIX))
async def cb_encounter(callback: CallbackQuery) -> None:
    if callback.data is None or callback.from_user is None:
        await callback.answer()
        return
    try:
        outcome = handle_encounter_callback(
            callback.data,
            callback.from_user.id,
            encounter_store,
            drop_store,
            char_store=char_store,
            can_send_message=(callback.message is not None),
        )
        if outcome.ok and outcome.edit_text is not None:
            try:
                await _edit_attack_callback_message(callback, outcome.edit_text, outcome.edit_kb)
            except Exception as exc:
                logging.exception("Failed to edit encounter message: %s", exc)
                await callback.answer(f"⚠️ Ошибка обновления окна: {exc}", show_alert=True)
                return
        if outcome.ok and outcome.extra_msg_text is not None and callback.message is not None:
            loot_kb = _to_inline_keyboard(outcome.extra_msg_kb) if outcome.extra_msg_kb else None
            await callback.message.answer(outcome.extra_msg_text, reply_markup=loot_kb)
        if outcome.ok and outcome.notify_user_id is not None and outcome.notify_text:
            try:
                await callback.bot.send_message(
                    chat_id=outcome.notify_user_id,
                    text=outcome.notify_text,
                )
            except Exception as exc:
                logging.debug("DM turn notify skipped for %s: %s", outcome.notify_user_id, exc)
        await callback.answer((outcome.alert_text or "")[:190], show_alert=not outcome.ok)
    except Exception as exc:
        logging.exception("Encounter callback error: %s", exc)
        await callback.answer(f"⚠️ Ошибка боя: {exc}"[:190], show_alert=True)


@router.message(Command("roll", "r"))
async def cmd_roll(message: Message, command: CommandObject) -> None:
    raw = (command.args or "").strip()
    if not raw:
        await message.answer("Укажите формулу, например: <code>/roll 1d20+5 Атака</code>")
        return

    try:
        result = roll_expression(raw)
    except DiceParseError as exc:
        await message.answer(f"⚠️ {exc}\nПример: <code>/roll 1d20+5 Атака</code>")
        return

    await message.answer(format_roll_html(result))


@router.inline_query()
async def inline_roll(query: InlineQuery) -> None:
    kind, args = classify_inline_query(query.query)
    results: list[InlineQueryResultArticle] = []

    if kind == "empty":
        me = await query.bot.me()
        for expr_str, desc in PRESET_DICE:
            parsed = parse_dice_expression(expr_str)
            results.append(
                _make_roll_article(
                    parsed=parsed,
                    title=f"🎲 Бросить {expr_str}",
                    description=desc,
                )
            )
        for title, desc, html_msg in build_inline_command_hints(me.username):
            results.append(
                InlineQueryResultArticle(
                    id=str(uuid.uuid4()),
                    title=title,
                    description=desc,
                    input_message_content=InputTextMessageContent(message_text=html_msg),
                )
            )
        if query.from_user is not None:
            active_char = char_store.get_active_character(query.from_user.id)
            if active_char is not None:
                stat_items = [
                    InlineQueryResultArticle(
                        id=str(uuid.uuid4()),
                        title=title,
                        description=desc,
                        input_message_content=InputTextMessageContent(message_text=html_msg),
                    )
                    for title, desc, html_msg in build_stat_check_inline_entries(active_char)
                ]
                wpn_items = [
                    InlineQueryResultArticle(
                        id=str(uuid.uuid4()),
                        title=title,
                        description=desc,
                        reply_markup=_to_inline_keyboard(kb_rows) if kb_rows else None,
                        input_message_content=InputTextMessageContent(message_text=html_msg),
                    )
                    for title, desc, html_msg, kb_rows in build_weapon_inline_entries(
                        active_char, mode="attack", attack_store=attack_store
                    )
                ]
                results[1:1] = [_make_char_inline_item(active_char), *wpn_items, *stat_items]
        await query.answer(results[:50], cache_time=0, is_personal=True)
        return

    if kind in ("wpn_attack", "wpn_damage", "wpn_all"):
        mode_map = {"wpn_attack": "attack", "wpn_damage": "damage", "wpn_all": "all"}
        active_char = char_store.get_active_character(query.from_user.id) if query.from_user else None
        if active_char is None:
            results.append(
                InlineQueryResultArticle(
                    id=str(uuid.uuid4()),
                    title="🔫 У вас нет активного персонажа",
                    description="Создайте персонажа командой /newchar в личке с ботом",
                    input_message_content=InputTextMessageContent(
                        message_text="ℹ️ Создайте персонажа командой <code>/newchar</code> в личке с ботом."
                    ),
                )
            )
        else:
            entries = build_weapon_inline_entries(
                active_char, mode=mode_map[kind], filter_text=args, attack_store=attack_store
            )
            if not entries:
                results.append(
                    InlineQueryResultArticle(
                        id=str(uuid.uuid4()),
                        title="🔫 В снаряжении нет оружия",
                        description="Добавьте оружие в /char -> Снаряжение",
                        input_message_content=InputTextMessageContent(
                            message_text="ℹ️ Добавьте оружие в <code>/char</code> → ⚔️ <b>Снаряжение</b>."
                        ),
                    )
                )
            else:
                for title, desc, html_msg, kb_rows in entries[:50]:
                    results.append(
                        InlineQueryResultArticle(
                            id=str(uuid.uuid4()),
                            title=title,
                            description=desc,
                            reply_markup=_to_inline_keyboard(kb_rows) if kb_rows else None,
                            input_message_content=InputTextMessageContent(message_text=html_msg),
                        )
                    )
        await query.answer(results, cache_time=0, is_personal=True)
        return

    if kind == "check":
        active_char = char_store.get_active_character(query.from_user.id) if query.from_user else None
        if active_char is None:
            results.append(
                InlineQueryResultArticle(
                    id=str(uuid.uuid4()),
                    title="🪪 У вас нет активного персонажа",
                    description="Создайте персонажа командой /newchar в личке с ботом",
                    input_message_content=InputTextMessageContent(
                        message_text="ℹ️ Создайте персонажа командой <code>/newchar</code> в личных сообщениях с ботом."
                    ),
                )
            )
        else:
            for title, desc, html_msg in build_stat_check_inline_entries(active_char, args):
                results.append(
                    InlineQueryResultArticle(
                        id=str(uuid.uuid4()),
                        title=title,
                        description=desc,
                        input_message_content=InputTextMessageContent(message_text=html_msg),
                    )
                )
        await query.answer(results, cache_time=0, is_personal=True)
        return

    if kind == "char":
        chars = char_store.list_characters(query.from_user.id) if query.from_user else []
        if not chars:
            results.append(
                InlineQueryResultArticle(
                    id=str(uuid.uuid4()),
                    title="🪪 У вас пока нет персонажа",
                    description="Напишите боту /newchar в личные сообщения",
                    input_message_content=InputTextMessageContent(
                        message_text="ℹ️ Чтобы создать персонажа, напишите боту в личку команду <code>/newchar</code>."
                    ),
                )
            )
        else:
            query_filter = args.lower()
            filtered = [c for c in chars if not query_filter or query_filter in c.name.lower()]
            for c in (filtered or chars)[:50]:
                results.append(_make_char_inline_item(c))
        await query.answer(results, cache_time=0, is_personal=True)
        return

    if kind == "encounter":
        owner_id = query.from_user.id if query.from_user else 0
        for title, desc, html_msg, kb_rows in build_encounter_inline_entries(
            encounter_store, owner_id, args
        ):
            results.append(
                InlineQueryResultArticle(
                    id=str(uuid.uuid4()),
                    title=title,
                    description=desc,
                    reply_markup=_to_inline_keyboard(kb_rows) if kb_rows else None,
                    input_message_content=InputTextMessageContent(message_text=html_msg),
                )
            )
        await query.answer(results[:50], cache_time=0, is_personal=True)
        return

    if kind in ("inv_backpack", "inv_stash", "inv_equipment"):
        bucket = kind[4:]
        b_icon, b_title, _ = BUCKET_META[bucket]
        chars = char_store.list_characters(query.from_user.id) if query.from_user else []
        if not chars:
            results.append(
                InlineQueryResultArticle(
                    id=str(uuid.uuid4()),
                    title=f"{b_icon} У вас пока нет персонажа",
                    description="Напишите боту /newchar в личные сообщения",
                    input_message_content=InputTextMessageContent(
                        message_text="ℹ️ Чтобы создать персонажа, напишите боту в личку команду <code>/newchar</code>."
                    ),
                )
            )
        else:
            query_filter = args.lower()
            filtered = [c for c in chars if not query_filter or query_filter in c.name.lower()]
            for c in (filtered or chars)[:50]:
                results.append(
                    InlineQueryResultArticle(
                        id=str(uuid.uuid4()),
                        title=f"{b_icon} {b_title}: {c.name}",
                        description=f"Предметов: {len(c.get_bucket_items(bucket))} | 💰 {c.credits} кр.",
                        input_message_content=InputTextMessageContent(
                            message_text=format_inventory_html(c, bucket=bucket)
                        ),
                    )
                )
        await query.answer(results, cache_time=0, is_personal=True)
        return

    if kind == "catalog":
        text, rows = render_catalog_view(args or None)
        results.append(
            InlineQueryResultArticle(
                id=str(uuid.uuid4()),
                title="📚 Каталог предметов и экономики",
                description=(
                    f"Категория: {args}" if args else "Открыть интерактивный каталог с кнопками"
                ),
                reply_markup=_to_inline_keyboard(rows),
                input_message_content=InputTextMessageContent(message_text=text),
            )
        )
        await query.answer(results, cache_time=0, is_personal=True)
        return

    if kind == "help":
        me = await query.bot.me()
        results.append(
            InlineQueryResultArticle(
                id=str(uuid.uuid4()),
                title="📖 Справка по командам бота",
                description="Отправить в чат список всех команд и примеров",
                input_message_content=InputTextMessageContent(
                    message_text=build_help_html(me.username)
                ),
            )
        )
        await query.answer(results, cache_time=0, is_personal=True)
        return

    if kind == "loot":
        for title, desc, html_msg, kb_rows in build_loot_inline_entries(
            args, drop_store=drop_store, render_drop_fn=render_loot_drop_message
        ):
            results.append(
                InlineQueryResultArticle(
                    id=str(uuid.uuid4()),
                    title=title,
                    description=desc,
                    reply_markup=_to_inline_keyboard(kb_rows) if kb_rows else None,
                    input_message_content=InputTextMessageContent(message_text=html_msg),
                )
            )
        await query.answer(results, cache_time=0, is_personal=True)
        return

    try:
        parsed = parse_dice_expression(args)
    except DiceParseError as exc:
        results.append(
            InlineQueryResultArticle(
                id=str(uuid.uuid4()),
                title="⚠️ Неверная формула броска",
                description=f"{exc} Пример: 1d20+5 Атака",
                input_message_content=InputTextMessageContent(
                    message_text=(
                        "ℹ️ Примеры бросков: <code>1d20</code>, "
                        "<code>1d20+5 Атака</code>, <code>1d100</code>, <code>2d6+3</code>"
                    )
                ),
            )
        )
        await query.answer(results, cache_time=0, is_personal=True)
        return

    desc = parsed.comment if parsed.comment else "Нажмите, чтобы отправить результат броска"
    results.append(
        _make_roll_article(
            parsed=parsed,
            title=f"🎲 Бросить {parsed.normalized_expr}",
            description=desc,
        )
    )

    adv = make_d20_variant(parsed, advantage=True)
    dis = make_d20_variant(parsed, advantage=False)
    if adv is not None and dis is not None:
        results.append(
            _make_roll_article(
                parsed=adv,
                title=f"✨ {parsed.normalized_expr} с преимуществом",
                description=parsed.comment if parsed.comment else "Бросок 2d20, берётся лучший",
                label="преимущество",
            )
        )
        results.append(
            _make_roll_article(
                parsed=dis,
                title=f"💀 {parsed.normalized_expr} с помехой",
                description=parsed.comment if parsed.comment else "Бросок 2d20, берётся худший",
                label="помеха",
            )
        )

    await query.answer(results, cache_time=0, is_personal=True)


@router.message()
async def handle_wizard_message(message: Message) -> None:
    if message.from_user is None:
        return
    if message.text and message.text.startswith("/"):
        return
    if not char_flow.has_active_session(message.from_user.id):
        return

    photo_id = message.photo[-1].file_id if message.photo else None
    action = char_flow.handle_user_input(
        message.from_user.id,
        text=message.text,
        photo_file_id=photo_id,
    )
    if action is not None:
        await _send_bot_action(message, action)


action_logger = logging.getLogger("bot.actions")


def _format_user_label(user: User | None) -> str:
    if user is None:
        return "Unknown"
    name = user.full_name or "User"
    if user.username:
        return f"{name} (@{user.username}, id={user.id})"
    return f"{name} (id={user.id})"


class SessionActionLogMiddleware(BaseMiddleware):
    """Logs user actions (messages, inline queries, button clicks) to console only."""

    async def __call__(
        self,
        handler: Callable[[TelegramObject, dict[str, Any]], Awaitable[Any]],
        event: TelegramObject,
        data: dict[str, Any],
    ) -> Any:
        if isinstance(event, Update):
            if event.message is not None:
                msg = event.message
                who = _format_user_label(msg.from_user)
                if msg.text:
                    action_logger.info("[MSG] %s -> %r", who, msg.text)
                elif msg.photo:
                    action_logger.info("[MSG] %s -> [отправил фото]", who)
                else:
                    action_logger.info("[MSG] %s -> [сообщение]", who)
            elif event.inline_query is not None:
                iq = event.inline_query
                who = _format_user_label(iq.from_user)
                q_text = iq.query if iq.query else "<пустой запрос>"
                action_logger.info("[INLINE] %s -> %r", who, q_text)
            elif event.callback_query is not None:
                cb = event.callback_query
                who = _format_user_label(cb.from_user)
                action_logger.info("[BTN] %s -> %r", who, cb.data or "")
        return await handler(event, data)


async def main() -> None:
    load_dotenv()
    token = os.getenv("BOT_TOKEN", "").strip()
    if not token or token == "your_telegram_bot_token_here":
        raise RuntimeError(
            "Не задан BOT_TOKEN. Скопируйте .env.example в .env и впишите токен от @BotFather."
        )

    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    )

    proxy_url = os.getenv("PROXY_URL", "").strip()
    session = AiohttpSession(proxy=proxy_url) if proxy_url else None
    if proxy_url:
        logging.info("Используется прокси: %s", proxy_url)

    bot = Bot(
        token=token,
        session=session,
        default=DefaultBotProperties(parse_mode=ParseMode.HTML),
    )
    dp = Dispatcher()
    dp.update.outer_middleware(SessionActionLogMiddleware())
    dp.include_router(router)

    await bot.delete_webhook(drop_pending_updates=True)
    await bot.set_my_commands(
        [
            BotCommand(command="me", description="Активный персонаж (и /me stash|backpack|equipment)"),
            BotCommand(command="char", description="Карточка персонажа"),
            BotCommand(command="chars", description="Список и переключение персонажей"),
            BotCommand(command="newchar", description="Создать нового персонажа"),
            BotCommand(command="shop", description="Магазин снаряжения и расходников"),
            BotCommand(command="craft", description="Крафт предметов из схрона"),
            BotCommand(command="enc", description="Боевое столкновение"),
            BotCommand(command="loot", description="Случайный лут по категории"),
            BotCommand(command="roll", description="Бросок кубиков (например /roll 1d20+3)"),
            BotCommand(command="items", description="Каталог предметов и экономики"),
            BotCommand(command="help", description="Справка по командам"),
            BotCommand(command="cancel", description="Отменить текущий ввод"),
        ]
    )
    await dp.start_polling(bot)


if __name__ == "__main__":
    asyncio.run(main())
