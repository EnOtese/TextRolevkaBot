import random
from pathlib import Path

import pytest

from bot_mobile import build_inline_results, handle_callback_query
from char_wizard import CHAR_CB_PREFIX, CharacterFlow
from characters import (
    CAPTION_MAX_LEN,
    STAT_NAMES,
    AttackStore,
    CharacterError,
    CharacterStore,
    InventoryItem,
    LootDropStore,
    apply_numeric_change,
    format_character_html,
    format_stat_check_html,
    parse_stats_input,
    render_loot_drop_message,
)


def test_parse_stats_positional_and_named():
    st1 = parse_stats_input("2 1 2 -1 1")
    assert st1 == {
        "Сила": 2,
        "Реакция": 1,
        "Интеллект": 2,
        "Харизма": -1,
        "Телосложение": 1,
    }
    assert sum(st1.values()) == 5

    st2 = parse_stats_input("Сила: 4, Реакция: 2, Интеллект: 0, Харизма: -2, Телосложение: 1")
    assert st2["Сила"] == 4
    assert st2["Харизма"] == -2
    assert sum(st2.values()) == 5


def test_parse_stats_balance_limits():
    # Exceeds sum 5
    with pytest.raises(CharacterError):
        parse_stats_input("2 2 2 0 0")
    # Exceeds max +4
    with pytest.raises(CharacterError):
        parse_stats_input("5 0 0 0 0")
    # Below min -2
    with pytest.raises(CharacterError):
        parse_stats_input("-3 2 2 2 2")


def test_apply_numeric_change():
    assert apply_numeric_change(12, "+15", minimum=0, maximum=20) == 20
    assert apply_numeric_change(12, "-7", minimum=0, maximum=20) == 5
    assert apply_numeric_change(12, "3", minimum=0, maximum=20) == 3
    assert apply_numeric_change(100, "+157", minimum=0) == 257
    assert apply_numeric_change(10, "-50", minimum=0) == 0


def test_character_store_unlimited_and_crud(tmp_path: Path):
    store = CharacterStore(tmp_path / "test.db")
    created_ids = []
    for idx in range(12):
        c = store.create_character(
            user_id=1,
            name=f"Персонаж {idx}",
            age="25",
            height="178 см",
            summary="Описание",
            stats={"Сила": 1, "Реакция": 1, "Интеллект": 1, "Харизма": 1, "Телосложение": 1},
        )
        created_ids.append(c.id)

    all_chars = store.list_characters(1)
    assert len(all_chars) == 12
    assert store.get_active_character(1).id == created_ids[-1]

    switched = store.set_active_character(1, created_ids[0])
    assert switched is not None and switched.is_active is True
    assert store.get_active_character(1).id == created_ids[0]

    assert store.delete_character(1, created_ids[0]) is True
    assert len(store.list_characters(1)) == 11
    assert store.get_active_character(1) is not None


def test_caption_limit_and_stat_check(tmp_path: Path):
    store = CharacterStore(tmp_path / "cap.db")
    long_text = "А" * 1500
    c = store.create_character(
        user_id=2,
        name="Длиннопост",
        summary=long_text,
        inventory=long_text,
        stats={"Сила": 0, "Реакция": 0, "Интеллект": 1, "Харизма": -1, "Телосложение": 2},
    )
    assert c.max_hp == 20
    caption = format_character_html(c, for_caption=True)
    assert len(caption) <= CAPTION_MAX_LEN

    class FixedRNG(random.Random):
        def randint(self, a, b):
            return 10

    int_check = format_stat_check_html(c, "Интеллект", rng=FixedRNG())
    assert "[10] + 1" in int_check
    assert "Итог: <b>11</b>" in int_check

    cha_check = format_stat_check_html(c, "Харизма", rng=FixedRNG())
    assert "[10] - 1" in cha_check
    assert "Итог: <b>9</b>" in cha_check


def test_wizard_flow_and_inline_char(tmp_path: Path):
    store = CharacterStore(tmp_path / "wiz.db")
    flow = CharacterFlow(store)

    a1 = flow.start_creation(42)
    assert "шаг 1/6" in a1.text
    a2 = flow.handle_user_input(42, text="Кай")
    assert "Возраст" in a2.text
    a3 = flow.handle_callback(42, f"{CHAR_CB_PREFIX}wiz:skip")  # skip age
    assert "Рост" in a3.text
    a4 = flow.handle_user_input(42, text="180 см")
    assert "сводка" in a4.text
    a5 = flow.handle_user_input(42, text="Бывший техник")
    assert "Характеристики" in a5.text
    a6 = flow.handle_user_input(42, text="0 1 3 0 1")
    assert "Фотография" in a6.text
    done = flow.handle_user_input(42, photo_file_id="PHOTO_FILE_123")
    assert "Персонаж создан" in done.text
    assert done.photo_file_id == "PHOTO_FILE_123"

    # Edit credits via +/- delta
    flow.handle_callback(42, f"{CHAR_CB_PREFIX}edit:{store.get_active_character(42).id}:credits")
    upd = flow.handle_user_input(42, text="+245")
    assert "245 кр." in upd.text

    # Inline char query returns photo item
    inl = build_inline_results("чарник", user_id=42, store=store)
    assert len(inl) == 1
    assert inl[0]["type"] == "photo"
    assert inl[0]["photo_file_id"] == "PHOTO_FILE_123"

    # Empty inline query includes active character's 5 stat checks
    empty_inl = build_inline_results("", user_id=42, store=store)
    titles = [x["title"] for x in empty_inl]
    assert any("Интеллект (+3) — Кай" in t for t in titles)

    # Specific stat check with extra modifier & comment gives normal, adv, dis
    int_inl = build_inline_results("инт +2 Взлом замка", user_id=42, store=store)
    assert len(int_inl) == 3
    assert "преимуществом" in int_inl[1]["title"]
    assert "Взлом замка" in int_inl[0]["input_message_content"]["message_text"]
    assert "+ 3 + 2" in int_inl[0]["input_message_content"]["message_text"]

    # Generic 'проверка' lists all 5 stats
    all_chk = build_inline_results("проверка", user_id=42, store=store)
    assert len(all_chk) == 5

    # Inline inventory/equipment/stash queries
    for q, expected_hdr in (
        ("рюкзак", "Рюкзак"),
        ("инвентарь", "Рюкзак"),
        ("inv", "Рюкзак"),
        ("схрон", "Схрон"),
        ("снаряжение", "Снаряжение"),
    ):
        inv_inl = build_inline_results(q, user_id=42, store=store)
        assert len(inv_inl) == 1
        assert expected_hdr in inv_inl[0]["input_message_content"]["message_text"]
        assert "245 кр." in inv_inl[0]["input_message_content"]["message_text"]


def test_structured_inventory_crud_and_wizard(tmp_path: Path):
    store = CharacterStore(tmp_path / "inv.db")
    clock = [100.0]
    flow = CharacterFlow(store, now_fn=lambda: clock[0])
    c = store.create_character(user_id=10, name="Рик", inventory="Старый нож\nФляга")
    assert len(c.inventory_items) == 2
    assert c.inventory_items[0].name == "Старый нож"

    # Add new item via wizard into backpack
    flow.handle_callback(10, f"{CHAR_CB_PREFIX}invadd:{c.id}:b")
    res = flow.handle_user_input(10, text="Аптечка | 2 | 35")
    assert "Аптечка" in res.text
    assert "×<b>2</b>" in res.text

    # Edit item qty via wizard
    flow.handle_callback(10, f"{CHAR_CB_PREFIX}invedit:{c.id}:b:2:qty")
    upd = flow.handle_user_input(10, text="+3")
    assert "Количество: <b>5</b>" in upd.text

    # Move single item to equipment
    flow.handle_callback(10, f"{CHAR_CB_PREFIX}invmove:{c.id}:b:0:e")
    c_after_move = store.get_character(10, c.id)
    assert len(c_after_move.equipment_items) == 1
    assert c_after_move.equipment_items[0].name == "Старый нож"

    # Move remaining backpack items to stash at once
    flow.handle_callback(10, f"{CHAR_CB_PREFIX}invall:{c.id}:b:s")
    c_after_all = store.get_character(10, c.id)
    assert len(c_after_all.inventory_items) == 0
    assert len(c_after_all.stash_items) == 2

    # Delete item from stash
    del_res = flow.handle_callback(10, f"{CHAR_CB_PREFIX}invdel:{c.id}:s:0")
    assert "Фляга" not in del_res.text

    # Timed clear-all on equipment: blocked before 3s, succeeds after 3s
    flow.handle_callback(10, f"{CHAR_CB_PREFIX}invclr:{c.id}:e")
    early = flow.handle_callback(10, f"{CHAR_CB_PREFIX}invclrok:{c.id}:e")
    assert early.text == ""
    assert "Подождите" in (early.alert_text or "")
    assert len(store.get_character(10, c.id).equipment_items) == 1

    clock[0] += 4.0
    ok_clr = flow.handle_callback(10, f"{CHAR_CB_PREFIX}invclrok:{c.id}:e")
    assert "очищен" in (ok_clr.alert_text or "")
    assert len(store.get_character(10, c.id).equipment_items) == 0


def test_claimable_loot_drop_single_claim_only(tmp_path: Path):
    db = tmp_path / "drops.db"
    c_store = CharacterStore(db)
    d_store = LootDropStore(db)

    c1 = c_store.create_character(user_id=1, name="Кай")
    c2 = c_store.create_character(user_id=2, name="Лира")

    drop_id = d_store.create_drop(
        "🧱 <b>Лут: Стройка</b>",
        [
            {
                "name": "Стальная арматура",
                "price": 25,
                "rarity": "common",
                "rarity_icon": "🔧",
                "rarity_name": "Обычное",
                "condition": "Б/у",
                "tags": ["металл"],
            }
        ],
    )

    ok1, msg1, claimed1, hdr, items = d_store.claim_item(drop_id, 0, 1, c1.name)
    assert ok1 is True
    assert "Кай" in msg1
    assert claimed1 is not None
    c_store.add_inventory_item(
        1,
        c1.id,
        InventoryItem(name=str(claimed1["name"]), price=int(claimed1["price"])),
    )

    # Second player cannot claim the same item
    ok2, msg2, claimed2, _, _ = d_store.claim_item(drop_id, 0, 2, c2.name)
    assert ok2 is False
    assert "уже забрал Кай" in msg2
    assert claimed2 is None

    assert len(c_store.get_character(1, c1.id).inventory_items) == 1
    assert len(c_store.get_character(2, c2.id).inventory_items) == 0

    rendered, kb_rows = render_loot_drop_message(drop_id, hdr, items)
    assert "Забрал: Кай" in rendered
    assert "#металлX2" in rendered
    assert kb_rows[0][0][0].startswith("✅ 1.")


