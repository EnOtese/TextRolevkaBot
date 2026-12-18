import random
import pytest

from loot import (
    CATEGORIES,
    CATALOG_CB_PREFIX,
    CATALOG_ECONOMY_KEY,
    CATALOG_WEAPONS_KEY,
    CURRENCY_NAME,
    RARITY_PRICE_RANGE,
    LootError,
    Rarity,
    format_categories_help_html,
    format_loot_html,
    get_rarity_weights,
    parse_loot_query,
    render_catalog_view,
    resolve_category,
    roll_loot,
)


def test_all_categories_have_all_rarity_tiers():
    assert len(CATEGORIES) == 13
    for cat in CATEGORIES:
        present = {item.rarity for item in cat.items}
        for tier in Rarity:
            assert tier in present, f"Category {cat.key} is missing tier {tier}"


def test_food_placement_logic():
    food_cats = {"магазин", "бункер", "офис", "транспорт", "наёмник", "военный", "стройка"}
    no_food_cats = {"мехи", "техника", "гараж", "лаборатория"}

    for cat in CATEGORIES:
        has_food = any("еда" in item.tags for item in cat.items)
        if cat.key in food_cats:
            assert has_food, f"Expected food items in {cat.key}"
        if cat.key in no_food_cats:
            assert not has_food, f"Did not expect food items in {cat.key}"


def test_aliases_and_resolution():
    assert resolve_category("стройка").key == "стройка"
    assert resolve_category("СТРОИТЕЛЬНЫЙ").key == "стройка"
    assert resolve_category("наемник").key == "наёмник"
    assert resolve_category("труп").key == "наёмник"
    assert resolve_category("мех").key == "мехи"
    assert resolve_category("кейс").key == "военный"
    assert resolve_category("несуществует") is None


def test_roll_loot_uses_1d6_count_by_default():
    rng = random.Random(123)
    counts = set()
    for _ in range(100):
        res = roll_loot("стройка", rng=rng)
        assert res.count_roll is not None
        assert 1 <= res.count_roll <= 6
        assert len(res.items) == res.count_roll
        counts.add(res.count_roll)
    assert counts == {1, 2, 3, 4, 5, 6}


def test_rarity_distribution_and_modifier():
    rng = random.Random(42)
    base_counts = {r: 0 for r in Rarity}
    for _ in range(3000):
        res = roll_loot("техника", count=1, modifier=0, rng=rng)
        base_counts[res.items[0].rarity] += 1

    assert base_counts[Rarity.JUNK] > base_counts[Rarity.COMMON]
    assert base_counts[Rarity.COMMON] > base_counts[Rarity.RARE]
    assert base_counts[Rarity.RARE] > base_counts[Rarity.EPIC]
    assert base_counts[Rarity.EPIC] > base_counts[Rarity.LEGENDARY]

    # Positive modifier should reduce junk and increase rare+
    boosted_counts = {r: 0 for r in Rarity}
    for _ in range(3000):
        res = roll_loot("техника", count=1, modifier=20, rng=rng)
        boosted_counts[res.items[0].rarity] += 1

    assert boosted_counts[Rarity.JUNK] < base_counts[Rarity.JUNK]
    base_high = base_counts[Rarity.RARE] + base_counts[Rarity.EPIC] + base_counts[Rarity.LEGENDARY]
    boosted_high = boosted_counts[Rarity.RARE] + boosted_counts[Rarity.EPIC] + boosted_counts[Rarity.LEGENDARY]
    assert boosted_high > base_high

    # Weights sum stays 1000 regardless of modifier
    for mod in (-20, -5, 0, 5, 30):
        assert pytest.approx(sum(get_rarity_weights(mod).values())) == 1000.0


def test_parse_loot_query():
    q1 = parse_loot_query("стройка")
    assert (q1.category_key, q1.count_sides, q1.count_bonus, q1.modifier, q1.comment) == ("стройка", 6, 0, 0, "")

    q2 = parse_loot_query("мехи +5")
    assert (q2.category_key, q2.count_sides, q2.count_bonus, q2.modifier, q2.comment) == ("мехи", 6, 0, 5, "")

    q3 = parse_loot_query("наёмник -3 Осмотр трупа")
    assert (q3.category_key, q3.count_sides, q3.count_bonus, q3.modifier, q3.comment) == ("наёмник", 6, 0, -3, "Осмотр трупа")

    q4 = parse_loot_query("магазин 1d8+2 +5 Обыск кассы")
    assert (q4.category_key, q4.count_sides, q4.count_bonus, q4.modifier, q4.comment) == ("магазин", 8, 2, 5, "Обыск кассы")

    q5 = parse_loot_query("стройка +4 1к12+1 Бытовка")
    assert (q5.category_key, q5.count_sides, q5.count_bonus, q5.modifier, q5.comment) == ("стройка", 12, 1, 4, "Бытовка")

    for bad in ("", "неизвестно", "стройка +99", "стройка 1d20", "стройка 2d6", "стройка 1d8+11"):
        with pytest.raises(LootError):
            parse_loot_query(bad)


