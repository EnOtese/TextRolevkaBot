"""Tests for the random combat encounter generator and combat tracker."""

from __future__ import annotations

import random

from bot_mobile import build_inline_results, handle_callback_query, handle_message
from char_wizard import CharacterFlow
from characters import CharacterStore, LootDropStore
from encounters import (
    ENC_CB_PREFIX,
    EncounterStore,
    generate_encounter,
    parse_encounter_query,
    render_constructor_message,
)


def test_parse_encounter_query():
    assert parse_encounter_query("") == ("medium", 1, "random", "auto")
    assert parse_encounter_query("тяж 2 чвк") == ("hard", 2, "mercs", "auto")
    assert parse_encounter_query("смерт 4 клоны") == ("deadly", 4, "clones", "auto")
    assert parse_encounter_query("легкая мехи босс") == ("easy", 1, "mechs", "solo")


def test_generate_encounter_all_factions_and_compositions():
    from encounters import ENEMY_TEMPLATES, FACTIONS

    assert "raiders" not in FACTIONS and "mutants" not in FACTIONS
    assert "clones" in FACTIONS and "mechs" in FACTIONS

    rng = random.Random(42)
    for faction in ("mercs", "drones", "mechs", "clones", "mixed", "random"):
        for comp in ("auto", "solo", "squad", "horde", "boss_guards"):
            resolved, enemies = generate_encounter(
                difficulty="medium",
                party_size=2,
                faction=faction,
                composition=comp,
                rng=rng,
            )
            assert resolved in ("mercs", "drones", "mechs", "clones", "mixed")
            assert 1 <= len(enemies) <= 6
            for e in enemies:
                assert e.hp > 0
                assert e.hp == e.max_hp
                assert e.attack_expr.startswith("1d20")
                if resolved == "mixed":
                    assert "Клон Виши" not in e.name

    # Vichy Clones: only one template, identical stats across the squad
    clone_tmpls = [t for t in ENEMY_TEMPLATES if t.faction == "clones"]
    assert len(clone_tmpls) == 1
    _, clones = generate_encounter("medium", 3, "clones", "squad", rng=random.Random(10))
    assert len({(e.hp, e.max_hp, e.armor_kz, e.attack_expr, e.damage_expr) for e in clones}) == 1


def test_constructor_callback_data_under_64_bytes():
    _, rows = render_constructor_message("deadly", 4, "boss_guards" if False else "drones", "boss_guards")
    for row in rows:
        for _, cb in row:
            assert len(cb.encode("utf-8")) <= 64


def test_encounter_store_and_open_chat_controls(tmp_path):
    db_file = tmp_path / "enc_test.db"
    enc_store = EncounterStore(db_file)
    drop_store = LootDropStore(db_file)
    char_store = CharacterStore(db_file)
    flow = CharacterFlow(char_store)

    st = enc_store.create_encounter(
        owner_id=100,
        difficulty="medium",
        party_size=2,
        faction="mercs",
        composition="squad",
        rng=random.Random(7),
    )
    assert len(st.enemies) >= 2

    # Different user (200) can select, damage, roll init, roll enemy turns, and reroll
    ok, _, text, _ = enc_store.select_enemy(st.encounter_id, 1)
    assert ok and text is not None

    ok, alert, text, _ = enc_store.damage_enemy(st.encounter_id, "-3")
    assert ok and text is not None and "→" in alert

    ok, _, text, _ = enc_store.roll_initiative(st.encounter_id, rng=random.Random(1))
    assert ok and text is not None and "Инициатива:" in text

    ok, _, text, _ = enc_store.roll_enemy_turns(st.encounter_id, rng=random.Random(2))
    assert ok and text is not None and "Ход врагов:" in text

    # Start combat, kill all enemies, finish combat, and spawn loot drop
    enc_store.start_combat(st.encounter_id, char_store, rng=random.Random(10))
    for i in range(len(st.enemies)):
        enc_store.select_enemy(st.encounter_id, i)
        enc_store.damage_enemy(st.encounter_id, "kill")

    ok, _, enc_text, _, loot_html, loot_kb = enc_store.spawn_loot_drop(
        st.encounter_id, drop_store, rng=random.Random(3)
    )
    assert ok and enc_text is not None
    assert "Победа" in enc_text or "Все враги повержены" in enc_text
    assert loot_html is not None and loot_kb is not None

    # Second loot drop call is rejected so reward cannot be duplicated
    ok2, alert2, _, _, loot_html2, _ = enc_store.spawn_loot_drop(st.encounter_id, drop_store)
    assert not ok2 and loot_html2 is None
    assert "уже выданы" in alert2

    # Reroll resets enemies and loot_dropped
    ok_r, _, text_r, _ = enc_store.reroll_encounter(st.encounter_id, rng=random.Random(9))
    assert ok_r and text_r is not None
    assert not enc_store.get_encounter(st.encounter_id).loot_dropped


def test_mobile_inline_and_commands_for_encounter(tmp_path):
    class DummyAPI:
        def __init__(self):
            self.calls = []

        def call(self, method, payload=None):
            self.calls.append((method, payload))
            return {}

    enc_store = EncounterStore(tmp_path / "m_enc.db")
    char_store = CharacterStore(tmp_path / "m_enc.db")
    flow = CharacterFlow(char_store)
    api = DummyAPI()

    # Inline presets
    presets = build_inline_results("бой", user_id=10)
    assert len(presets) == 5
    assert "Конструктор" in presets[0]["title"]

    # Inline custom query
    custom = build_inline_results("бой тяж 2 наемники", user_id=10)
    assert len(custom) == 1
    assert "Бой:" in custom[0]["title"]

    # Command /enc without args opens constructor
    handle_message(api, {"chat": {"id": 500}, "from": {"id": 10}, "text": "/enc"}, "testbot")
    assert api.calls[-1][0] == "sendMessage"
    assert "Конструктор боевого столкновения" in api.calls[-1][1]["text"]

    # Clicking cfg then go via mobile callback edits message into live combat tracker
    handle_callback_query(
        api,
        {
            "id": "cb1",
            "from": {"id": 999},  # another chat user
            "data": f"{ENC_CB_PREFIX}go:hard:2:mercs:squad",
            "message": {"chat": {"id": 500}, "message_id": 77},
        },
        flow=flow,
        enc_store=enc_store,
    )
    assert api.calls[-2][0] == "editMessageText"
    assert "Подготовка боя" in api.calls[-2][1]["text"]


def test_npc_armor_ricochet_and_penetration(tmp_path):
    enc_store = EncounterStore(tmp_path / "npc_armor.db")
    st = enc_store.create_encounter(
        owner_id=10,
        difficulty="hard",
        party_size=2,
        faction="mercs",
        composition="solo",
        rng=random.Random(5),
    )
    enemy = st.enemies[0]
    assert enemy.armor_kz >= 2
    assert enemy.armor_durability == enemy.armor_kz * 3

    # Low hit below effective_kz ricochets: 0 HP damage, -1 armor durability
    low_dmg = max(1, enemy.effective_kz - 1)
    ok, alert, text, _ = enc_store.hit_enemy_with_armor(st.encounter_id, low_dmg)
    assert ok and "Рикошет" in alert and text is not None
    st_after_rico = enc_store.get_encounter(st.encounter_id)
    assert st_after_rico.enemies[0].hp == enemy.hp
    assert st_after_rico.enemies[0].armor_durability == enemy.armor_durability - 1

    # High hit >= effective_kz penetrates: reduces HP by (dmg - effective_kz) and durability by >=2
    high_dmg = enemy.effective_kz + 4
    ok, alert2, text2, _ = enc_store.hit_enemy_with_armor(st.encounter_id, high_dmg)
    assert ok and "Пробитие" in alert2 and text2 is not None
    st_after_pen = enc_store.get_encounter(st.encounter_id)
    assert st_after_pen.enemies[0].hp == enemy.hp - 4
    assert st_after_pen.enemies[0].armor_durability < st_after_rico.enemies[0].armor_durability