def test_material_yield_tags_in_inventory(tmp_path: Path):
    store = CharacterStore(tmp_path / "mat.db")
    c = store.create_character(user_id=7, name="Техник")
    c = store.add_inventory_item(
        7,
        c.id,
        InventoryItem(name="Резиновая уточка", price=2, rarity="junk", tags=("резина",)),
    )
    c = store.add_inventory_item(
        7,
        c.id,
        InventoryItem(name="Бронеплита меха", price=190, rarity="rare", tags=("титан", "броня")),
    )
    c = store.add_inventory_item(
        7,
        c.id,
        InventoryItem(name="Единица транс-материи", price=5000, rarity="trans_matter", tags=("транс_материя",)),
    )

    from characters import format_inventory_html

    inv_html = format_inventory_html(c)
    assert "#резинаX1" in inv_html
    assert "#титанX3, #броняX3" in inv_html
    assert "#транс_материяX1" in inv_html


def test_equipment_weapons_armor_ammo_and_inline(tmp_path: Path):
    store = CharacterStore(tmp_path / "eq.db")
    flow = CharacterFlow(store)
    c = store.create_character(
        user_id=55,
        name="Стрелок",
        stats={"Сила": 0, "Реакция": 3, "Интеллект": 1, "Харизма": 0, "Телосложение": 1},
    )

    # Add weapon (+1 accuracy -> 1d20+4 with Reaction +3), armor, and clothing via wizard
    flow.handle_callback(55, f"{CHAR_CB_PREFIX}invaddslot:{c.id}:weapon")
    w_res = flow.handle_user_input(55, text="АК-74 | +1 | 1d8+1 | 5 | 280")
    assert "🔫 <b>Оружие:</b>" in w_res.text
    assert "+1 → <code>1d20+4</code>" in w_res.text
    assert "1d8+1" in w_res.text
    assert "5/5" in w_res.text

    flow.handle_callback(55, f"{CHAR_CB_PREFIX}invaddslot:{c.id}:armor")
    flow.handle_user_input(55, text="Бронежилет | КЗ 3 | 170")

    flow.handle_callback(55, f"{CHAR_CB_PREFIX}invaddslot:{c.id}:clothing")
    eq_res = flow.handle_user_input(55, text="Плащ сталкера | С карманами | 45")
    assert "🛡 <b>Бронежилет:</b>" in eq_res.text
    assert "🧥 <b>Одежда:</b>" in eq_res.text

    # Single shot (-1) and burst (-3)
    s1 = flow.handle_callback(55, f"{CHAR_CB_PREFIX}shoot:{c.id}:0:1")
    assert "4/5" in (s1.alert_text or "")
    s2 = flow.handle_callback(55, f"{CHAR_CB_PREFIX}shoot:{c.id}:0:3")
    assert "1/5" in (s2.alert_text or "")
    # Burst (-3) fails when only 1 bullet left
    s3 = flow.handle_callback(55, f"{CHAR_CB_PREFIX}shoot:{c.id}:0:3")
    assert "Недостаточно патронов" in (s3.alert_text or "")
    # Reload requires a magazine in an equipped rig
    rl_empty = flow.handle_callback(55, f"{CHAR_CB_PREFIX}reload:{c.id}:0")
    assert "нет магазинов" in (rl_empty.alert_text or "").lower()
    store.add_inventory_item(
        55,
        c.id,
        InventoryItem(
            name="Разгрузка",
            qty=1,
            slot="clothing",
            rig_slots=3,
            rig_items=(
                InventoryItem(name="Магазин 5.45", qty=1, slot="ammo", ammo=5, max_ammo=5).to_dict(),
                None,
                None,
            ),
        ),
        bucket="equipment",
    )
    rl = flow.handle_callback(55, f"{CHAR_CB_PREFIX}reload:{c.id}:0")
    assert "5/5" in (rl.alert_text or "")

    # Inline attack combines Reaction (+3) + weapon bonus (+1) = 1d20+4
    atk_store = AttackStore(tmp_path / "eq.db")
    atk_inl = build_inline_results("атака", user_id=55, store=store, atk_store=atk_store)
    assert len(atk_inl) == 1
    assert "Атака: АК-74 (1d20+4)" in atk_inl[0]["title"]
    atk_msg = atk_inl[0]["input_message_content"]["message_text"]
    assert "+ 3 (Реакция) + 1 (оружие)" in atk_msg
    assert "reply_markup" in atk_inl[0]

    # Non-owner cannot click shot or damage buttons
    shot_cb = atk_inl[0]["reply_markup"]["inline_keyboard"][0][0]["callback_data"]
    auto_cb = atk_inl[0]["reply_markup"]["inline_keyboard"][0][2]["callback_data"]
    dmg_cb = atk_inl[0]["reply_markup"]["inline_keyboard"][1][0]["callback_data"]

    class DummyAPI:
        def __init__(self):
            self.calls = []

        def call(self, method, payload=None):
            self.calls.append((method, payload))
            return {}

    api = DummyAPI()
    handle_callback_query(
        api,
        {"id": "c_other", "from": {"id": 999}, "data": shot_cb, "inline_message_id": "INL_ATK"},
        flow=flow,
        atk_store=atk_store,
    )
    assert api.calls[0][0] == "answerCallbackQuery"
    assert "только владелец" in api.calls[0][1]["text"]
    assert store.get_character(55, c.id).equipment_items[0].ammo == 5

    # Owner clicks shot (-1) and damage -> edits inline message in-place for everyone in chat
    handle_callback_query(
        api,
        {"id": "c_own1", "from": {"id": 55}, "data": shot_cb, "inline_message_id": "INL_ATK"},
        flow=flow,
        atk_store=atk_store,
    )
    assert api.calls[1][0] == "editMessageText"
    assert api.calls[1][1]["inline_message_id"] == "INL_ATK"
    assert "Выстрел (-1)" in api.calls[1][1]["text"]
    assert "4/5" in api.calls[1][1]["text"]

    handle_callback_query(
        api,
        {"id": "c_own2", "from": {"id": 55}, "data": dmg_cb, "inline_message_id": "INL_ATK"},
        flow=flow,
        atk_store=atk_store,
    )
    assert api.calls[3][0] == "editMessageText"
    assert "Урон (1d8+1)" in api.calls[3][1]["text"]
    assert "Выстрел (-1)" in api.calls[3][1]["text"]

    handle_callback_query(
        api,
        {"id": "c_own3", "from": {"id": 55}, "data": auto_cb, "inline_message_id": "INL_ATK"},
        flow=flow,
        atk_store=atk_store,
    )
    assert "Недостаточно патронов" in api.calls[5][1]["text"]

    dmg_inl = build_inline_results("урон", user_id=55, store=store, atk_store=atk_store)
    assert len(dmg_inl) == 1
    assert "Урон: АК-74" in dmg_inl[0]["title"]

    empty_inl = build_inline_results("", user_id=55, store=store, atk_store=atk_store)
    titles = [x["title"] for x in empty_inl]
    assert any("Атака: АК-74 (1d20+4)" in t for t in titles)
    assert not any("Урон: АК-74" in t for t in titles)


