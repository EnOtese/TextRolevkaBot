from pathlib import Path

from bot_mobile import PRESET_DICE, build_inline_results, handle_callback_query, handle_message, load_token


class DummyAPI:
    def __init__(self):
        self.calls = []

    def call(self, method, payload=None):
        self.calls.append((method, payload))
        return {}


def test_build_inline_results_presets():
    res = build_inline_results("", bot_username="EnoteRolevbot")
    assert len(res) == len(PRESET_DICE) + 2
    assert all(item["type"] == "article" for item in res)
    assert res[0]["input_message_content"]["parse_mode"] == "HTML"
    titles = [item["title"] for item in res]
    assert any("Все команды" in t for t in titles)
    assert any("Лут: лут <категория>" in t for t in titles)
    assert not any("Экономика" in t for t in titles)
    assert not any("Лут: стройка" in t for t in titles)


def test_build_inline_results_d20_variants():
    res = build_inline_results("1d20+5 Атака")
    assert len(res) == 3
    assert "1d20+5" in res[0]["title"]
    assert "преимуществом" in res[1]["title"]
    assert "помехой" in res[2]["title"]


def test_build_inline_results_error():
    res = build_inline_results("неверно")
    assert len(res) == 1
    assert "Неверная формула" in res[0]["title"]


def test_handle_message_roll_and_help():
    api = DummyAPI()
    handle_message(api, {"chat": {"id": 123}, "text": "/start"}, "dice_bot")
    assert len(api.calls) == 1
    assert api.calls[0][0] == "sendMessage"
    assert "@dice_bot" in api.calls[0][1]["text"]

    handle_message(api, {"chat": {"id": 123}, "text": "/roll 1d20+2"}, "dice_bot")
    assert len(api.calls) == 2
    assert "1d20+2" in api.calls[1][1]["text"]

    handle_message(api, {"chat": {"id": 123}, "text": "/loot стройка +5"}, "dice_bot")
    assert len(api.calls) == 3
    assert "Лут:" in api.calls[2][1]["text"]

    handle_message(api, {"chat": {"id": 123}, "text": "/items"}, "dice_bot")
    assert len(api.calls) == 4
    assert "reply_markup" in api.calls[3][1]

    handle_callback_query(
        api,
        {"id": "cb1", "data": "cat:стройка", "message": {"chat": {"id": 123}, "message_id": 77}},
    )
    assert api.calls[4][0] == "editMessageText"
    assert "Строительный ящик" in api.calls[4][1]["text"]
    assert api.calls[5][0] == "answerCallbackQuery"

    handle_callback_query(
        api,
        {"id": "cb2", "data": "cat:мехи", "inline_message_id": "INL_123"},
    )
    assert api.calls[6][0] == "editMessageText"
    assert api.calls[6][1]["inline_message_id"] == "INL_123"
    assert "обломки меха" in api.calls[6][1]["text"]


def test_inline_catalog_help_and_slash_commands():
    for q in ("catalog", "/catalog", "items", "/items", "каталог"):
        res = build_inline_results(q)
        assert len(res) == 1
        assert "reply_markup" in res[0]
        assert "Экономика" in res[0]["input_message_content"]["message_text"]

    cat_specific = build_inline_results("/catalog стройка")
    assert "Строительный ящик" in cat_specific[0]["input_message_content"]["message_text"]

    help_res = build_inline_results("/help", bot_username="EnoteRolevbot")
    assert len(help_res) == 1
    assert "@EnoteRolevbot" in help_res[0]["input_message_content"]["message_text"]

    roll_res = build_inline_results("/roll 1d20+5")
    assert len(roll_res) == 3
    assert "1d20+5" in roll_res[0]["title"]


def test_build_inline_results_loot():
    categories = build_inline_results("лут")
    assert len(categories) == 13
    specific = build_inline_results("лут мехи 1d8+2 +5 Осмотр")
    assert len(specific) == 1
    assert "мехи [1d8+2] (+5)" in specific[0]["title"]


def test_single_file_mobile_bundle():
    import TextRolevkaBot_mobile as single

    dice_res = single.build_inline_results("1d20+5")
    assert len(dice_res) == 3
    loot_res = single.build_inline_results("лут стройка 1d4+1 +3")
    assert len(loot_res) == 1
    assert "стройка [1d4+1] (+3)" in loot_res[0]["title"]


def test_load_token_from_env_file(tmp_path: Path, monkeypatch):
    monkeypatch.delenv("BOT_TOKEN", raising=False)
    env_file = tmp_path / ".env"
    env_file.write_text('BOT_TOKEN="123:ABC"\n', encoding="utf-8")
    assert load_token(env_file) == "123:ABC"



def test_me_subcommand_inline_and_chat(tmp_path) -> None:
    from bot_mobile import build_inline_results
    from characters import CharacterStore, InventoryItem
    from loot import classify_inline_query

    assert classify_inline_query("/me stash") == ("inv_stash", "")
    assert classify_inline_query("me equipment") == ("inv_equipment", "")
    assert classify_inline_query("/me backpack Рей") == ("inv_backpack", "Рей")
    assert classify_inline_query("/me схрон") == ("inv_stash", "")
    assert classify_inline_query("/me Рей") == ("char", "Рей")

    store = CharacterStore(db_path=tmp_path / "me.db")
    c = store.create_character(77, "Рей")
    store.add_inventory_item(77, c.id, InventoryItem(name="Аптечка"), bucket="backpack")
    store.add_inventory_item(77, c.id, InventoryItem(name="Карабин", slot="weapon"), bucket="equipment")
    store.add_inventory_item(77, c.id, InventoryItem(name="Металлолом", tags=("металл",)), bucket="stash")

    res_stash = build_inline_results("/me stash", user_id=77, store=store)
    assert len(res_stash) == 1
    assert "Схрон" in res_stash[0]["title"]
    assert "Металлолом" in res_stash[0]["input_message_content"]["message_text"]

    res_equip = build_inline_results("/me equipment", user_id=77, store=store)
    assert "Снаряжение" in res_equip[0]["title"]
    assert "Карабин" in res_equip[0]["input_message_content"]["message_text"]

    res_bp = build_inline_results("/me backpack", user_id=77, store=store)
    assert "Рюкзак" in res_bp[0]["title"]
    assert "Аптечка" in res_bp[0]["input_message_content"]["message_text"]