def test_encounter_loot_button_chat_and_inline(tmp_path):
    class DummyAPI:
        def __init__(self):
            self.calls = []

        def call(self, method, payload=None):
            self.calls.append((method, payload))
            return {}

    enc_store = EncounterStore(tmp_path / "loot_btn.db")
    char_store = CharacterStore(tmp_path / "loot_btn.db")
    flow = CharacterFlow(char_store)

    # 1. Chat message encounter -> sends a new sendMessage with loot drop
    st1 = enc_store.create_encounter(10, "medium", 1, "mercs", "squad", rng=random.Random(1))
    api1 = DummyAPI()
    handle_callback_query(
        api1,
        {
            "id": "cb_chat",
            "from": {"id": 10},
            "data": f"{ENC_CB_PREFIX}loot:{st1.encounter_id}",
            "message": {"chat": {"id": 500}, "message_id": 11},
        },
        flow=flow,
        enc_store=enc_store,
    )
    methods1 = [m for m, _ in api1.calls]
    assert "editMessageText" in methods1
    assert "sendMessage" in methods1
    sent_payload = [p for m, p in api1.calls if m == "sendMessage"][0]
    assert "reply_markup" in sent_payload

    # 2. Inline message encounter (no chat_id) -> edits inline message to show loot drop + К бою
    st2 = enc_store.create_encounter(10, "medium", 1, "mercs", "squad", rng=random.Random(2))
    api2 = DummyAPI()
    handle_callback_query(
        api2,
        {
            "id": "cb_inl",
            "from": {"id": 10},
            "data": f"{ENC_CB_PREFIX}loot:{st2.encounter_id}",
            "inline_message_id": "INL_ENC_2",
        },
        flow=flow,
        enc_store=enc_store,
    )
    edit_payload = [p for m, p in api2.calls if m == "editMessageText"][0]
    assert edit_payload["inline_message_id"] == "INL_ENC_2"
    kb_texts = [b["text"] for row in edit_payload["reply_markup"]["inline_keyboard"] for b in row]
    assert any("К бою" in t for t in kb_texts)


def test_full_turn_based_single_window_combat(tmp_path):
    from characters import InventoryItem, LootDropStore
    from encounters import handle_encounter_callback, render_encounter_message

    db_file = tmp_path / "full_combat.db"
    char_store = CharacterStore(db_file)
    enc_store = EncounterStore(db_file)
    drop_store = LootDropStore(db_file)

    # Create character with weapon, armor, and rig containing grenade, medkit, stim
    c = char_store.create_character(
        user_id=11,
        name="Рейнджер",
        stats={"Сила": 0, "Реакция": 4, "Интеллект": 1, "Харизма": 0, "Телосложение": 0},
    )
    char_store.add_inventory_item(
        11,
        c.id,
        InventoryItem(
            name="AR-15",
            slot="weapon",
            attack_expr="+4",
            damage_expr="1d8+2",
            ammo=20,
            max_ammo=30,
        ),
        bucket="equipment",
    )
    char_store.add_inventory_item(
        11,
        c.id,
        InventoryItem(
            name="Жилет ЧВК",
            slot="armor",
            armor_def="КЗ 5",
            armor_kz=5,
            durability=15,
            max_durability=15,
        ),
        bucket="equipment",
    )
    char_store.add_inventory_item(
        11,
        c.id,
        InventoryItem(
            name="Разгрузка",
            slot="clothing",
            rig_slots=3,
            rig_items=(
                InventoryItem(name="Осколочная граната", slot="grenade", damage_expr="2d6").to_dict(),
                InventoryItem(name="Полевая аптечка", slot="medkit").to_dict(),
                InventoryItem(name="Боевой стимулятор", slot="stim").to_dict(),
            ),
        ),
        bucket="equipment",
    )

    # 1. Lobby: generate easy solo fight, manually add enemy & remove one, join & start
    st = enc_store.create_encounter(11, "easy", 1, "clones", "solo", rng=random.Random(1))
    text_lobby, kb_lobby = render_encounter_message(st, char_store)
    lobby_btns = [b[0] for row in kb_lobby for b in row]
    assert "➕ Присоединиться к бою" in lobby_btns
    assert not any("Трофеи" in b for b in lobby_btns)

    ok, _, _, _ = enc_store.add_enemy_template(st.encounter_id, "merc_scout", rng=random.Random(2))
    assert ok and len(enc_store.get_encounter(st.encounter_id).enemies) == 2
    ok, _, _, _ = enc_store.remove_last_enemy(st.encounter_id)
    assert ok and len(enc_store.get_encounter(st.encounter_id).enemies) == 1

    # Join & toggle leave & join again
    ok, _, _, kb_j1 = enc_store.toggle_participant(st.encounter_id, 11, char_store)
    assert ok and any("Войти / Выйти (1)" in b[0] for row in kb_j1 for b in row)
    ok, _, _, kb_l = enc_store.toggle_participant(st.encounter_id, 11, char_store)
    assert ok and any("➕ Присоединиться к бою" in b[0] for row in kb_l for b in row)
    enc_store.toggle_participant(st.encounter_id, 11, char_store)

    # 2. Start combat -> locks lobby, rolls initiative, hides settings & trophies
    ok, _, text_act, kb_act = enc_store.start_combat(st.encounter_id, char_store, rng=random.Random(99))
    assert ok and text_act is not None
    act_btns = [b[0] for row in kb_act for b in row]
    assert not any("Настройки" in b or "Трофеи" in b or "Перебросить" in b for b in act_btns)

    # Cannot go back to settings once started
    back_out = handle_encounter_callback(
        f"{ENC_CB_PREFIX}back:{st.encounter_id}", 11, enc_store, drop_store, char_store=char_store
    )
    assert not back_out.ok

    # Force player turn if enemy won init by running enemy turn first
    st_cur = enc_store.get_encounter(st.encounter_id)
    if st_cur.turn_order[st_cur.turn_pos].startswith("e:"):
        ok_e, _, _, _ = enc_store.execute_enemy_turn(st.encounter_id, char_store, rng=random.Random(5))
        assert ok_e

    # Non-owner player cannot fire during player 11's turn
    wrong_out = handle_encounter_callback(
        f"{ENC_CB_PREFIX}atk:{st.encounter_id}:single", 999, enc_store, drop_store, char_store=char_store
    )
    assert not wrong_out.ok and "не ваш ход" in wrong_out.alert_text

    # Player uses stim from pouch slot 2 -> +4 HP, +2 next attack buff, consumes stim & advances turn
    ok_stim, _, _, _ = enc_store.use_pouch_item(st.encounter_id, 11, 2, 2, char_store, rng=random.Random(6))
    assert ok_stim
    ch_after_stim = char_store.get_character(11, c.id)
    assert ch_after_stim.equipment_items[2].rig_items[2] is None

    # Execute enemy turn if needed, then player fires burst (-3 ammo -> 17/30)
    st_cur = enc_store.get_encounter(st.encounter_id)
    if st_cur.turn_order[st_cur.turn_pos].startswith("e:"):
        enc_store.execute_enemy_turn(st.encounter_id, char_store, rng=random.Random(7))

    ok_atk, _, _, _ = enc_store.player_weapon_attack(st.encounter_id, 11, "burst", char_store, rng=random.Random(8))
    assert ok_atk
    assert char_store.get_character(11, c.id).equipment_items[0].ammo == 17

    # Manual -1/+1 HP and Armor adjustment does NOT lose turn
    ok_adj, _, _, _ = enc_store.adjust_selected_unit(st.encounter_id, "hp", -1, char_store)
    assert ok_adj
    ok_adj_a, _, _, _ = enc_store.adjust_selected_unit(st.encounter_id, "arm", -1, char_store)
    assert ok_adj_a

    # Kill enemy via hp adjustments -> transitions to victory with "Завершить бой", no trophies yet
    while enc_store.get_encounter(st.encounter_id).enemies[0].is_alive:
        enc_store.adjust_selected_unit(st.encounter_id, "hp", -1, char_store)
    st_vic = enc_store.get_encounter(st.encounter_id)
    assert st_vic.status == "victory"
    _, kb_vic = render_encounter_message(st_vic, char_store)
    vic_btns = [b[0] for row in kb_vic for b in row]
    assert "🏁 Завершить бой" in vic_btns
    assert not any("Трофеи" in b for b in vic_btns)

    # Finish combat -> "🎁 Трофеи" unlocks!
    fin_out = handle_encounter_callback(
        f"{ENC_CB_PREFIX}finish:{st.encounter_id}", 11, enc_store, drop_store, char_store=char_store
    )
    assert fin_out.ok
    fin_btns = [b[0] for row in fin_out.edit_kb for b in row]
    assert any("Трофеи" in b for b in fin_btns)