def test_fire_modes_rig_and_combat_reload(tmp_path):
    from bot_mobile import build_inline_results, handle_callback_query
    from char_wizard import CharacterFlow
    from characters import AttackStore, CharacterStore, InventoryItem

    db_file = tmp_path / "rig_test.db"
    store = CharacterStore(str(db_file))
    atk_store = AttackStore(str(db_file))
    flow = CharacterFlow(store)

    c = store.create_character(
        user_id=77,
        name="Боец",
        stats={"Сила": 1, "Реакция": 3, "Интеллект": 1, "Харизма": 0, "Телосложение": 1},
    )
    # By default, no rig is present on a new character
    assert len(c.equipment_items) == 0

    # Add weapon with single shot only (burst/auto disabled) and ammo 1/10
    store.add_inventory_item(
        77,
        c.id,
        InventoryItem(
            name="ПМ",
            qty=1,
            slot="weapon",
            damage_expr="1d6",
            attack_expr="+1",
            ammo=1,
            max_ammo=10,
            allow_single=True,
            allow_burst=False,
            allow_auto=False,
        ),
        bucket="equipment",
    )
    # Toggle burst on, then off via store
    ch = store.toggle_weapon_mode(77, c.id, 0, "burst")
    assert ch.equipment_items[0].allow_burst is True
    ch = store.toggle_weapon_mode(77, c.id, 0, "burst")
    assert ch.equipment_items[0].allow_burst is False

    # Add magazine to backpack -> must NOT be used for combat reload
    store.add_inventory_item(
        77,
        c.id,
        InventoryItem(
            name="Магазин ПМ (рюкзак)",
            qty=1,
            slot="ammo",
            ammo=10,
            max_ammo=10,
        ),
        bucket="backpack",
    )

    inl_res = build_inline_results("атака ПМ", user_id=77, store=store, atk_store=atk_store)
    kb_rows = inl_res[0]["reply_markup"]["inline_keyboard"]
    # Only Single shot in row 0 (no Burst, no Auto); Damage + Reload in row 1
    row0_texts = [btn["text"] for btn in kb_rows[0]]
    row1_texts = [btn["text"] for btn in kb_rows[1]]
    assert any("Выстрел" in t for t in row0_texts)
    assert not any("Очередь" in t for t in row0_texts)
    assert not any("Авто" in t for t in row0_texts)
    assert any("Перезарядка" in t for t in row1_texts)

    reload_cb = [btn["callback_data"] for btn in kb_rows[1] if "Перезарядка" in btn["text"]][0]

    class DummyAPI:
        def __init__(self):
            self.calls = []

        def call(self, method, payload=None):
            self.calls.append((method, payload))
            return {}

    api = DummyAPI()
    # Reload fails when no rig/mag in rig (backpack mag is ignored)
    handle_callback_query(
        api,
        {"id": "c_nor", "from": {"id": 77}, "data": reload_cb, "inline_message_id": "INL_PM"},
        flow=flow,
        atk_store=atk_store,
    )
    assert "нет магазинов" in api.calls[0][1]["text"].lower()

    # Add tactical rig with 3 slots and populate all 3 slots (1 item per slot)
    store.add_inventory_item(
        77,
        c.id,
        InventoryItem(
            name="Разгрузка",
            qty=1,
            slot="clothing",
            rig_slots=3,
        ),
        bucket="equipment",
    )
    rig_idx = 1
    # Put mag into rig slot 0 via add_new_item_to_rig
    ok, _, ch = store.add_new_item_to_rig(
        77,
        c.id,
        rig_idx,
        0,
        InventoryItem(name="Магазин ПМ", qty=1, slot="ammo", ammo=5, max_ammo=10),
    )
    assert ok and ch is not None
    # Manually load +5 bullets into the magazine inside the rig (5 -> 10)
    ok, msg, ch = store.load_magazine_ammo(77, c.id, "+5", rig_idx=rig_idx, slot_idx=0)
    assert ok and ch is not None
    assert ch.equipment_items[rig_idx].rig_items[0]["ammo"] == 10
    assert "10/10" in msg

    # Fill remaining 2 slots
    ok, _, _ = store.add_new_item_to_rig(77, c.id, rig_idx, 1, InventoryItem(name="Граната", qty=1))
    assert ok
    ok, _, _ = store.add_new_item_to_rig(77, c.id, rig_idx, 2, InventoryItem(name="Аптечка", qty=1))
    assert ok
    # Slot 3 (4th item) is out of bounds for 3-slot rig
    ok_extra, _, _ = store.add_new_item_to_rig(77, c.id, rig_idx, 3, InventoryItem(name="Бинт", qty=1))
    assert not ok_extra

    # Non-owner cannot reload
    api2 = DummyAPI()
    handle_callback_query(
        api2,
        {"id": "c_other", "from": {"id": 888}, "data": reload_cb, "inline_message_id": "INL_PM"},
        flow=flow,
        atk_store=atk_store,
    )
    assert "только владелец" in api2.calls[0][1]["text"]

    # Owner reloads via inline button -> weapon gets 10/10, rig slot 0 receives old 1/10 mag!
    handle_callback_query(
        api2,
        {"id": "c_rel", "from": {"id": 77}, "data": reload_cb, "inline_message_id": "INL_PM"},
        flow=flow,
        atk_store=atk_store,
    )
    assert api2.calls[1][0] == "editMessageText"
    assert "Перезарядка" in api2.calls[1][1]["text"]
    assert "10/10" in api2.calls[1][1]["text"]
    updated = store.get_character(77, c.id)
    assert updated.equipment_items[0].ammo == 10
    assert updated.equipment_items[rig_idx].rig_items[0]["ammo"] == 1
    assert updated.equipment_items[rig_idx].rig_items[0]["max_ammo"] == 10

    # Remove an item from rig back to backpack
    ok, _, updated = store.remove_item_from_rig(77, c.id, rig_idx, 1)
    assert ok and updated is not None
    assert updated.equipment_items[rig_idx].rig_items[1] is None
    assert any(it.name == "Граната" for it in updated.inventory_items)


def test_player_armor_durability_ricochet_penetration_and_repair(tmp_path):
    from char_wizard import CHAR_CB_PREFIX, CharacterFlow
    from characters import CharacterStore, InventoryItem, resolve_armor_hit

    # Pure hit resolution check
    r_rico = resolve_armor_hit(incoming_dmg=3, kz=5, durability=10, max_durability=10)
    assert r_rico.ricochet is True and r_rico.hp_damage == 0 and r_rico.new_durability == 9

    r_pen = resolve_armor_hit(incoming_dmg=8, kz=5, durability=9, max_durability=10)
    assert r_pen.penetrated is True and r_pen.hp_damage == 3 and r_pen.new_durability == 7

    # Damaged armor (<= 50% durability) halves КЗ rounded up: (5 + 1) // 2 = 3
    r_dmg = resolve_armor_hit(incoming_dmg=4, kz=5, durability=5, max_durability=10)
    assert r_dmg.eff_kz == 3 and r_dmg.penetrated is True and r_dmg.hp_damage == 1

    store = CharacterStore(tmp_path / "armor_test.db")
    flow = CharacterFlow(store)
    c = store.create_character(
        user_id=88,
        name="Танк",
        stats={"Сила": 1, "Реакция": 1, "Интеллект": 1, "Харизма": 0, "Телосложение": 2},
    )
    start_hp = c.hp  # 14

    # Add armor via wizard: КЗ 5, durability 6
    flow.handle_callback(88, f"{CHAR_CB_PREFIX}invaddslot:{c.id}:armor")
    flow.handle_user_input(88, text="Штурмовой жилет | КЗ 5 | 300 | 6")

    # Incoming hit 3 < КЗ 5 -> ricochet (0 HP loss, durability 6 -> 5)
    act1 = flow.handle_callback(88, f"{CHAR_CB_PREFIX}armorhit:{c.id}:3")
    assert "Рикошет" in act1.text
    ch = store.get_character(88, c.id)
    assert ch.hp == start_hp
    assert ch.equipment_items[0].durability == 5

    # Incoming hit 7 >= КЗ 5 -> penetration (-2 HP, durability 5 -> 3)
    act2 = flow.handle_callback(88, f"{CHAR_CB_PREFIX}armorhit:{c.id}:7")
    assert "Пробитие" in act2.text
    ch = store.get_character(88, c.id)
    assert ch.hp == start_hp - 2
    assert ch.equipment_items[0].durability == 3

    # Repair armor via callback -> durability 3 -> 6
    fix_act = flow.handle_callback(88, f"{CHAR_CB_PREFIX}armorfix:{c.id}:0")
    assert "починена" in (fix_act.alert_text or "")
    ch = store.get_character(88, c.id)
    assert ch.equipment_items[0].durability == 6


def test_legacy_hp_migration(tmp_path):
    import json
    import sqlite3
    from characters import CharacterStore

    db_file = tmp_path / "legacy_hp.db"
    # Bootstrap schema via CharacterStore first, then insert legacy 10+CON*2 rows
    CharacterStore(db_file)
    with sqlite3.connect(db_file) as conn:
        conn.execute(
            "INSERT INTO characters (user_id, is_active, name, age, height, summary, stats_json, hp, max_hp, credits, inventory, stash, equipment, updated_at) "
            "VALUES (?, 1, ?, '', '', '', ?, ?, ?, 0, '[]', '[]', '[]', '2026-01-01')",
            (501, "Мила", json.dumps({"Телосложение": 0}), 10, 10),
        )
        conn.execute(
            "INSERT INTO characters (user_id, is_active, name, age, height, summary, stats_json, hp, max_hp, credits, inventory, stash, equipment, updated_at) "
            "VALUES (?, 1, ?, '', '', '', ?, ?, ?, 0, '[]', '[]', '[]', '2026-01-01')",
            (502, "Мануэль", json.dumps({"Телосложение": -1}), 8, 8),
        )

    migrated = CharacterStore(db_file)
    c1 = migrated.get_active_character(501)
    c2 = migrated.get_active_character(502)
    assert c1 is not None and c1.hp == 16 and c1.max_hp == 16
    assert c2 is not None and c2.hp == 14 and c2.max_hp == 14


def test_shop_buy_and_sell(tmp_path):
    from char_wizard import CHAR_CB_PREFIX, CharacterFlow
    from characters import CharacterStore, InventoryItem

    store = CharacterStore(tmp_path / "shop_test.db")
    flow = CharacterFlow(store)
    c = store.create_character(user_id=90, name="Торговец", credits=500)

    # Open shop via wizard
    act_shop = flow.show_shop(90)
    assert "Магазин" in act_shop.text
    assert "500 кр." in act_shop.text

    # Verify callback data <= 64 bytes
    for row in act_shop.keyboard_rows or ():
        for _, cb in row:
            assert len(cb.encode("utf-8")) <= 64

    # Buy armor (110 cr -> equipment), empty mag (20 cr -> backpack), and stim (110 cr -> backpack)
    b1 = flow.handle_callback(90, f"{CHAR_CB_PREFIX}shopbuy:{c.id}:armor:0:arm_light")
    assert "Куплено" in (b1.alert_text or "")
    b2 = flow.handle_callback(90, f"{CHAR_CB_PREFIX}shopbuy:{c.id}:ammo:0:mag_pistol")
    assert "Куплено" in (b2.alert_text or "")
    b3 = flow.handle_callback(90, f"{CHAR_CB_PREFIX}shopbuy:{c.id}:meds:0:stim_std")
    assert "Куплено" in (b3.alert_text or "")
    b4 = flow.handle_callback(90, f"{CHAR_CB_PREFIX}shopbuy:{c.id}:armor:1:hlm_infantry")
    assert "Куплено" in (b4.alert_text or "")

    ch = store.get_character(90, c.id)
    assert ch.credits == 500 - 110 - 20 - 110 - 85  # 175
    assert any(it.name == "Кевларовая куртка" and it.slot == "armor" and it.armor_kz == 3 for it in ch.equipment_items)
    assert any(it.name == "Каска пехотная" and it.slot == "helmet" and it.armor_kz == 3 for it in ch.equipment_items)
    pistol_mag = next(it for it in ch.inventory_items if it.name == "Магазин 9x19 (12)")
    assert pistol_mag.ammo == 0 and pistol_mag.max_ammo == 12 and pistol_mag.ammo_type == "9x19"
    assert any(it.name == "Боевой стимулятор" for it in ch.inventory_items)

    # Cannot buy expensive armor (680 cr) with 175 cr
    b_fail = flow.handle_callback(90, f"{CHAR_CB_PREFIX}shopbuy:{c.id}:armor:0:arm_titan")
    assert "Недостаточно кредитов" in (b_fail.alert_text or "")
    assert store.get_character(90, c.id).credits == 175

    # Add stacked loot to backpack and sell 1, then sell all (CHA 0 => 55% sell rate)
    store.add_inventory_item(90, c.id, InventoryItem(name="Патроны", qty=3, price=15), bucket="backpack")
    idx_ammo = next(i for i, it in enumerate(store.get_character(90, c.id).inventory_items) if it.name == "Патроны")
    s1 = flow.handle_callback(90, f"{CHAR_CB_PREFIX}shopsell:{c.id}:b:0:{idx_ammo}:0")
    assert "+8 кр." in (s1.alert_text or "")
    assert store.get_character(90, c.id).credits == 183

    # Sell remaining all in backpack (11 + 61 + 8*2 = 88)
    sa = flow.handle_callback(90, f"{CHAR_CB_PREFIX}shopsellall:{c.id}:b")
    assert "Продано всё" in (sa.alert_text or "")
    ch_end = store.get_character(90, c.id)
    assert ch_end.inventory_items == ()
    assert ch_end.credits == 183 + 88