def test_roll_loot_custom_dice_and_guaranteed_bonus():
    rng = random.Random(99)
    for _ in range(50):
        res = roll_loot("стройка", count_sides=4, count_bonus=2, rng=rng)
        assert res.count_roll is not None
        assert 1 <= res.count_roll <= 4
        assert len(res.items) == res.count_roll + 2

    res_html = format_loot_html(roll_loot("мехи", count_sides=12, count_bonus=3, modifier=5, rng=rng))
    assert "Количество (1d12+3):" in res_html
    assert "Модификатор: <b>+5</b>" in res_html


def test_format_loot_html_escapes_comment():
    rng = random.Random(7)
    res = roll_loot("стройка", modifier=5, count=2, comment="<script>x</script>", rng=rng)
    out = format_loot_html(res)
    assert "&lt;script&gt;x&lt;/script&gt;" in out
    assert "<script>" not in out
    assert "Модификатор: <b>+5</b>" in out
    assert "Количество: <b>2</b>" in out


def test_format_categories_help_html():
    help_html = format_categories_help_html()
    for cat in CATEGORIES:
        assert cat.key in help_html


def test_all_item_prices_within_balanced_tier_ranges():
    for cat in CATEGORIES:
        for item in cat.items:
            min_p, max_p = RARITY_PRICE_RANGE[item.rarity]
            assert min_p <= item.price <= max_p, (
                f"{cat.key} / {item.name} price {item.price} outside {item.rarity} range {min_p}..{max_p}"
            )


def test_loot_html_shows_item_and_total_price():
    res = roll_loot("стройка", count=2, rng=random.Random(10))
    expected_total = sum(i.price for i in res.items)
    out = format_loot_html(res)
    assert CURRENCY_NAME in out
    assert f"Общая стоимость находки: {expected_total} {CURRENCY_NAME}" in out


def test_catalog_views_and_telegram_message_length():
    econ_text, econ_rows = render_catalog_view(None)
    assert "Экономика и редкость предметов" in econ_text
    bottom_cbs = [cb for _, cb in econ_rows[-1]]
    assert f"{CATALOG_CB_PREFIX}{CATALOG_ECONOMY_KEY}" in bottom_cbs
    assert f"{CATALOG_CB_PREFIX}{CATALOG_WEAPONS_KEY}" in bottom_cbs

    wpn_text, _ = render_catalog_view(CATALOG_WEAPONS_KEY)
    assert "Стандартизированный баланс оружия" in wpn_text
    for kind in ("пистолет", "штурмовая винтовка", "пулемёт", "снайперская винтовка", "дробовик"):
        assert kind in wpn_text.lower()
    assert len(wpn_text) < 4096

    for cat in CATEGORIES:
        text, rows = render_catalog_view(cat.key)
        assert cat.title in text
        assert "<blockquote expandable>" in text
        assert len(text) < 4096, f"Catalog text for {cat.key} exceeds Telegram 4096 char limit"
        flat_cbs = [cb for row in rows for _, cb in row]
        assert f"{CATALOG_CB_PREFIX}{cat.key}" in flat_cbs


def test_trans_matter_static_chance_and_highest_price():
    max_other_price = max(
        item.price
        for cat in CATEGORIES
        for item in cat.items
        if item.rarity != Rarity.TRANS_MATTER
    )

    for cat in CATEGORIES:
        tm_items = [i for i in cat.items if i.rarity == Rarity.TRANS_MATTER]
        assert len(tm_items) == 1
        assert tm_items[0].name == "Единица транс-материи"
        assert tm_items[0].price > max_other_price

    for mod in (-20, -10, 0, 10, 30):
        weights = get_rarity_weights(mod)
        assert weights[Rarity.TRANS_MATTER] == pytest.approx(0.1)
        assert sum(weights.values()) == pytest.approx(1000.0)

    econ_text, _ = render_catalog_view(None)
    assert "🟣" in econ_text
    assert "0.01%" in econ_text


def test_loot_items_preserve_combat_fields():
    from characters import InventoryItem
    from loot import LootRollResult, loot_items_to_dicts, resolve_category

    cat = resolve_category("наёмник")
    assert cat is not None
    pistol = next(it for it in cat.items if "пистолет" in it.name.lower())
    vest = next(it for it in cat.items if "бронежилет" in it.name.lower())
    res = LootRollResult(category=cat, count_roll=2, modifier=0, items=(pistol, vest))
    dicts = loot_items_to_dicts(res)
    inv_pistol = InventoryItem.from_dict({**dicts[0], "qty": 1})
    inv_vest = InventoryItem.from_dict({**dicts[1], "qty": 1})
    assert inv_pistol.slot == "weapon" and inv_pistol.damage_expr == "1d6+1" and inv_pistol.ammo == 6
    assert inv_vest.slot == "armor" and inv_vest.armor_kz == 4 and inv_vest.durability == 9