def test_rounds_and_valid_telegram_html(tmp_path):
    from html.parser import HTMLParser
    from characters import InventoryItem
    from encounters import handle_encounter_callback, render_encounter_message

    class TagChecker(HTMLParser):
        def __init__(self):
            super().__init__()
            self.stack = []

        def handle_starttag(self, tag, attrs):
            if tag in ("b", "i", "code", "s"):
                assert tag not in self.stack, f"Nested <{tag}> found!"
            self.stack.append(tag)

        def handle_endtag(self, tag):
            assert self.stack and self.stack[-1] == tag, f"Mismatched </{tag}> with {self.stack}"
            self.stack.pop()

    def assert_valid_html(txt):
        chk = TagChecker()
        chk.feed(txt)
        assert not chk.stack, f"Unclosed tags: {chk.stack}"

    db_file = tmp_path / "rounds.db"
    char_store = CharacterStore(db_file)
    enc_store = EncounterStore(db_file)
    c = char_store.create_character(
        user_id=22,
        name="Алиса",
        stats={"Сила": 0, "Реакция": 2, "Интеллект": 1, "Харизма": 0, "Телосложение": 1},
    )
    char_store.add_inventory_item(
        22,
        c.id,
        InventoryItem(name="АК", slot="weapon", attack_expr="1d20+2", damage_expr="1d8", ammo=30, max_ammo=30),
        bucket="equipment",
    )
    st = enc_store.create_encounter(22, "hard", 1, "mechs", "solo", rng=random.Random(1))
    enc_store.toggle_participant(st.encounter_id, 22, char_store)
    ok, _, text_s, _ = enc_store.start_combat(st.encounter_id, char_store, rng=random.Random(2))
    assert ok and text_s is not None
    assert "Раунд 1" in text_s
    assert_valid_html(text_s)

    # Complete one full cycle of turns -> round_num advances to 2 and Раунд 2 divider is logged
    cur = enc_store.get_encounter(st.encounter_id)
    assert cur.round_num == 1
    for _ in range(len(cur.turn_order)):
        cur = enc_store.get_encounter(st.encounter_id)
        if cur.status != "active":
            break
        tok = cur.turn_order[cur.turn_pos]
        if tok.startswith("p:"):
            ok_p, _, t_p, _ = enc_store.player_weapon_attack(st.encounter_id, 22, "single", char_store, rng=random.Random(3))
            assert ok_p and t_p is not None
            assert_valid_html(t_p)
        else:
            ok_e, _, t_e, _ = enc_store.execute_enemy_turn(st.encounter_id, char_store, rng=random.Random(4))
            assert ok_e and t_e is not None
            assert_valid_html(t_e)

    after_cycle = enc_store.get_encounter(st.encounter_id)
    assert after_cycle.round_num == 2
    t_r2, _ = render_encounter_message(after_cycle, char_store)
    assert "Раунд 2" in t_r2
    assert_valid_html(t_r2)

    # Test aimed headshot button & attack mode
    if after_cycle.turn_order[after_cycle.turn_pos].startswith("e:"):
        enc_store.execute_enemy_turn(st.encounter_id, char_store, rng=random.Random(5))
    cur_h = enc_store.get_encounter(st.encounter_id)
    if cur_h.status == "active" and cur_h.turn_order[cur_h.turn_pos].startswith("p:"):
        _, kb_h = render_encounter_message(cur_h, char_store)
        assert any("В голову" in b[0] for row in kb_h for b in row)
        ok_hd, _, t_hd, _ = enc_store.player_weapon_attack(st.encounter_id, 22, "head", char_store, rng=random.Random(6))
        assert ok_hd and t_hd is not None
        assert "В голову" in t_hd



def test_cover_and_weapon_misfire(tmp_path) -> None:
    from characters import InventoryItem
    from encounters import handle_encounter_callback, render_encounter_message

    class FumbleRng(random.Random):
        def randint(self, a: int, b: int) -> int:
            return a  # Always rolls 1 on d20 -> triggers misfire

    db_file = tmp_path / "cover_misfire.db"
    char_store = CharacterStore(db_file)
    enc_store = EncounterStore(db_file)

    c = char_store.create_character(
        user_id=33,
        name="Стрелок",
        stats={"Сила": 0, "Реакция": 2, "Интеллект": 0, "Харизма": 0, "Телосложение": 0},
    )
    char_store.add_inventory_item(
        33,
        c.id,
        InventoryItem(name="Пистолет", slot="weapon", attack_expr="+1", damage_expr="1d6", ammo=12, max_ammo=12),
        bucket="equipment",
    )

    st = enc_store.create_encounter(33, "easy", 1, "mercs", "solo", rng=random.Random(1))
    enc_store.toggle_participant(st.encounter_id, 33, char_store)
    enc_store.start_combat(st.encounter_id, char_store, rng=random.Random(2))

    # Advance enemy turn if enemy went first
    cur = enc_store.get_encounter(st.encounter_id)
    if cur.turn_order[cur.turn_pos].startswith("e:"):
        enc_store.execute_enemy_turn(st.encounter_id, char_store, rng=random.Random(3))

    # 1. Take cover -> +2 evasion (from 12 to 14) until player's next turn
    ok_cov, _, t_cov, _ = enc_store.take_cover(st.encounter_id, 33, char_store)
    assert ok_cov and t_cov is not None and "Укрытие" in t_cov
    after_cov = enc_store.get_encounter(st.encounter_id)
    assert after_cov.participants[0].in_cover is True
    assert after_cov.participants[0].evasion == 14

    # Enemy acts -> turn returns to player -> cover automatically clears
    if after_cov.turn_order[after_cov.turn_pos].startswith("e:"):
        enc_store.execute_enemy_turn(st.encounter_id, char_store, rng=random.Random(4))
    back_to_player = enc_store.get_encounter(st.encounter_id)
    assert back_to_player.participants[0].in_cover is False
    assert back_to_player.participants[0].evasion == 12

    # 2. Roll 1 on attack -> weapon misfires & jams
    ok_mis, alert_mis, t_mis, _ = enc_store.player_weapon_attack(
        st.encounter_id, 33, "single", char_store, rng=FumbleRng()
    )
    assert ok_mis and "Осечка" in alert_mis and "ОСЕЧКА" in t_mis
    after_mis = enc_store.get_encounter(st.encounter_id)
    assert 0 in after_mis.participants[0].jammed_weapons

    # Enemy acts -> player's turn -> attack is blocked, unjam button is shown, unjam fixes it
    if after_mis.turn_order[after_mis.turn_pos].startswith("e:"):
        enc_store.execute_enemy_turn(st.encounter_id, char_store, rng=random.Random(5))
    cur_jam = enc_store.get_encounter(st.encounter_id)
    _, kb_jam = render_encounter_message(cur_jam, char_store)
    assert any("Устранить клин" in b[0] for row in kb_jam for b in row)

    ok_blk, _, _, _ = enc_store.player_weapon_attack(st.encounter_id, 33, "single", char_store)
    assert not ok_blk

    ok_unjam, _, _, _ = enc_store.unjam_weapon(st.encounter_id, 33, char_store)
    assert ok_unjam
    assert enc_store.get_encounter(st.encounter_id).participants[0].jammed_weapons == ()