def test_caliber_matching_and_helmet_zone(tmp_path):
    from characters import CharacterStore, InventoryItem, boost_headshot_damage_expr

    assert boost_headshot_damage_expr("1d8+1") == "1d8+2"
    store = CharacterStore(tmp_path / "cal_test.db")
    c = store.create_character(user_id=95, name="Снайпер", credits=1000)

    # Equip 5.56 rifle + 9x19 mag in rig + 5.56 bullets in backpack
    store.add_inventory_item(
        95,
        c.id,
        InventoryItem(name="AR-15", slot="weapon", ammo=0, max_ammo=30, ammo_type="5.56"),
        bucket="equipment",
    )
    store.add_inventory_item(
        95,
        c.id,
        InventoryItem(
            name="Разгрузка",
            slot="clothing",
            rig_slots=2,
            rig_items=(
                InventoryItem(name="Магазин 9x19", slot="mag", ammo=12, max_ammo=12, ammo_type="9x19").to_dict(),
                InventoryItem(name="Магазин 5.56", slot="mag", ammo=0, max_ammo=30, ammo_type="5.56").to_dict(),
            ),
        ),
        bucket="equipment",
    )
    store.add_inventory_item(
        95,
        c.id,
        InventoryItem(name="Патроны 5.56", qty=15, slot="bullets", ammo_type="5.56"),
        bucket="backpack",
    )

    # Auto reload fails because only 9x19 mag has ammo, while 5.56 mag is empty
    ok_r1, msg_r1, _, _ = store.reload_weapon_from_rig(95, c.id, 0)
    assert not ok_r1 and "5.56" in msg_r1

    # Explicitly trying to put 9x19 mag into 5.56 rifle fails
    ok_bad, msg_bad, _, _ = store.reload_weapon_from_rig(95, c.id, 0, rig_idx=1, slot_idx=0)
    assert not ok_bad and "Калибр не подходит" in msg_bad

    # Load 5.56 mag from backpack bullet pack (0 -> 15/30), then reload rifle!
    ok_lp, _, ch_lp = store.load_magazine_from_pack(95, c.id, rig_idx=1, slot_idx=1)
    assert ok_lp and ch_lp is not None
    assert ch_lp.inventory_items == ()
    assert ch_lp.equipment_items[1].rig_items[1]["ammo"] == 15

    ok_r2, _, ch_r2, _ = store.reload_weapon_from_rig(95, c.id, 0)
    assert ok_r2 and ch_r2 is not None
    assert ch_r2.equipment_items[0].ammo == 15

    # Two armor slots: armor (body) + helmet (head)
    store.add_inventory_item(
        95,
        c.id,
        InventoryItem(name="Броня", slot="armor", armor_kz=6, durability=18, max_durability=18),
        bucket="equipment",
    )
    store.add_inventory_item(
        95,
        c.id,
        InventoryItem(name="Шлем", slot="helmet", armor_kz=4, durability=12, max_durability=12),
        bucket="equipment",
    )
    # Hit 5 to body ricochets (5 < КЗ 6), hit 5 to head penetrates helmet (5 >= КЗ 4 -> -1 HP)
    ok_b, msg_b, ch_b = store.apply_incoming_damage_with_armor(95, c.id, 5, hit_zone="body")
    assert ok_b and "Рикошет" in msg_b and ch_b.hp == ch_r2.hp
    ok_h, msg_h, ch_h = store.apply_incoming_damage_with_armor(95, c.id, 5, hit_zone="head")
    assert ok_h and "Пробитие" in msg_h and ch_h.hp == ch_r2.hp - 1



def test_crafting_from_stash(tmp_path, monkeypatch) -> None:
    import characters as chars_mod
    from characters import get_stash_materials
    from char_wizard import CharacterFlow

    monkeypatch.setattr(chars_mod._CHAR_RNG, "randint", lambda a, b: 15)

    store = CharacterStore(db_path=tmp_path / "craft.db")
    c = store.create_character(96, "Крафтер")

    # Materials in backpack must NOT count for crafting
    store.add_inventory_item(
        96,
        c.id,
        InventoryItem(name="Бинт-лоскут", qty=3, tags=("ткань",)),
        bucket="backpack",
    )
    store.add_inventory_item(
        96,
        c.id,
        InventoryItem(name="Антисептик", qty=1, tags=("медицина",)),
        bucket="backpack",
    )
    c = store.get_character(96, c.id)
    assert get_stash_materials(c) == {}
    ok_fail, msg_fail, _ = store.craft_from_stash(96, c.id, "meds", "craft_ipp")
    assert not ok_fail and "Не хватает материалов" in msg_fail

    # Add materials to stash (including #сталь alias with X2 rarity/price yield)
    store.add_inventory_item(
        96,
        c.id,
        InventoryItem(name="Тряпка", qty=3, price=5, tags=("ткань",)),
        bucket="stash",
    )
    store.add_inventory_item(
        96,
        c.id,
        InventoryItem(name="Спирт", qty=1, price=10, tags=("медицина",)),
        bucket="stash",
    )
    store.add_inventory_item(
        96,
        c.id,
        InventoryItem(name="Стальная пластина", qty=1, rarity="редкий", price=100, tags=("сталь",)),
        bucket="stash",
    )
    store.add_inventory_item(
        96,
        c.id,
        InventoryItem(name="Порох", qty=1, price=15, tags=("химия",)),
        bucket="stash",
    )
    c = store.get_character(96, c.id)
    mats = get_stash_materials(c)
    assert mats["ткань"] == 3
    assert mats["медицина"] == 1
    assert mats["металл"] >= 2
    assert mats["химия"] == 1

    # Craft ИПП / Бинт -> consumes 2 Тряпка (leaves 1) and 1 Спирт, puts ИПП in stash
    ok1, msg1, c1 = store.craft_from_stash(96, c.id, "meds", "craft_ipp")
    assert ok1 and c1 is not None and "Скрафчено" in msg1
    stash_map = {it.name: it for it in c1.stash_items}
    assert stash_map["Тряпка"].qty == 1
    assert "Спирт" not in stash_map
    assert "ИПП / Бинт" in stash_map

    # Craft 9x19 ammo via #сталь alias -> #металл
    flow = CharacterFlow(store)
    act = flow.show_craft(96)
    assert "Крафт" in act.text
    cb_act = flow.handle_callback(96, f"chr:craftdo:{c.id}:weapons:0:craft_ammo_9x19")
    assert cb_act.alert_text and "Скрафчено" in cb_act.alert_text
    c2 = store.get_character(96, c.id)
    assert any(it.name == "Патроны 9x19" and it.qty == 15 for it in c2.stash_items)



def test_repair_salvage_and_upgrades(tmp_path) -> None:
    from characters import get_stash_materials

    store = CharacterStore(db_path=tmp_path / "rsu.db")
    c = store.create_character(97, "Техник")

    # 1. Repair damaged armor using a Ремнабор брони in backpack
    store.add_inventory_item(
        97,
        c.id,
        InventoryItem(
            name="Броня ЧВК",
            slot="armor",
            armor_def="КЗ 4",
            armor_kz=4,
            durability=5,
            max_durability=12,
        ),
        bucket="equipment",
    )
    store.add_inventory_item(
        97,
        c.id,
        InventoryItem(name="Ремнабор брони", qty=1, slot="misc", tags=("металл", "инструмент")),
        bucket="backpack",
    )
    ok_rep, msg_rep, c_rep = store.repair_armor_with_kit(97, c.id, 0)
    assert ok_rep and c_rep is not None and "починен" in msg_rep
    assert c_rep.equipment_items[0].durability == 12
    assert c_rep.inventory_items == ()

    # 2. Salvage tagged junk in stash into clean material stacks
    store.add_inventory_item(
        97,
        c.id,
        InventoryItem(name="Редкая шестерня", qty=1, rarity="редкий", price=120, tags=("сталь", "крепёж")),
        bucket="stash",
    )
    store.add_inventory_item(
        97,
        c.id,
        InventoryItem(name="АК-74", slot="weapon", attack_expr="+1", damage_expr="1d8+1", ammo=10, max_ammo=30, tags=("сталь",)),
        bucket="stash",
    )
    ok_sal, msg_sal, c_sal = store.salvage_all_junk_stash(97, c.id)
    assert ok_sal and c_sal is not None and "Разобрано" in msg_sal
    mats = get_stash_materials(c_sal)
    # Rare junk gave X2 металл and X2 крепёж, plus AK-74 is still untouched in stash
    assert mats["металл"] >= 2
    assert mats["крепёж"] >= 2
    assert any(it.name == "АК-74" for it in c_sal.stash_items)

    # 3. Upgrade weapon (sight +1 atk, mag +50% ammo) and armor (plates +1 КЗ, +4 ПБ) in stash
    store.add_inventory_item(97, c.id, InventoryItem(name="Лом", qty=3, tags=("металл",)), bucket="stash")
    store.add_inventory_item(97, c.id, InventoryItem(name="Линза", qty=2, tags=("оптика",)), bucket="stash")
    store.add_inventory_item(97, c.id, InventoryItem(name="Титановый лист", qty=3, tags=("титан",)), bucket="stash")
    store.add_inventory_item(97, c.id, InventoryItem(name="Ткань", qty=2, tags=("ткань",)), bucket="stash")
    store.add_inventory_item(97, c.id, InventoryItem(name="Пластик", qty=3, tags=("пластик",)), bucket="stash")
    store.add_inventory_item(
        97,
        c.id,
        InventoryItem(name="Жилет", slot="armor", armor_def="КЗ 3", armor_kz=3, durability=9, max_durability=9),
        bucket="stash",
    )

    c_cur = store.get_character(97, c.id)
    ak_idx = next(i for i, it in enumerate(c_cur.stash_items) if it.name == "АК-74")
    ok_s, _, c_s = store.upgrade_stash_item(97, c.id, ak_idx, "up_sight", roll_d20=15)
    assert ok_s and c_s is not None
    ak_idx = next(i for i, it in enumerate(c_s.stash_items) if it.name == "АК-74")
    assert c_s.stash_items[ak_idx].attack_expr == "+2"
    # Re-installing same upgrade is blocked
    ok_dup, _, _ = store.upgrade_stash_item(97, c.id, ak_idx, "up_sight", roll_d20=15)
    assert not ok_dup

    ok_m, _, c_m = store.upgrade_stash_item(97, c.id, ak_idx, "up_mag", roll_d20=15)
    assert ok_m and c_m is not None
    ak_idx = next(i for i, it in enumerate(c_m.stash_items) if it.name == "АК-74")
    assert c_m.stash_items[ak_idx].max_ammo == 45

    arm_idx = next(i for i, it in enumerate(c_m.stash_items) if it.name == "Жилет")
    ok_p, _, c_p = store.upgrade_stash_item(97, c.id, arm_idx, "up_plates", roll_d20=15)
    assert ok_p and c_p is not None
    arm_idx = next(i for i, it in enumerate(c_p.stash_items) if it.name == "Жилет")
    assert c_p.stash_items[arm_idx].armor_kz == 4
    assert c_p.stash_items[arm_idx].max_durability == 13



def test_fixes_and_food_equip_summary(tmp_path) -> None:
    from characters import BACKPACK_SOFT_LIMIT, format_character_html, format_inventory_html
    from char_wizard import CharacterFlow

    store = CharacterStore(db_path=tmp_path / "fixes.db")
    c = store.create_character(98, "Выживший")

    # 1. Armor upgrades persist after apply_incoming_damage_with_armor
    store.add_inventory_item(
        98,
        c.id,
        InventoryItem(
            name="Броня",
            slot="armor",
            armor_def="КЗ 4",
            armor_kz=4,
            durability=14,
            max_durability=14,
            upgrades=("up_plates",),
        ),
        bucket="equipment",
    )
    store.add_inventory_item(
        98,
        c.id,
        InventoryItem(name="Шлем", slot="helmet", armor_def="КЗ 3", armor_kz=3, durability=9, max_durability=9),
        bucket="equipment",
    )
    store.add_inventory_item(
        98,
        c.id,
        InventoryItem(name="Карабин", slot="weapon", ammo=15, max_ammo=30, ammo_type="5.56", upgrades=("up_sight",)),
        bucket="equipment",
    )
    ok_hit, _, c_hit = store.apply_incoming_damage_with_armor(98, c.id, 6, hit_zone="body")
    assert ok_hit and c_hit is not None
    assert c_hit.equipment_items[0].upgrades == ("up_plates",)

    # 2. Equipment summary in format_character_html & caliber/upgrades/limit in format_inventory_html
    char_html = format_character_html(c_hit)
    assert "КЗ 4" in char_html and "КЗ 3" in char_html and "[5.56]" in char_html
    eq_html = format_inventory_html(c_hit, bucket="equipment")
    assert "[5.56]" in eq_html and "Титановые пластины" in eq_html
    bp_html = format_inventory_html(c_hit, bucket="backpack")
    assert f"(0/{BACKPACK_SOFT_LIMIT})" in bp_html

    # 3. Food consumption restores HP
    store.update_field(98, c.id, "hp", 5)
    store.add_inventory_item(98, c.id, InventoryItem(name="Сухпаёк ИРП", qty=2, tags=("еда", "вода")), bucket="backpack")
    ok_eat, _, c_eat = store.consume_food_item(98, c.id, "backpack", 0)
    assert ok_eat and c_eat is not None and c_eat.hp == 9
    assert c_eat.inventory_items[0].qty == 1

    # 4. Quick move after crafting
    import characters as chars_mod

    orig_randint = chars_mod._CHAR_RNG.randint
    chars_mod._CHAR_RNG.randint = lambda a, b: 15
    try:
        store.add_inventory_item(98, c.id, InventoryItem(name="Ткань", qty=3, tags=("ткань",)), bucket="stash")
        store.add_inventory_item(98, c.id, InventoryItem(name="Бинт-материал", qty=1, tags=("медицина",)), bucket="stash")
        flow = CharacterFlow(store)
        craft_act = flow.handle_callback(98, f"chr:craftdo:{c.id}:meds:0:craft_ipp")
        assert any("В рюкзак" in b[0] for row in craft_act.keyboard_rows for b in row)
        move_cb = next(b[1] for row in craft_act.keyboard_rows for b in row if "craftmove" in b[1])
        flow.handle_callback(98, move_cb)
        c_after = store.get_character(98, c.id)
        assert any(it.name == "ИПП / Бинт" for it in c_after.inventory_items)
    finally:
        chars_mod._CHAR_RNG.randint = orig_randint



def test_round2_fixes_stats_and_partial_move(tmp_path) -> None:
    from characters import AttackStore, format_character_html, format_inventory_html

    store = CharacterStore(db_path=tmp_path / "r2.db")
    atk_store = AttackStore(db_path=tmp_path / "r2.db")
    c = store.create_character(99, "Ветеран", credits=1000)

    # 1. Buy 7.62 LMG and 7.62 ammo pack
    ok_lmg, _, c = store.buy_shop_item(99, c.id, "gear", "wpn_lmg")
    assert ok_lmg and c is not None
    ok_b762, _, c = store.buy_shop_item(99, c.id, "ammo", "bul_762")
    assert ok_b762 and c is not None

    # 2. Repair & update_inventory_item preserve upgrades
    store.add_inventory_item(
        99,
        c.id,
        InventoryItem(
            name="Бронежилет",
            slot="armor",
            armor_def="КЗ 5",
            armor_kz=5,
            durability=10,
            max_durability=19,
            upgrades=("up_plates",),
        ),
        bucket="equipment",
    )
    c = store.get_character(99, c.id)
    arm_idx = next(i for i, it in enumerate(c.equipment_items) if it.slot == "armor")
    ok_r, _, c_r = store.repair_armor(99, c.id, arm_idx)
    assert ok_r and c_r is not None and c_r.equipment_items[arm_idx].upgrades == ("up_plates",)

    # 3. Partial move (qty=1) from backpack stack
    store.add_inventory_item(99, c.id, InventoryItem(name="Бинт", qty=5, tags=("медицина",)), bucket="backpack")
    c = store.get_character(99, c.id)
    bp_idx = next(i for i, it in enumerate(c.inventory_items) if it.name == "Бинт")
    c_m1 = store.move_inventory_item(99, c.id, "backpack", bp_idx, "stash", qty=1)
    assert c_m1 is not None
    assert next(it for it in c_m1.inventory_items if it.name == "Бинт").qty == 4
    assert next(it for it in c_m1.stash_items if it.name == "Бинт").qty == 1

    # 4. Paginated format_inventory_html stays well under 4096 chars for 40 stash items
    for n_i in range(40):
        store.add_inventory_item(
            99,
            c.id,
            InventoryItem(name=f"Деталь №{n_i}", qty=1, price=15, condition="Целое", tags=("металл", "электроника")),
            bucket="stash",
        )
    c_big = store.get_character(99, c.id)
    page0_html = format_inventory_html(c_big, bucket="stash", page=0, per_page=8)
    full_html = format_inventory_html(c_big, bucket="stash")
    assert len(page0_html) <= 4096 and "Страница 1/" in page0_html
    assert len(full_html) <= 4096

    # 5. Combat stats & inline headshot shot
    c_st = store.increment_combat_stats(99, c.id, fights=2, kills=5, shots=18, crits=3, misfires=1)
    assert c_st is not None
    ch_html = format_character_html(c_st)
    assert "Боёв: <b>2</b>" in ch_html and "Убито: <b>5</b>" in ch_html and "18/3/1" in ch_html

    atk_id = atk_store.create_attack(
        owner_user_id=99,
        char_id=c.id,
        item_idx=0,
        weapon_name="Ручной пулемёт",
        base_html="🎯 Атака",
        ammo_cur=80,
        ammo_max=80,
        burst_cost=3,
        auto_cost=10,
        allow_single=True,
        allow_burst=True,
        allow_auto=True,
        damage_expr="1d10+1",
    )
    ok_hs, _, txt_hs, _ = atk_store.apply_shot(atk_id, 99, 1, store, headshot=True)
    assert ok_hs and txt_hs is not None and "В голову" in txt_hs