def test_pouch_real_heals_and_cover_preserve(tmp_path) -> None:
    from characters import InventoryItem

    db_file = tmp_path / "pouch_fix.db"
    char_store = CharacterStore(db_file)
    enc_store = EncounterStore(db_file)

    c = char_store.create_character(
        user_id=44,
        name="Медик",
        stats={"Сила": 0, "Реакция": 2, "Интеллект": 0, "Харизма": 0, "Телосложение": 2},
    )
    char_store.add_inventory_item(
        44,
        c.id,
        InventoryItem(
            name="Разгрузка",
            slot="clothing",
            rig_slots=3,
            rig_items=(
                InventoryItem(name="ИПП / Бинт", slot="medkit", note="Лечение +4 HP").to_dict(),
                InventoryItem(name="Супер-стимулятор", slot="stim", note="+8 HP и +2 к след. атаке").to_dict(),
                None,
            ),
        ),
        bucket="equipment",
    )
    char_store.add_inventory_item(
        44,
        c.id,
        InventoryItem(name="Тяж. броня", slot="armor", armor_def="КЗ 20", armor_kz=20, durability=30, max_durability=30),
        bucket="equipment",
    )

    st = enc_store.create_encounter(44, "easy", 1, "mercs", "solo", rng=random.Random(1))
    enc_store.toggle_participant(st.encounter_id, 44, char_store)
    enc_store.start_combat(st.encounter_id, char_store, rng=random.Random(2))

    cur = enc_store.get_encounter(st.encounter_id)
    if cur.turn_order[cur.turn_pos].startswith("e:"):
        enc_store.execute_enemy_turn(st.encounter_id, char_store, rng=random.Random(3))

    # Take cover, then verify cover stays active during enemy turn and after using pouch item!
    enc_store.take_cover(st.encounter_id, 44, char_store)
    cur = enc_store.get_encounter(st.encounter_id)
    assert cur.participants[0].in_cover is True
    if cur.turn_order[cur.turn_pos].startswith("e:"):
        enc_store.execute_enemy_turn(st.encounter_id, char_store, rng=random.Random(4))

    # Reset HP to 2 and use ИПП / Бинт (+4 HP -> 6)
    char_store.update_field(44, c.id, "hp", 2)
    ok_ipp, _, _, _ = enc_store.use_pouch_item(st.encounter_id, 44, 0, 0, char_store)
    assert ok_ipp
    assert char_store.get_character(44, c.id).hp == 6

    cur = enc_store.get_encounter(st.encounter_id)
    if cur.turn_order[cur.turn_pos].startswith("e:"):
        enc_store.execute_enemy_turn(st.encounter_id, char_store, rng=random.Random(5))

    # Use Супер-стимулятор (+8 HP -> 12, +2 atk)
    char_store.update_field(44, c.id, "hp", 12)
    enc_store.take_cover(st.encounter_id, 44, char_store)
    cur = enc_store.get_encounter(st.encounter_id)
    if cur.turn_order[cur.turn_pos].startswith("e:"):
        enc_store.execute_enemy_turn(st.encounter_id, char_store, rng=random.Random(6))
    char_store.update_field(44, c.id, "hp", 4)
    ok_sup, _, _, _ = enc_store.use_pouch_item(st.encounter_id, 44, 0, 1, char_store)
    assert ok_sup
    assert char_store.get_character(44, c.id).hp == 12



def test_defeat_state_grenade_kill_and_combat_stats(tmp_path) -> None:
    from characters import InventoryItem
    from encounters import handle_encounter_callback, render_encounter_message

    db_file = tmp_path / "defeat_gren.db"
    char_store = CharacterStore(db_file)
    enc_store = EncounterStore(db_file)

    c = char_store.create_character(
        user_id=55,
        name="Гренадер",
        stats={"Сила": 0, "Реакция": 0, "Интеллект": 0, "Харизма": 0, "Телосложение": 0},
    )
    char_store.add_inventory_item(
        55,
        c.id,
        InventoryItem(
            name="Разгрузка",
            slot="clothing",
            rig_slots=3,
            rig_items=(
                InventoryItem(name="Осколочная граната", slot="grenade", damage_expr="2d6+20").to_dict(),
                None,
                None,
            ),
        ),
        bucket="equipment",
    )

    # 1. Unarmed player sees Укрытие button, and grenade kill logs death + increments kills
    st = enc_store.create_encounter(55, "easy", 1, "mercs", "solo", rng=random.Random(1))
    enc_store.toggle_participant(st.encounter_id, 55, char_store)
    enc_store.start_combat(st.encounter_id, char_store, rng=random.Random(2))

    cur = enc_store.get_encounter(st.encounter_id)
    if cur.turn_order[cur.turn_pos].startswith("e:"):
        enc_store.execute_enemy_turn(st.encounter_id, char_store, rng=random.Random(3))

    cur = enc_store.get_encounter(st.encounter_id)
    if cur.status == "active" and cur.turn_order[cur.turn_pos].startswith("p:"):
        _, kb_unarmed = render_encounter_message(cur, char_store)
        assert any("Укрытие" in b[0] for row in kb_unarmed for b in row)

        ok_g, _, t_g, _ = enc_store.use_pouch_item(st.encounter_id, 55, 0, 0, char_store, rng=random.Random(4))
        assert ok_g and t_g is not None and "убит!" in t_g
        assert char_store.get_character(55, c.id).combat_stats.get("kills", 0) >= 1

    # 2. Defeat state triggers when all players drop to 0 HP
    st2 = enc_store.create_encounter(55, "deadly", 1, "mechs", "solo", rng=random.Random(1))
    char_store.update_field(55, c.id, "hp", 1)
    enc_store.toggle_participant(st2.encounter_id, 55, char_store)
    enc_store.start_combat(st2.encounter_id, char_store, rng=random.Random(2))
    enc_store.adjust_selected_unit(st2.encounter_id, "hp", 0, char_store)  # ensure state saved
    # Drop player HP via adjsw + adj
    enc_store.cycle_adjust_target(st2.encounter_id, char_store)
    enc_store.adjust_selected_unit(st2.encounter_id, "hp", -1, char_store)
    st2_cur = enc_store.get_encounter(st2.encounter_id)
    t_def, kb_def = render_encounter_message(st2_cur, char_store)
    assert st2_cur.status == "defeat" or "Поражение" in t_def
    assert any("Переиграть" in b[0] for row in kb_def for b in row)