def test_corvette_ship_flag_ascii_and_modules(tmp_path) -> None:
    import json
    from char_wizard import CharacterFlow

    store = CharacterStore(db_path=tmp_path / "ship.db")
    flow = CharacterFlow(store)
    c = store.create_character(88, "Капитан", credits=2000)

    # 1. Without has_ship flag in DB: no Ship button and access denied
    act_no = flow.show_active_character(88)
    btns_no = [b[0] for row in act_no.keyboard_rows for b in row]
    assert not any("Корабль" in b for b in btns_no)
    deny = flow.handle_callback(88, f"chr:ship:{c.id}")
    assert "нет доступа" in deny.text.lower()

    # 2. Enable has_ship=1 directly in DB -> Ship button appears & ASCII arrow schematic renders
    store.update_field(88, c.id, "has_ship", 1)
    act_yes = flow.show_active_character(88)
    btns_yes = [b[0] for row in act_yes.keyboard_rows for b in row]
    assert any("Корабль" in b for b in btns_yes)

    ship_ui = flow.handle_callback(88, f"chr:ship:{c.id}")
    assert "<pre>" in ship_ui.text and "/|\\" in ship_ui.text
    assert "1:Мос" in ship_ui.text and "2:Пус" in ship_ui.text and "4:🔒" in ship_ui.text

    # Slot 0 (head compartment) always holds bridge and cannot be removed or replaced
    ok_rm0, _, _ = store.remove_ship_module(88, c.id, 0)
    assert not ok_rm0
    ok_b0, _, _ = store.build_ship_module(88, c.id, 0, "medbay")
    assert not ok_b0
    ok_b1_bridge, _, _ = store.build_ship_module(88, c.id, 1, "bridge")
    assert not ok_b1_bridge

    slot0_ui = flow.handle_callback(88, f"chr:shipslot:{c.id}:0")
    slot0_btns = [b[0] for row in slot0_ui.keyboard_rows for b in row]
    assert not any("Разобрать" in b for b in slot0_btns)

    slot1_ui = flow.handle_callback(88, f"chr:shipslot:{c.id}:1")
    slot1_btns = [b[0] for row in slot1_ui.keyboard_rows for b in row]
    assert any("Ангар" in b for b in slot1_btns)
    assert not any("Капитанский мостик" in b for b in slot1_btns)
    assert not any("Палимпсест" in b for b in slot1_btns)

    # Add stash materials for building & hull upgrades
    for mat_name, tag in (
        ("Лом", "металл"),
        ("Инстр", "инструмент"),
        ("Болты", "крепёж"),
        ("Мед", "медицина"),
        ("Эл", "электроника"),
        ("Пласт", "пластик"),
        ("Тит", "титан"),
    ):
        store.add_inventory_item(88, c.id, InventoryItem(name=mat_name, qty=15, tags=(tag,)), bucket="stash")

    # 3. Build Hangar in slot 1 and Medbay in slot 2, then heal in medbay
    ok_hangar, _, c_han = store.build_ship_module(88, c.id, 1, "hangar")
    assert ok_hangar and c_han is not None and c_han.ship_data["slots"][1]["key"] == "hangar"
    ok_med, _, _ = store.build_ship_module(88, c.id, 2, "medbay")
    assert ok_med
    store.update_field(88, c.id, "hp", 4)
    ok_h, _, c_h = store.heal_in_ship_medbay(88, c.id)
    assert ok_h and c_h is not None and c_h.hp == 10

    # Slot 3 (4th slot) is locked at hull_level 1
    ok_lock, msg_lock, _ = store.build_ship_module(88, c.id, 3, "workshop")
    assert not ok_lock and "закрыт" in msg_lock.lower()

    # 4. Upgrade hull to level 2 -> opens 4th slot, then build & upgrade workshop, then remove it
    ok_hull, _, c_hull = store.upgrade_ship_hull(88, c.id)
    assert ok_hull and c_hull is not None and c_hull.ship_data["hull_level"] == 2
    ok_ws, _, _ = store.build_ship_module(88, c.id, 3, "workshop")
    assert ok_ws
    ok_wup, _, c_wup = store.upgrade_ship_module(88, c.id, 3)
    assert ok_wup and c_wup is not None and c_wup.ship_data["slots"][3]["level"] == 2
    ok_rm, _, c_rm = store.remove_ship_module(88, c.id, 3)
    assert ok_rm and c_rm is not None and c_rm.ship_data["slots"][3] is None

    # Rename ship
    c_ren = store.rename_ship(88, c.id, "Сокол-7")
    assert c_ren is not None and c_ren.ship_data["name"] == "Сокол-7"

    # 5. Broken Palimpsest module: cannot upgrade while broken, repairs with 1 #транс_материя
    ship_pal = dict(c_ren.ship_data)
    pal_slots = list(ship_pal["slots"])
    pal_slots[3] = {"key": "palimpsest", "level": 1, "broken": True}
    ship_pal["slots"] = pal_slots
    store.update_field(88, c.id, "ship_json", json.dumps(ship_pal, ensure_ascii=False))

    pal_ship_ui = flow.handle_callback(88, f"chr:ship:{c.id}")
    assert "Палимпсест" in pal_ship_ui.text and "НЕ РАБОТАЕТ" in pal_ship_ui.text

    ok_up_broken, _, _ = store.upgrade_ship_module(88, c.id, 3)
    assert not ok_up_broken
    ok_fix_no_mat, msg_no_mat, _ = store.repair_ship_module(88, c.id, 3)
    assert not ok_fix_no_mat and "транс_материя" in msg_no_mat

    store.add_inventory_item(
        88,
        c.id,
        InventoryItem(name="Единица транс-материи", qty=1, price=5000, tags=("транс_материя",)),
        bucket="stash",
    )
    fix_ui = flow.handle_callback(88, f"chr:shipmodfix:{c.id}:3")
    assert "Палимпсест" in fix_ui.text and "НЕ РАБОТАЕТ" not in fix_ui.text
    c_fixed = store.get_character(88, c.id)
    assert c_fixed is not None and not c_fixed.ship_data["slots"][3].get("broken")


def test_charisma_shop_pricing_and_intelligence_craft_dc(tmp_path) -> None:
    from characters import (
        calc_shop_buy_price,
        calc_shop_sell_price,
        get_craft_difficulty,
    )
    from char_wizard import CharacterFlow

    # 1. Verify no buy-sell arbitrage at any Charisma level (-2..+4)
    for cha in range(-2, 5):
        assert calc_shop_sell_price(100, cha) < calc_shop_buy_price(100, cha)
    assert calc_shop_buy_price(100, -2) == 108
    assert calc_shop_buy_price(100, 4) == 84
    assert calc_shop_sell_price(100, -2) == 49
    assert calc_shop_sell_price(100, 4) == 67

    store = CharacterStore(db_path=tmp_path / "cha_int.db")
    flow = CharacterFlow(store)

    # High Charisma (+4) & High Intelligence (+4)
    c = store.create_character(
        77,
        "Торговец-Инженер",
        stats={"Сила": -1, "Реакция": -1, "Интеллект": 4, "Харизма": 4, "Телосложение": -1},
        credits=1000,
    )
    shop_ui = flow.show_shop(77)
    assert "Харизма" in shop_ui.text and "84%" in shop_ui.text and "67%" in shop_ui.text

    # Buy Кевларовая куртка (base 110 -> 84% = 92 cr)
    ok_buy, _, c_after_buy = store.buy_shop_item(77, c.id, "armor", "arm_light")
    assert ok_buy and c_after_buy is not None
    assert c_after_buy.credits == 1000 - 92

    # Sell Кевларовая куртка (base 110 -> 67% = 74 cr)
    ok_sell, _, c_after_sell = store.sell_inventory_item(77, c.id, "equipment", 0, sell_all=False)
    assert ok_sell and c_after_sell is not None
    assert c_after_sell.credits == 1000 - 92 + 74

    # 2. Intelligence craft DC checks (craft_medkit has DC 10)
    assert get_craft_difficulty("craft_medkit") == 10
    store.add_inventory_item(77, c.id, InventoryItem(name="Аптечка-мат", qty=2, tags=("медицина",)), bucket="stash")
    store.add_inventory_item(77, c.id, InventoryItem(name="Пласт", qty=2, tags=("пластик",)), bucket="stash")
    store.add_inventory_item(77, c.id, InventoryItem(name="Тряпка", qty=2, tags=("ткань",)), bucket="stash")

    # Roll 5 + INT 4 = 9 < DC 10 -> normal failure, loses only 1 unit of first material
    ok_f, msg_f, c_f = store.craft_from_stash(77, c.id, "meds", "craft_medkit", roll_d20=5)
    assert not ok_f and "Провал" in msg_f and c_f is not None
    stash_f = {it.name: it.qty for it in c_f.stash_items}
    assert stash_f["Аптечка-мат"] == 1  # lost 1
    assert stash_f["Пласт"] == 2  # preserved
    assert stash_f["Тряпка"] == 2  # preserved

    # Roll 6 + INT 4 = 10 >= DC 10 -> success!
    store.add_inventory_item(77, c.id, InventoryItem(name="Аптечка-мат", qty=1, tags=("медицина",)), bucket="stash")
    ok_s, msg_s, c_s = store.craft_from_stash(77, c.id, "meds", "craft_medkit", roll_d20=6)
    assert ok_s and "Скрафчено" in msg_s and c_s is not None
    assert any(it.name == "Полевая аптечка" for it in c_s.stash_items)


def test_energy_hunger_debuffs_food_and_combat(tmp_path) -> None:
    from characters import (
        ENERGY_COMBAT_COST,
        format_character_html,
        get_energy_debuffs,
    )
    from char_wizard import CharacterFlow
    from encounters import EncounterStore

    # 1. Debuff tiers
    assert get_energy_debuffs(10, 10) == ("", 0, 0, 0)
    assert get_energy_debuffs(5, 10) == ("", 0, 0, 0)
    assert get_energy_debuffs(4, 10) == ("Голод (<50%)", -1, -1, -1)
    assert get_energy_debuffs(0, 10) == ("Истощение (0⚡)", -3, -2, -3)

    db = tmp_path / "energy.db"
    store = CharacterStore(db_path=db)
    flow = CharacterFlow(store)
    c = store.create_character(55, "Сталкер")
    assert c.energy == 10 and c.max_energy == 10

    # 2. Spend energy to 4 (<50%) -> debuff appears on sheet & lowers evasion
    c_low = store.spend_energy(55, c.id, 6)
    assert c_low is not None and c_low.energy == 4
    sheet_low = format_character_html(c_low)
    assert "4/10" in sheet_low and "Голод" in sheet_low and "Укл: <b>9</b>" in sheet_low

    # 3. Food restores energy even if HP is full
    store.add_inventory_item(55, c.id, InventoryItem(name="Сухпаёк ИРП", qty=1, tags=("еда",)), bucket="backpack")
    ok_eat, msg_eat, c_fed = store.consume_food_item(55, c.id, "backpack", 0)
    assert ok_eat and c_fed is not None and c_fed.energy == 10
    assert "+6 ⚡" in msg_eat

    # 4. Spend to 0 -> Истощение, then use full restore button
    c_zero = store.spend_energy(55, c.id, 10)
    assert c_zero is not None and c_zero.energy == 0
    sheet_zero = format_character_html(c_zero)
    assert "Истощение" in sheet_zero and "Укл: <b>8</b>" in sheet_zero

    act_rest = flow.handle_callback(55, f"chr:restenergy:{c.id}")
    assert "10/10" in (act_rest.alert_text or "")
    assert store.get_character(55, c.id).energy == 10

    # 5. Combat start spends ENERGY_COMBAT_COST and applies debuffs if energy drops <50%
    store.spend_energy(55, c.id, 6)  # now 4 -> after combat start (4 - 2 = 2) -> <50%
    enc_store = EncounterStore(db_path=db)
    enc = enc_store.create_encounter(
        owner_id=55,
        difficulty="easy",
        party_size=1,
        faction="pmc",
    )
    enc_store.toggle_participant(enc.encounter_id, 55, store)
    ok_st, _, txt_st, _ = enc_store.start_combat(enc.encounter_id, store)
    assert ok_st and txt_st is not None
    c_after_start = store.get_character(55, c.id)
    assert c_after_start.energy == 4 - ENERGY_COMBAT_COST
    assert "Голод" in txt_st