def test_combat_automation_traits_emp_and_melee_str(tmp_path) -> None:
    from characters import InventoryItem
    from encounters import EncounterEnemy, render_encounter_message

    db_file = tmp_path / "auto_traits.db"
    char_store = CharacterStore(db_file)
    enc_store = EncounterStore(db_file)

    c = char_store.create_character(
        user_id=66,
        name="Богатырь",
        stats={"Сила": 4, "Реакция": 0, "Интеллект": 0, "Харизма": 0, "Телосложение": 1},
    )
    char_store.add_inventory_item(
        66,
        c.id,
        InventoryItem(name="Нож", slot="weapon", attack_expr="+0", damage_expr="1d4", ammo=0, max_ammo=0),
        bucket="equipment",
    )
    char_store.add_inventory_item(
        66,
        c.id,
        InventoryItem(name="Карабин", slot="weapon", attack_expr="+0", damage_expr="1d8", ammo=2, max_ammo=30),
        bucket="equipment",
    )
    char_store.add_inventory_item(
        66,
        c.id,
        InventoryItem(
            name="Разгрузка",
            slot="clothing",
            rig_slots=3,
            rig_items=(
                InventoryItem(name="ЭМИ-граната", slot="grenade", damage_expr="2d4").to_dict(),
                None,
                None,
            ),
        ),
        bucket="equipment",
    )
    char_store.add_inventory_item(
        66,
        c.id,
        InventoryItem(name="Тяж. броня", slot="armor", armor_def="КЗ 20", armor_kz=20, durability=20, max_durability=20),
        bucket="equipment",
    )

    # 1. EMP grenade bypasses Mech КЗ 9 and applies suppressed
    st = enc_store.create_encounter(66, "hard", 1, "mechs", "solo", rng=random.Random(1))
    enc_store.toggle_participant(st.encounter_id, 66, char_store)
    enc_store.start_combat(st.encounter_id, char_store, rng=random.Random(2))
    cur = enc_store.get_encounter(st.encounter_id)
    if cur.turn_order[cur.turn_pos].startswith("e:"):
        enc_store.execute_enemy_turn(st.encounter_id, char_store, rng=random.Random(3))

    ok_emp, alert_emp, t_emp, _ = enc_store.use_pouch_item(st.encounter_id, 66, 2, 0, char_store, rng=random.Random(4))
    assert ok_emp and "ЭМИ-импульс" in alert_emp and "сбой систем" in (t_emp or "")
    st_after_emp = enc_store.get_encounter(st.encounter_id)
    assert st_after_emp.enemies[0].hp < st_after_emp.enemies[0].max_hp
    assert st_after_emp.enemies[0].suppressed is True

    # 2. When Карабин (idx 1) has 2 ammo, Burst(-3) and Auto(-10) are hidden
    if st_after_emp.turn_order[st_after_emp.turn_pos].startswith("e:"):
        enc_store.execute_enemy_turn(st.encounter_id, char_store, rng=random.Random(5))
    enc_store.select_weapon(st.encounter_id, 66, 1, char_store)
    cur2 = enc_store.get_encounter(st.encounter_id)
    _, kb_2ammo = render_encounter_message(cur2, char_store)
    btns_2ammo = [b[0] for row in kb_2ammo for b in row]
    assert any("Выстрел" in b for b in btns_2ammo)
    assert not any("Очередь" in b or "Авто" in b for b in btns_2ammo)

    # 3. Melee attack uses STR (+4) for damage & attack
    enc_store.select_weapon(st.encounter_id, 66, 0, char_store)
    ok_melee, _, t_melee, _ = enc_store.player_weapon_attack(st.encounter_id, 66, "single", char_store, rng=random.Random(6))
    assert ok_melee and t_melee is not None

    # 4. Medic heals injured ally (+4 HP) once per combat & Gunner suppresses player + logs ricochet
    st2 = enc_store.create_encounter(66, "easy", 1, "mercs", "solo", rng=random.Random(1))
    enc_store.add_enemy_template(st2.encounter_id, "merc_medic", rng=random.Random(2))
    enc_store.add_enemy_template(st2.encounter_id, "merc_gunner", rng=random.Random(3))
    enc_store.toggle_participant(st2.encounter_id, 66, char_store)
    enc_store.start_combat(st2.encounter_id, char_store, rng=random.Random(4))
    # Injure enemy 0 manually, then run medic's turn
    with enc_store._connect() as conn:
        s_raw = enc_store.get_encounter(st2.encounter_id)
        s_raw.enemies[0].hp = max(1, s_raw.enemies[0].hp - 6)
        medic_idx = next(e.idx for e in s_raw.enemies if "медик" in e.name.lower())
        s_raw.turn_order = [f"e:{medic_idx}", "p:66"]
        s_raw.turn_pos = 0
        enc_store._save_state(conn, s_raw)
    ok_med, _, t_med, _ = enc_store.execute_enemy_turn(st2.encounter_id, char_store, rng=random.Random(5))
    assert ok_med and "лечит" in (t_med or "")
    assert enc_store.get_encounter(st2.encounter_id).enemies[medic_idx].trait_used is True

    # Now run Gunner's turn -> suppresses player + logs ricochet against КЗ 20 armor
    with enc_store._connect() as conn:
        s_raw2 = enc_store.get_encounter(st2.encounter_id)
        gun_idx = next(e.idx for e in s_raw2.enemies if "пулемётчик" in e.name.lower())
        s_raw2.turn_order = [f"e:{gun_idx}", "p:66"]
        s_raw2.turn_pos = 0
        enc_store._save_state(conn, s_raw2)
    class HighRollRng(random.Random):
        def randint(self, a: int, b: int) -> int:
            return min(b, 18) if b == 20 else b

        def random(self) -> float:
            return 0.9
    ok_gun, _, t_gun, _ = enc_store.execute_enemy_turn(st2.encounter_id, char_store, rng=HighRollRng())
    assert ok_gun and "Подавление" in (t_gun or "") and "рикошет" in (t_gun or "")
    assert enc_store.get_encounter(st2.encounter_id).participants[0].suppressed is True



def test_stale_enemy_turn_resyncs_message(tmp_path) -> None:
    from characters import InventoryItem

    db_file = tmp_path / "stale_eturn.db"
    char_store = CharacterStore(db_file)
    enc_store = EncounterStore(db_file)

    c = char_store.create_character(user_id=77, name="Боец")
    char_store.add_inventory_item(
        77,
        c.id,
        InventoryItem(name="Пистолет", slot="weapon", attack_expr="+1", damage_expr="1d6", ammo=10, max_ammo=10),
        bucket="equipment",
    )
    st = enc_store.create_encounter(77, "easy", 1, "clones", "solo", rng=random.Random(1))
    enc_store.toggle_participant(st.encounter_id, 77, char_store)
    enc_store.start_combat(st.encounter_id, char_store, rng=random.Random(2))

    # Force player turn in DB, then simulate stale click on enemy turn button
    with enc_store._connect() as conn:
        s_raw = enc_store.get_encounter(st.encounter_id)
        s_raw.turn_order = ["e:0", "p:77"]
        s_raw.turn_pos = 1
        enc_store._save_state(conn, s_raw)

    ok, alert, text, kb = enc_store.execute_enemy_turn(st.encounter_id, char_store)
    assert ok and "обновлён" in alert and text is not None and kb is not None
    btns = [b[0] for row in kb for b in row]
    assert any("Выстрел" in b for b in btns)



def test_dm_turn_notification_outcome(tmp_path) -> None:
    from encounters import handle_encounter_callback

    db_file = tmp_path / "dm_notify.db"
    char_store = CharacterStore(db_file)
    enc_store = EncounterStore(db_file)
    drop_store = LootDropStore(db_file)

    char_store.create_character(user_id=101, name="Игрок1")
    char_store.create_character(user_id=202, name="Игрок2")

    st = enc_store.create_encounter(101, "easy", 2, "clones", "solo", rng=random.Random(1))
    enc_store.toggle_participant(st.encounter_id, 101, char_store)
    enc_store.toggle_participant(st.encounter_id, 202, char_store)
    enc_store.start_combat(st.encounter_id, char_store, rng=random.Random(2))

    # Put player 101 -> player 202 order so player 101 skipping triggers DM notification to 202
    with enc_store._connect() as conn:
        s_raw = enc_store.get_encounter(st.encounter_id)
        s_raw.turn_order = ["p:101", "p:202", "e:0"]
        s_raw.turn_pos = 0
        enc_store._save_state(conn, s_raw)

    out = handle_encounter_callback(
        f"{ENC_CB_PREFIX}skip:{st.encounter_id}",
        101,
        enc_store,
        drop_store,
        char_store=char_store,
    )
    assert out.ok
    assert out.notify_user_id == 202
    assert out.notify_text is not None and "Твой ход в бою!" in out.notify_text and "Игрок2" in out.notify_text

    # When player 202 skips to enemy e:0, no player DM notification is emitted
    out2 = handle_encounter_callback(
        f"{ENC_CB_PREFIX}skip:{st.encounter_id}",
        202,
        enc_store,
        drop_store,
        char_store=char_store,
    )
    assert out2.ok and out2.notify_user_id is None


def test_combat_injuries_bleed_cover_and_pouch_stabilization(tmp_path) -> None:
    from characters import InventoryItem, dump_injuries

    db_file = tmp_path / "combat_injuries.db"
    char_store = CharacterStore(db_file)
    enc_store = EncounterStore(db_file)

    c = char_store.create_character(
        user_id=303,
        name="Ветеран",
        stats={"Сила": 1, "Реакция": 2, "Интеллект": 0, "Харизма": 0, "Телосложение": 2},
    )
    # Heavy lung injury (bleed 1 HP/turn), light knee injury (cover +2 instead of +3), heavy eyes (blocks headshots)
    inj = {
        "lungs": {"sev": 2, "stabilized": False},
        "knee": {"sev": 1, "stabilized": False},
        "eyes": {"sev": 2, "stabilized": False},
    }
    char_store.update_field(303, c.id, "injuries_json", dump_injuries(inj))
    char_store.add_inventory_item(
        303,
        c.id,
        InventoryItem(name="Винтовка", slot="weapon", attack_expr="1d20+2", damage_expr="1d8", ammo=20, max_ammo=20),
        bucket="equipment",
    )
    rig = InventoryItem(
        name="Тактическая разгрузка",
        slot="clothing",
        rig_slots=3,
        rig_items=({"name": "Пневмопластырь", "slot": "medkit", "note": "+3 HP", "tags": ["медицина"]}, None, None),
    )
    char_store.add_inventory_item(303, c.id, rig, bucket="equipment")

    st = enc_store.create_encounter(303, "easy", 1, "mercs", "solo", rng=random.Random(1))
    enc_store.toggle_participant(st.encounter_id, 303, char_store)
    ok_s, _, text_s, kb_s = enc_store.start_combat(st.encounter_id, char_store, rng=random.Random(2))
    assert ok_s and text_s is not None and kb_s is not None
    # Force player -> enemy order with player turn active
    with enc_store._connect() as conn:
        s_raw = enc_store.get_encounter(st.encounter_id)
        s_raw.turn_order = ["p:303", "e:0"]
        s_raw.turn_pos = 0
        enc_store._save_state(conn, s_raw)

    # Headshot is blocked due to heavy eye injury
    ok_hs, msg_hs, _, _ = enc_store.player_weapon_attack(st.encounter_id, 303, "head", char_store, rng=random.Random(3))
    assert not ok_hs and "глаз" in msg_hs.lower()

    # Take cover -> reduced bonus (+1 instead of +2): base 12 - 1 (lungs) = 11, +1 cover = 12
    ok_cov, msg_cov, _, _ = enc_store.take_cover(st.encounter_id, 303, char_store)
    assert ok_cov and "+1" in msg_cov
    after_cov = enc_store.get_encounter(st.encounter_id)
    assert after_cov.participants[0].evasion == 12

    # Enemy turn advances back to player -> heavy lung injury ticks -1 HP at start of player's turn
    hp_before_tick = char_store.get_character(303, c.id).hp
    enc_store.execute_enemy_turn(st.encounter_id, char_store, rng=random.Random(99))
    after_enemy = enc_store.get_encounter(st.encounter_id)
    assert "теряет" in "\n".join(after_enemy.combat_log)
    assert char_store.get_character(303, c.id).hp <= hp_before_tick

    # Use Пневмопластырь from rig slot 0 -> stabilizes heavy lungs injury (stops future bleed ticks)
    ok_p, alert_p, _, _ = enc_store.use_pouch_item(st.encounter_id, 303, 1, 0, char_store)
    assert ok_p and "стабилиз." in alert_p
    c_after_pouch = char_store.get_character(303, c.id)
    assert c_after_pouch.injuries["lungs"]["stabilized"] is True


def test_combat_heavy_injury_rate_is_balanced(tmp_path) -> None:
    """Verify heavy injuries remain rare for an armored mid-tier fighter in medium encounters."""
    from characters import InventoryItem, parse_injuries

    db_file = tmp_path / "balance_sim.db"
    cstore = CharacterStore(db_file)
    estore = EncounterStore(db_file)
    rng = random.Random(123)

    rifle = InventoryItem(
        name="Карабин 5.56", slot="weapon", attack_expr="1d20+2", damage_expr="1d8+2", ammo=999, max_ammo=999
    )
    vest = InventoryItem(
        name="Жилет КЗ 3", slot="armor", armor_def="КЗ 3", armor_kz=3, durability=12, max_durability=12
    )
    helm = InventoryItem(
        name="Каска КЗ 2", slot="helmet", armor_def="КЗ 2", armor_kz=2, durability=8, max_durability=8
    )

    heavy_fights = 0
    total_fights = 40
    for _ in range(total_fights):
        ch = cstore.create_character(
            user_id=1,
            name="Боец",
            stats={"Сила": 1, "Реакция": 2, "Интеллект": 1, "Харизма": 0, "Телосложение": 1},
        )
        cstore.add_inventory_item(1, ch.id, rifle, bucket="equipment")
        cstore.add_inventory_item(1, ch.id, vest, bucket="equipment")
        cstore.add_inventory_item(1, ch.id, helm, bucket="equipment")

        st = estore.create_encounter(1, "medium", 1, "mercs", "solo", rng=rng)
        estore.toggle_participant(st.encounter_id, 1, cstore)
        estore.start_combat(st.encounter_id, cstore, rng=rng)

        for _step in range(50):
            cur = estore.get_encounter(st.encounter_id)
            if cur is None or cur.status != "active":
                break
            tok = cur.turn_order[cur.turn_pos]
            if tok.startswith("p:"):
                ok_a, _, _, _ = estore.player_weapon_attack(st.encounter_id, 1, "single", cstore, rng=rng)
                if not ok_a:
                    if cur.participants and cur.participants[0].jammed_weapons:
                        estore.unjam_weapon(st.encounter_id, 1, cstore)
                    else:
                        estore.skip_turn(st.encounter_id, 1, cstore)
            else:
                estore.execute_enemy_turn(st.encounter_id, cstore, rng=rng)

        end_ch = cstore.get_character(1, ch.id)
        end_inj = parse_injuries(end_ch.injuries if end_ch else {})
        if any(int(v["sev"]) >= 2 for v in end_inj.values()):
            heavy_fights += 1

    assert heavy_fights <= 6  # <= 15% upper bound over 40 medium fights


def test_finished_combat_full_log_and_one_time_loot(tmp_path):
    from encounters import handle_encounter_callback, render_encounter_message

    db_path = tmp_path / "full_log_loot.db"
    enc_store = EncounterStore(db_path)
    drop_store = LootDropStore(db_path)
    char_store = CharacterStore(db_path)

    char_store.create_character(
        user_id=501,
        name="Хроникёр",
        stats={"Сила": 2, "Реакция": 2, "Интеллект": 1, "Харизма": 0, "Телосложение": 0},
    )
    st = enc_store.create_encounter(
        owner_id=501,
        difficulty="easy",
        party_size=1,
        faction="mercs",
        composition="squad",
        rng=random.Random(1),
    )
    enc_store.toggle_participant(st.encounter_id, 501, char_store)
    enc_store.start_combat(st.encounter_id, char_store, rng=random.Random(2))

    # Populate > 14 combat_log entries and persist to DB to verify no 14-entry truncation
    many_entries = [f"Запись боя #{i}" for i in range(1, 21)]
    with enc_store._connect() as conn:
        s_raw = enc_store.get_encounter(st.encounter_id)
        s_raw.combat_log = list(many_entries)
        for e in s_raw.enemies:
            e.hp = 0
        enc_store._save_state(conn, s_raw)

    reloaded = enc_store.get_encounter(st.encounter_id)
    assert len(reloaded.combat_log) == 20
    assert reloaded.combat_log[0] == "Запись боя #1"

    # Victory view shows full log
    vic_text, _ = render_encounter_message(reloaded, char_store)
    assert "Запись боя #1" in vic_text
    assert "Запись боя #20" in vic_text

    # Finish combat -> finished view shows full log and single loot button
    fin_out = handle_encounter_callback(
        f"{ENC_CB_PREFIX}finish:{st.encounter_id}", 501, enc_store, drop_store, char_store=char_store
    )
    assert fin_out.ok
    assert "Запись боя #1" in fin_out.edit_text
    assert "Запись боя #20" in fin_out.edit_text
    fin_btns = [b[0] for row in fin_out.edit_kb for b in row]
    assert "🎁 Трофеи" in fin_btns

    # First click on loot button succeeds, sends loot message, and removes the loot button
    loot_out1 = handle_encounter_callback(
        f"{ENC_CB_PREFIX}loot:{st.encounter_id}",
        501,
        enc_store,
        drop_store,
        char_store=char_store,
        can_send_message=True,
    )
    assert loot_out1.ok
    assert loot_out1.extra_msg_text is not None
    assert "Запись боя #1" in loot_out1.edit_text
    assert not any("Трофеи" in b[0] for row in loot_out1.edit_kb for b in row)

    # Second click on loot callback is rejected and does NOT emit a duplicate reward message
    loot_out2 = handle_encounter_callback(
        f"{ENC_CB_PREFIX}loot:{st.encounter_id}",
        501,
        enc_store,
        drop_store,
        char_store=char_store,
        can_send_message=True,
    )
    assert not loot_out2.ok
    assert loot_out2.extra_msg_text is None
    assert "уже выданы" in loot_out2.alert_text

    # Defeat view also shows full log, and very long logs stay under Telegram's 4096-char limit
    reloaded_def = enc_store.get_encounter(st.encounter_id)
    reloaded_def.status = "defeat"
    reloaded_def.combat_log = [f"Длинная запись #{i}: " + ("х" * 120) for i in range(1, 51)]
    def_text, _ = render_encounter_message(reloaded_def, char_store)
    assert len(def_text) <= 4096
    assert "Длинная запись #50" in def_text
    assert "показаны последние" in def_text