def test_consumable_buffs_debuffs_and_food_shop(tmp_path) -> None:
    from characters import (
        SHOP_CATALOG,
        SHOP_CATEGORIES,
        format_character_html,
        get_active_effects_totals,
        get_effective_charisma,
    )
    from char_wizard import CharacterFlow

    assert any(k == "food" for k, _ in SHOP_CATEGORIES)
    assert len(SHOP_CATALOG["food"]) >= 14

    store = CharacterStore(db_path=tmp_path / "consumables.db")
    flow = CharacterFlow(store)
    c = store.create_character(66, "Дегустатор", credits=1000)

    # Buy cigarettes & whiskey from the new food shop tab
    ok_cig, _, c1 = store.buy_shop_item(66, c.id, "food", "cig_cheap")
    ok_wh, _, c2 = store.buy_shop_item(66, c.id, "food", "alc_whiskey")
    assert ok_cig and ok_wh and c2 is not None
    assert len(c2.inventory_items) == 2

    # Consume cigarette even when HP and energy are full -> Никотин (+1 init, -1 eva)
    ok_use1, msg_use1, c3 = store.consume_food_item(66, c.id, "backpack", 0)
    assert ok_use1 and c3 is not None
    assert "Никотин" in msg_use1
    assert get_active_effects_totals(c3) == (0, -1, 1, 0)

    # Consume whiskey -> Выдержка (+1 atk, -1 eva, +2 cha)
    ok_use2, msg_use2, c4 = store.consume_food_item(66, c.id, "backpack", 0)
    assert ok_use2 and c4 is not None
    assert "Выдержка" in msg_use2
    assert get_active_effects_totals(c4) == (1, -2, 1, 2)
    assert get_effective_charisma(c4) == 2

    # Character sheet reflects evasion debuff (-2 -> 8) and active effects
    sheet = format_character_html(c4)
    assert "Укл: <b>8</b>" in sheet
    assert "Никотин" in sheet and "Выдержка" in sheet

    # Duplicate effect label replaces rather than stacking infinitely
    store.add_inventory_item(
        66, c.id, InventoryItem(name="Пачка сигарет «Дым-9»", tags=("еда", "химия")), bucket="backpack"
    )
    ok_dup, _, c5 = store.consume_food_item(66, c.id, "backpack", 0)
    assert ok_dup and c5 is not None
    assert len(c5.active_effects) == 2
    assert get_active_effects_totals(c5) == (1, -2, 1, 2)

    # Shop UI shows charisma discount from active alcohol effect (+2 CHA -> 92% buy)
    shop_ui = flow.show_shop(66)
    assert "92%" in shop_ui.text

    # Rest clears active effects
    c_rest = store.restore_full_energy(66, c.id)
    assert c_rest is not None
    assert c_rest.active_effects == ()
    assert get_active_effects_totals(c_rest) == (0, 0, 0, 0)


def test_body_part_and_organ_injuries_balance_and_healing(tmp_path) -> None:
    import json
    import random
    from characters import (
        INJURY_PARTS,
        dump_injuries,
        get_effective_charisma,
        get_effective_evasion,
        get_effective_intellect,
        get_effective_max_energy,
        get_injury_debuffs,
        resolve_injury_on_hit,
    )

    db_file = tmp_path / "injuries.db"
    store = CharacterStore(db_file)
    flow = CharacterFlow(store)
    c = store.create_character(
        user_id=77,
        name="Травматолог",
        stats={"Сила": 2, "Реакция": 2, "Интеллект": 1, "Харизма": 1, "Телосложение": -1},
        credits=1000,
    )
    # 1. Ricochet and minor damage (<4 HP, <25% max_hp) do not trigger injuries
    store.add_inventory_item(
        77,
        c.id,
        InventoryItem(name="Кираса", slot="armor", armor_def="КЗ 5", armor_kz=5, durability=10, max_durability=10),
        bucket="equipment",
    )
    ok_ric, msg_ric, c_ric = store.apply_incoming_damage_with_armor(
        77, c.id, 4, hit_zone="body", rng=random.Random(1)
    )
    assert ok_ric and "Рикошет" in msg_ric and c_ric is not None
    assert c_ric.injuries == {}

    c_fresh = store.get_character(77, c.id)
    _, note_minor = resolve_injury_on_hit(
        c_fresh, hp_damage=2, new_hp=c_fresh.hp - 2, hit_zone="body", rng=random.Random(1)
    )
    assert note_minor is None

    # 2. Capped debuffs prevent unplayable snowballing even when many sub-locations are injured
    all_heavy = {pk: {"sev": 2, "stabilized": False} for pk in INJURY_PARTS}
    capped = get_injury_debuffs(all_heavy)
    assert capped.atk_pen == -4
    assert capped.eva_pen == -4
    assert capped.init_pen == -4
    assert capped.max_energy_pen == 4
    assert capped.bleed_per_turn == 2
    assert capped.block_aim_head is True
    assert capped.critical_overload is True

    # 2b. Penetrating big hit can inflict an injury when CON save fails
    got_injury = False
    for seed in range(1, 30):
        c_probe = store.create_character(
            user_id=78,
            name=f"Тест{seed}",
            stats={"Сила": 0, "Реакция": 0, "Интеллект": 0, "Харизма": 0, "Телосложение": -2},
        )
        _, m_probe, c_after_probe = store.apply_incoming_damage_with_armor(
            78, c_probe.id, 10, hit_zone="body", is_crit=True, rng=random.Random(seed)
        )
        if c_after_probe is not None and c_after_probe.injuries:
            assert "Травма" in m_probe
            got_injury = True
            break
    assert got_injury

    # 3. Specific organ & sub-location penalties work as designed
    inj_sample = {
        "eyes": {"sev": 2, "stabilized": False},
        "jaw": {"sev": 1, "stabilized": False},
        "forehead": {"sev": 1, "stabilized": False},
        "lungs": {"sev": 2, "stabilized": False},
        "lower_back": {"sev": 1, "stabilized": False},
        "ribs": {"sev": 2, "stabilized": False},
    }
    c_inj = store.update_field(77, c.id, "injuries_json", dump_injuries(inj_sample))
    assert c_inj is not None
    assert get_effective_charisma(c_inj) == 0  # +1 CHA - 1 (jaw)
    assert get_effective_intellect(c_inj) == 0  # +1 INT - 1 (forehead)
    assert get_effective_max_energy(c_inj) == 6  # (10 - 1 CON) - 1 (jaw) - 2 (lungs)
    # Evasion: 10 + 2(REA) - 1(lungs) - 1(lower_back heavy armor, since КЗ=5 >= 4) = 10
    assert get_effective_evasion(c_inj) == 10

    # Ribs sev 2 adds +1 incoming body damage on penetrating hit
    c_inj_hp = store.update_field(77, c.id, "hp", 14)
    assert c_inj_hp is not None
    ok_pen, msg_pen, c_after_pen = store.apply_incoming_damage_with_armor(
        77, c.id, 6, hit_zone="body", check_injuries=False
    )
    assert ok_pen and c_after_pen is not None
    assert c_after_pen.hp == 12  # 14 - ((6 - 5 armor) + 1 from heavy ribs)
    assert "от рёбер" in msg_pen

    # Sheet renders injuries block cleanly
    sheet = format_character_html(c_after_pen)
    assert "Травмы" in sheet and "Глаза" in sheet and "Лёгкие" in sheet

    # 4. Specialized medical items cure 1 light injury of their zone (or stabilize 1 heavy if no light)
    store.add_inventory_item(
        77,
        c.id,
        InventoryItem(name="Офтальмо-гель / Нейро-спрей", price=75, slot="medkit", tags=("медицина", "химия")),
        bucket="backpack",
    )
    ok_m1, msg_m1, c_m1 = store.apply_medical_item(77, c.id, "backpack", 0)
    assert ok_m1 and c_m1 is not None
    assert len([k for k in ("jaw", "forehead") if k not in c_m1.injuries]) == 1
    assert "вылечено:" in msg_m1

    # 5. Shop surgeon UI & treatment
    shop_med = flow.build_shop_action(c_m1, mode="med", edit_current=True)
    assert "хирурга" in shop_med.text.lower() and "Глаза" in shop_med.text
    ok_surg, _, c_surg = store.heal_injury_at_surgeon(77, c.id, "eyes")
    assert ok_surg and c_surg is not None and "eyes" not in c_surg.injuries

    # 6. Ship medbay Lv.2 cures remaining light injuries + 1 heavy injury
    c_ship = store.update_field(77, c.id, "has_ship", 1)
    assert c_ship is not None
    store.update_field(
        77,
        c.id,
        "ship_json",
        json.dumps({"name": "Корвет", "hull_level": 2, "slots": [{"key": "bridge", "level": 1}, {"key": "medbay", "level": 2}, None, None, None]}),
    )
    ok_bay, msg_bay, c_bay = store.heal_in_ship_medbay(77, c.id)
    assert ok_bay and c_bay is not None
    assert "lower_back" not in c_bay.injuries
    assert len(c_bay.injuries) < len(c_surg.injuries)