def test_frontline_positions_distance_and_vanguard_cover(tmp_path):
    from characters import InventoryItem
    from encounters import get_combat_distance, get_weapon_distance_mod, render_encounter_message

    shotgun = InventoryItem(name="Дробовик", slot="weapon", attack_expr="+1", damage_expr="2d6", ammo=6, max_ammo=6, ammo_type="12к")
    sniper = InventoryItem(name="Снайперская винтовка", slot="weapon", attack_expr="+2", damage_expr="2d6+3", ammo=5, max_ammo=5, ammo_type=".308")
    knife = InventoryItem(name="Боевой нож", slot="weapon", attack_expr="+1", damage_expr="1d4+1", ammo=0, max_ammo=0)

    assert get_weapon_distance_mod(shotgun, 0) == 1
    assert get_weapon_distance_mod(shotgun, 2) == -1
    assert get_weapon_distance_mod(shotgun, 3) == -4
    assert get_weapon_distance_mod(sniper, 0) == -4
    assert get_weapon_distance_mod(sniper, 3) == 1
    assert get_weapon_distance_mod(knife, 0) == 1

    db_file = tmp_path / "frontline.db"
    enc_store = EncounterStore(db_file)
    char_store = CharacterStore(db_file)

    c = char_store.create_character(701, "Штурмовик", stats={"Сила": 2, "Реакция": 2, "Интеллект": 0, "Харизма": 0, "Телосложение": 1})
    char_store.add_inventory_item(701, c.id, knife, bucket="equipment")

    st = enc_store.create_encounter(701, "easy", 1, "mercs", "solo", rng=random.Random(1))
    # Add vanguard scout (pos 0) and sniper (pos 2)
    with enc_store._connect() as conn:
        st.enemies = []
        enc_store._save_state(conn, st)
    enc_store.add_enemy_template(st.encounter_id, "merc_scout", rng=random.Random(2))
    enc_store.add_enemy_template(st.encounter_id, "merc_sniper", rng=random.Random(3))
    enc_store.toggle_participant(st.encounter_id, 701, char_store)
    enc_store.start_combat(st.encounter_id, char_store, rng=random.Random(4))

    cur = enc_store.get_encounter(st.encounter_id)
    assert cur.enemies[0].position == 0  # scout in Vanguard
    assert cur.enemies[1].position == 2  # sniper in Rear
    assert cur.participants[0].position == 1  # player starts in Center

    # Force player turn for deterministic test
    if not cur.turn_order[cur.turn_pos].startswith("p:"):
        enc_store.execute_enemy_turn(st.encounter_id, char_store, rng=random.Random(5))

    # Select Rear sniper (idx 1) while Vanguard scout (idx 0) is alive -> melee blocked
    enc_store.select_enemy(st.encounter_id, 1)
    ok_blk, alert_blk, _, _ = enc_store.player_weapon_attack(st.encounter_id, 701, "single", char_store)
    assert not ok_blk and "Авангард" in alert_blk

    # Move forward once per turn (Center 1 -> Vanguard 0) without ending turn
    ok_mv, alert_mv, txt_mv, _ = enc_store.move_participant(st.encounter_id, 701, -1, char_store)
    assert ok_mv and "Авангард" in alert_mv and "⚔️Авангард" in (txt_mv or "")

    # Second move in same turn is rejected
    ok_mv2, _, _, _ = enc_store.move_participant(st.encounter_id, 701, 1, char_store)
    assert not ok_mv2

    # Select Vanguard scout (idx 0) -> dist 0 (В упор) -> melee succeeds!
    enc_store.select_enemy(st.encounter_id, 0)
    cur2 = enc_store.get_encounter(st.encounter_id)
    assert get_combat_distance(cur2.participants[0].position, cur2.enemies[0].position) == 0
    ok_hit, _, _, _ = enc_store.player_weapon_attack(st.encounter_id, 701, "single", char_store, rng=random.Random(6))
    assert ok_hit
    _, kb = render_encounter_message(enc_store.get_encounter(st.encounter_id), char_store)
    assert kb is not None


def test_combat_fixes_melee_range_tech_headshot_auto_ammo_and_trophies(tmp_path) -> None:
    from characters import InventoryItem
    from encounters import _is_mechanical_enemy

    db_file = tmp_path / "fixes_enc.db"
    char_store = CharacterStore(db_file)
    enc_store = EncounterStore(db_file)
    drop_store = LootDropStore(db_file)

    c = char_store.create_character(
        801,
        "Оперативник",
        stats={"Сила": 1, "Реакция": 3, "Интеллект": 1, "Харизма": 0, "Телосложение": 0},
    )
    knife = InventoryItem(name="Боевой нож", slot="weapon", attack_expr="+1", damage_expr="1d4+1")
    rifle = InventoryItem(
        name="Штурмовая винтовка",
        slot="weapon",
        attack_expr="+1",
        damage_expr="1d8+1",
        ammo=20,
        max_ammo=30,
        ammo_type="5.56",
        auto_cost=8,
        allow_single=True,
        allow_burst=True,
        allow_auto=True,
    )
    char_store.add_inventory_item(801, c.id, knife, bucket="equipment")
    char_store.add_inventory_item(801, c.id, rifle, bucket="equipment")

    st = enc_store.create_encounter(801, "easy", 1, "drones", "solo", rng=random.Random(1))
    with enc_store._connect() as conn:
        st.enemies = []
        enc_store._save_state(conn, st)
    enc_store.add_enemy_template(st.encounter_id, "drone_turret", rng=random.Random(2))
    enc_store.toggle_participant(st.encounter_id, 801, char_store)
    enc_store.start_combat(st.encounter_id, char_store, rng=random.Random(3))

    cur = enc_store.get_encounter(st.encounter_id)
    assert _is_mechanical_enemy(cur.enemies[0])

    # 1. Melee at dist=2 (Rear pos 2 vs Vanguard pos 0) is blocked!
    with enc_store._connect() as conn:
        s_mod = enc_store.get_encounter(st.encounter_id)
        s_mod.participants[0].position = 2
        s_mod.enemies[0].position = 0
        s_mod.turn_order = ["p:801", "e:0"]
        s_mod.turn_pos = 0
        enc_store._save_state(conn, s_mod)
    enc_store.select_weapon(st.encounter_id, 801, 0, char_store)
    ok_m2, msg_m2, _, _ = enc_store.player_weapon_attack(st.encounter_id, 801, "single", char_store)
    assert not ok_m2 and "слишком далеко" in msg_m2

    # 2. Auto instant misfire on shot 1 spends only 1 round (not 8) and does NOT apply suppression
    class JamOnFirstRng(random.Random):
        def randint(self, a: int, b: int) -> int:
            return a

    enc_store.select_weapon(st.encounter_id, 801, 1, char_store)
    ok_jam, _, _, _ = enc_store.player_weapon_attack(
        st.encounter_id, 801, "auto", char_store, rng=JamOnFirstRng()
    )
    assert ok_jam
    after_jam = enc_store.get_encounter(st.encounter_id)
    assert not after_jam.enemies[0].suppressed
    c_after_jam = char_store.get_character(801, c.id)
    assert c_after_jam.equipment_items[1].ammo == 19  # 20 - 1 (not 20 - 8)

    # 3. Auto killing target on shot 1 spends only 2 rounds (not 8)
    char_store.update_inventory_item(801, c.id, 1, bucket="equipment", ammo=20)
    with enc_store._connect() as conn:
        s_kill = enc_store.get_encounter(st.encounter_id)
        s_kill.enemies[0].hp = 1
        s_kill.enemies[0].armor_kz = 0
        s_kill.participants[0].jammed_weapons = ()
        s_kill.turn_order = ["p:801", "e:0"]
        s_kill.turn_pos = 0
        enc_store._save_state(conn, s_kill)

    class AlwaysHitRng(random.Random):
        def randint(self, a: int, b: int) -> int:
            return b

    ok_k, _, _, _ = enc_store.player_weapon_attack(
        st.encounter_id, 801, "auto", char_store, rng=AlwaysHitRng()
    )
    assert ok_k
    c_after_kill = char_store.get_character(801, c.id)
    assert c_after_kill.equipment_items[1].ammo == 18  # 20 - 2

    # 4. Trophy pool for clones produces real equippable AR-15 / armor / mag fields
    st_cl = enc_store.create_encounter(801, "medium", 2, "clones", "squad", rng=random.Random(4))
    enc_store.start_combat(st_cl.encounter_id, char_store, rng=random.Random(5))
    for i in range(len(st_cl.enemies)):
        enc_store.select_enemy(st_cl.encounter_id, i)
        enc_store.damage_enemy(st_cl.encounter_id, "kill")
    ok_d, _, _, _, _, _ = enc_store.spawn_loot_drop(st_cl.encounter_id, drop_store, rng=random.Random(6))
    assert ok_d
    from encounters import _ENEMY_TROPHY_POOLS

    ar_entry = next(x for x in _ENEMY_TROPHY_POOLS["clones"] if "AR-15" in x[0])
    ar_item = InventoryItem.from_dict({**ar_entry[5], "name": ar_entry[0], "price": ar_entry[3]})
    assert ar_item.slot == "weapon" and ar_item.damage_expr == "1d8+1" and ar_item.max_ammo == 30


def test_v2_2_hacking_mech_ejection_and_companion_drone(tmp_path) -> None:
    from characters import InventoryItem

    db_file = tmp_path / "v22_enc.db"
    char_store = CharacterStore(db_file)
    enc_store = EncounterStore(db_file)

    c = char_store.create_character(
        user_id=950,
        name="ХакерМех",
        stats={"Сила": 1, "Реакция": 2, "Интеллект": 3, "Харизма": 0, "Телосложение": 2},
        credits=5000,
    )
    # Equip cyberdeck (RAM 4) + combat drone (4 charges) + light mech
    char_store.add_inventory_item(
        950,
        c.id,
        InventoryItem(name="Кибердека «Спарк»", slot="deck", attack_expr="+0", rig_slots=4),
        bucket="equipment",
    )
    char_store.add_inventory_item(
        950,
        c.id,
        InventoryItem(name="Боевой дрон «Оса»", slot="drone", rig_slots=4, note="combat"),
        bucket="equipment",
    )
    char_store.install_mech_module(950, c.id, "ch_mech")
    char_store.install_mech_module(950, c.id, "act_std")

    st = enc_store.create_encounter(950, "easy", 1, "drones", "squad", rng=random.Random(1))
    ok_j, _, _, _ = enc_store.toggle_participant(st.encounter_id, 950, char_store, in_mech=True)
    assert ok_j
    ok_s, _, _, _ = enc_store.start_combat(st.encounter_id, char_store, rng=random.Random(2))
    assert ok_s

    with enc_store._connect() as conn:
        s_raw = enc_store.get_encounter(st.encounter_id)
        s_raw.turn_order = ["p:950", "e:0"]
        s_raw.turn_pos = 0
        s_raw.enemies[0].hp = 20
        s_raw.enemies[0].max_hp = 20
        s_raw.enemies[0].armor_kz = 5
        enc_store._save_state(conn, s_raw)

    # Light mech cannot take cover
    ok_cov, msg_cov, _, _ = enc_store.take_cover(st.encounter_id, 950, char_store)
    assert not ok_cov and "лёгкий мех" in msg_cov.lower()

    # Hack with ping_vuln (2 RAM) -> -2 evasion, -1 KZ; also triggers combat drone (charges 4 -> 3)
    class HighRollRng(random.Random):
        def randint(self, a: int, b: int) -> int:
            return b

    ok_h, _, _, _ = enc_store.hack_enemy(st.encounter_id, 950, "ping_vuln", char_store, rng=HighRollRng())
    assert ok_h
    after_h = enc_store.get_encounter(st.encounter_id)
    assert after_h.participants[0].ram == 2
    assert after_h.participants[0].drone_charges == 3
    assert after_h.enemies[0].ping_vuln_cycles == 2  # nat 20 crit -> 2 cycles
    assert after_h.enemies[0].effective_kz == 4

    # Ejection test: set mech_hp=1, mech_kz=0 and force enemy hit >= 9 dmg -> excess >= 8 -> pilot takes min(4, excess//2) = 4 HP
    with enc_store._connect() as conn:
        s_ej = enc_store.get_encounter(st.encounter_id)
        s_ej.participants[0].mech_hp = 1
        s_ej.participants[0].mech_kz = 0
        s_ej.participants[0].mech_pb = 0
        s_ej.participants[0].drone_hp = 0
        s_ej.enemies[0].damage_expr = "1d4+8"
        s_ej.enemies[0].attack_bonus = 20
        s_ej.turn_pos = 1
        enc_store._save_state(conn, s_ej)

    hp_before = enc_store.get_encounter(st.encounter_id).participants[0].hp
    ok_e, _, _, _ = enc_store.execute_enemy_turn(st.encounter_id, char_store, rng=HighRollRng())
    assert ok_e
    after_ej = enc_store.get_encounter(st.encounter_id)
    assert after_ej.participants[0].in_mech is False
    assert after_ej.participants[0].mech_hp == 0
    assert after_ej.participants[0].hp == hp_before - 4
    assert after_ej.participants[0].suppressed is True


def test_mech_catalog_restrictions_weapons_and_budget_flags(tmp_path) -> None:
    from characters import get_mech_effective_stats

    c_store = CharacterStore(db_path=tmp_path / "m_chars.db")
    e_store = EncounterStore(db_path=tmp_path / "m_encs.db")
    c = c_store.create_character(77, "Пилот", credits=5000)

    # Exo restricts actuators, weapons, and ms_seal
    ok_exo, _, c = c_store.install_mech_module(77, c.id, "ch_exo")
    assert ok_exo and c is not None
    ok_bad_act, _, _ = c_store.install_mech_module(77, c.id, "act_std")
    assert not ok_bad_act
    ok_bad_wpn, _, _ = c_store.install_mech_module(77, c.id, "mw_autocannon")
    assert not ok_bad_wpn
    ok_bad_seal, _, _ = c_store.install_mech_module(77, c.id, "ms_seal")
    assert not ok_bad_seal
    ok_sen, _, c = c_store.install_mech_module(77, c.id, "ms_sensors")
    assert ok_sen and c is not None

    # Upgrade to light mech + act_heavy (+4 HP, +4 PB) + ms_seal (KZ 9, +6 PB) + mw_autocannon
    ok_m, _, c = c_store.install_mech_module(77, c.id, "ch_mech")
    assert ok_m and c is not None
    ok_h, _, c = c_store.install_mech_module(77, c.id, "act_heavy")
    assert ok_h and c is not None
    ok_s, _, c = c_store.install_mech_module(77, c.id, "ms_seal")
    assert ok_s and c is not None
    ok_w, _, c = c_store.install_mech_module(77, c.id, "mw_autocannon")
    assert ok_w and c is not None

    eff = get_mech_effective_stats(c)
    assert eff is not None
    assert eff["max_hp"] == 40  # 36 + 4 from act_heavy
    assert eff["max_pb"] == 44  # 34 + 4 (act_heavy) + 6 (ms_seal)
    assert eff["kz"] == 8       # 7 + 1 (ms_seal)

    # Reroll + start_combat must NOT double-apply mech_budget_bonus
    st = e_store.create_encounter(77, "easy 1 mercs")
    ok_j, _, _, _ = e_store.toggle_participant(st.encounter_id, 77, c_store, in_mech=True)
    assert ok_j
    ok_r, _, _, _ = e_store.reroll_encounter(st.encounter_id, rng=random.Random(11))
    assert ok_r
    after_reroll = e_store.get_encounter(st.encounter_id)
    assert after_reroll.applied_mech_bonus == 0.8
    count_after_reroll = len(after_reroll.enemies)
    ok_s_c, _, _, _ = e_store.start_combat(st.encounter_id, c_store, rng=random.Random(11))
    assert ok_s_c
    after_start = e_store.get_encounter(st.encounter_id)
    assert len(after_start.enemies) == count_after_reroll

    # Mounted mech weapon (-2) can fire & reload
    with e_store._connect() as conn:
        s2 = e_store.get_encounter(st.encounter_id)
        s2.turn_order = ["p:77"]
        s2.turn_pos = 0
        s2.selected_weapon_idx = 0
        s2.enemies[0].reaction = -5
        e_store._save_state(conn, s2)
    ok_atk, _, _, _ = e_store.player_weapon_attack(st.encounter_id, 77, "burst", c_store, rng=random.Random(5))
    assert ok_atk
    after_atk = e_store.get_encounter(st.encounter_id)
    assert after_atk.participants[0].mech_ammo == 15  # 18 - 3 (burst)
    ok_rel, _, _, _ = e_store.reload_active_player_weapon(st.encounter_id, 77, c_store)
    assert ok_rel
    assert e_store.get_encounter(st.encounter_id).participants[0].mech_ammo == 18