def test_shop_rigs_variations(tmp_path) -> None:
    from characters import SHOP_CATALOG

    gear_entries = {key: item for key, _, item in SHOP_CATALOG["gear"]}
    expected_slots = {
        "rig_1": 1,
        "rig_2": 2,
        "rig_3": 3,
        "rig_4": 4,
        "rig_5": 5,
        "rig_6": 6,
    }
    for key, slots in expected_slots.items():
        assert key in gear_entries
        assert gear_entries[key].rig_slots == slots
        assert len(gear_entries[key].rig_items) == slots

    store = CharacterStore(db_path=tmp_path / "rigs_shop.db")
    c = store.create_character(88, "Боец", credits=2000)

    ok_low, _, c = store.buy_shop_item(88, c.id, "gear", "rig_1")
    assert ok_low and c is not None
    ok_high, _, c = store.buy_shop_item(88, c.id, "gear", "rig_6")
    assert ok_high and c is not None

    assert len(c.equipment_items) == 1
    assert c.equipment_items[0].rig_slots == 6
    assert c.equipment_items[0].rig_items == (None, None, None, None, None, None)
    assert len(c.inventory_items) == 1
    assert c.inventory_items[0].rig_slots == 1
    assert c.inventory_items[0].rig_items == (None,)


def test_zone_protection_requires_kz_and_no_craft_arbitrage():
    from characters import (
        CRAFT_RECIPES,
        SHOP_CATALOG,
        _armor_protects_injury_part,
        calc_shop_buy_price,
        calc_shop_sell_price,
        get_item_material_units,
    )

    # Unarmored pouch/gloves must NOT protect arms from injuries; armored gloves with КЗ > 0 DO
    unarmored = (InventoryItem(name="Тактические перчатки и подсумок", slot="clothing", rig_slots=1),)
    assert not _armor_protects_injury_part(unarmored, "hand")
    armored = (InventoryItem(name="Тактические перчатки", slot="armor", armor_kz=2, durability=6, max_durability=6),)
    assert _armor_protects_injury_part(armored, "hand")

    # Bullets cannot be salvaged into metal bars, and no craft recipe yields shop buy->craft->sell arbitrage
    bullet = InventoryItem(name="Патроны 5.56", qty=30, price=2, slot="bullets", ammo_type="5.56", tags=("сталь",))
    assert get_item_material_units(bullet) == {}

    mat_sources: dict[str, float] = {}
    for _, entries in SHOP_CATALOG.items():
        for _, _, it in entries:
            buy = calc_shop_buy_price(it.price * max(1, it.qty), 4)
            for m, u in get_item_material_units(it).items():
                cpu = buy / (u * max(1, it.qty))
                if m not in mat_sources or cpu < mat_sources[m]:
                    mat_sources[m] = cpu

    for _, recipes in CRAFT_RECIPES.items():
        for rkey, _, reqs, out in recipes:
            if all(m in mat_sources for m in reqs):
                min_cost = sum(mat_sources[m] * need for m, need in reqs.items())
                sell_p = calc_shop_sell_price(out.price, 4) * max(1, out.qty)
                assert sell_p <= min_cost, f"Arbitrage detected in {rkey}: {sell_p} > {min_cost}"


def test_v2_2_implants_mechs_energy_and_upgrade_limits(tmp_path) -> None:
    from characters import (
        InventoryItem,
        calc_base_max_energy,
        calc_injury_heal_price,
        get_effective_intellect,
        get_implant_slots_limit,
        get_mech_effective_stats,
    )

    db_file = tmp_path / "v22_chars.db"
    store = CharacterStore(db_file)
    c = store.create_character(
        user_id=901,
        name="Киборг",
        stats={"Сила": 0, "Реакция": -2, "Интеллект": 2, "Харизма": 1, "Телосложение": 2},
        credits=5000,
    )
    # base_max_energy = 10 + 2 = 12
    assert c.max_energy == calc_base_max_energy(2) == 12
    # CON 2 -> 3 implant slots
    assert get_implant_slots_limit(2) == 3

    # Install neuro_coproc and kevlar_mesh
    ok1, _, c1 = store.install_implant(901, c.id, "neuro_coproc")
    assert ok1 and c1 is not None and get_effective_intellect(c1) == 3
    ok2, _, c2 = store.install_implant(901, c.id, "kevlar_mesh")
    assert ok2 and c2 is not None and c2.max_hp == c.max_hp + 2
    # Surgeon price gets +10% per implant
    assert calc_injury_heal_price(1, 1, 2) > calc_injury_heal_price(1, 1, 0)

    # Kevlar mesh gives +1 body KZ (does NOT protect head), capped at 7
    store.add_inventory_item(
        901,
        c.id,
        InventoryItem(name="Кираса", slot="armor", armor_def="КЗ 7", armor_kz=7, durability=10, max_durability=10),
        bucket="equipment",
    )
    ok_hit, msg_hit, _ = store.apply_incoming_damage_with_armor(901, c.id, 7, hit_zone="body", check_injuries=False)
    assert ok_hit and "пробитие" in msg_hit.lower() and "кз 7" in msg_hit.lower()  # 7 >= 7 -> penetrates (capped at 7)

    # Upgrade limit: max 2 upgrades per item & КЗ <= 7
    store.add_inventory_item(
        901,
        c.id,
        InventoryItem(name="Жилет", slot="armor", armor_def="КЗ 5", armor_kz=5, durability=10, max_durability=10),
        bucket="stash",
    )
    for _ in range(10):
        store.add_inventory_item(
            901,
            c.id,
            InventoryItem(name="Сырьё", qty=1, slot="misc", tags=("титан", "металл", "ткань", "резина", "крепёж")),
            bucket="stash",
        )
    ok_u1, _, _ = store.upgrade_stash_item(901, c.id, 0, "up_plates", roll_d20=15)
    ok_u2, _, _ = store.upgrade_stash_item(901, c.id, 0, "up_lining", roll_d20=15)
    assert ok_u1 and ok_u2

    # Mech: reaction = min(mod_rea, pilot_rea + 2) -> pilot -2 + 2 = 0 even with act_agi (+4)
    ok_m1, _, _ = store.install_mech_module(901, c.id, "ch_mech")
    ok_m2, _, c_m = store.install_mech_module(901, c.id, "act_agi")
    assert ok_m1 and ok_m2 and c_m is not None
    eff_m = get_mech_effective_stats(c_m)
    assert eff_m is not None and eff_m["rea"] == 0 and eff_m["hp"] == 36 and eff_m["kz"] == 7


def test_craft_and_install_implants_with_medbay(tmp_path) -> None:
    import json

    from char_wizard import CharacterFlow
    from characters import CRAFT_RECIPES, IMPLANTS_CATALOG, get_implant_key_from_item

    store = CharacterStore(tmp_path / "imp_craft.db")
    c = store.create_character(
        902,
        name="Крафтер",
        stats={"Сила": 0, "Реакция": 0, "Интеллект": 2, "Харизма": 0, "Телосложение": 2},
    )

    # All catalog implants should be craftable in the implants category
    implant_recipes = CRAFT_RECIPES.get("implants", ())
    crafted_keys = {get_implant_key_from_item(r[3]) for r in implant_recipes}
    assert crafted_keys == set(IMPLANTS_CATALOG.keys())

    # Add crafting materials for kevlar_mesh & cyber_optics into stash
    store.add_inventory_item(
        902,
        c.id,
        InventoryItem(
            name="Компоненты",
            qty=10,
            slot="misc",
            tags=("ткань", "титан", "медицина", "оптика", "электроника"),
        ),
        bucket="stash",
    )

    # 1. Craft kevlar_mesh into stash
    ok_craft, _, c_after_craft = store.craft_from_stash(
        902, c.id, "implants", "craft_imp_kevlar_mesh", roll_d20=15
    )
    assert ok_craft and c_after_craft is not None
    imp_idx = next(
        i for i, it in enumerate(c_after_craft.stash_items) if it.slot == "implant"
    )

    # 2. Cannot install crafted implant without ship / medbay
    ok_no_ship, msg_no_ship, _ = store.install_crafted_implant(902, c.id, "stash", imp_idx)
    assert not ok_no_ship and "медблок" in msg_no_ship.lower()

    # Grant ship without medbay -> still blocked
    store.update_field(902, c.id, "has_ship", 1)
    store.update_field(
        902,
        c.id,
        "ship_json",
        json.dumps({"name": "Корвет", "hull_level": 1, "slots": [{"key": "bridge", "level": 1}, None, None]}),
    )
    ok_no_med, msg_no_med, _ = store.install_crafted_implant(902, c.id, "stash", imp_idx)
    assert not ok_no_med and "медблок" in msg_no_med.lower()

    # 3. Install Medbay Lv.1 -> crafted implant installs successfully, consumes item, applies +2 max HP
    store.update_field(
        902,
        c.id,
        "ship_json",
        json.dumps(
            {
                "name": "Корвет",
                "hull_level": 1,
                "slots": [{"key": "bridge", "level": 1}, {"key": "medbay", "level": 1}, None],
            }
        ),
    )
    ok_inst, _, c_inst = store.install_crafted_implant(902, c.id, "stash", imp_idx)
    assert ok_inst and c_inst is not None
    assert "kevlar_mesh" in c_inst.implants
    assert c_inst.max_hp == c.max_hp + 2
    assert all(get_implant_key_from_item(it) != "kevlar_mesh" for it in c_inst.stash_items)

    # 4. UI flow: craft category renders implants and impuse callback installs from stash
    flow = CharacterFlow(store)
    craft_act = flow.build_craft_action(c_inst, cat="implants", page=0)
    assert "Медблок на корабле" in craft_act.text
    assert any("Импланты" in lbl for row in craft_act.keyboard_rows for lbl, _ in row)
    ok_c2, _, c_c2 = store.craft_from_stash(902, c.id, "implants", "craft_imp_cyber_optics", roll_d20=15)
    assert ok_c2 and c_c2 is not None
    opt_idx = next(
        i for i, it in enumerate(c_c2.stash_items) if get_implant_key_from_item(it) == "cyber_optics"
    )
    cb_act = flow.handle_callback(902, f"chr:impuse:{c.id}:s:{opt_idx}:craft")
    assert cb_act.alert_text and "установлен" in cb_act.alert_text.lower()
    final_c = store.get_character(902, c.id)
    assert final_c is not None and "cyber_optics" in final_c.implants
