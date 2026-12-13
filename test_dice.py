import random
import pytest

from dice import (
    DiceParseError,
    format_roll_html,
    make_d20_variant,
    parse_dice_expression,
    roll_expression,
)


def test_parse_basic_expressions():
    e1 = parse_dice_expression("1d20")
    assert e1.normalized_expr == "1d20"
    assert e1.comment == ""

    e2 = parse_dice_expression("d100")
    assert e2.normalized_expr == "1d100"

    e3 = parse_dice_expression("1d20+5")
    assert e3.normalized_expr == "1d20+5"

    e4 = parse_dice_expression("2d6 - 1")
    assert e4.normalized_expr == "2d6-1"

    e5 = parse_dice_expression("1к20+3")
    assert e5.normalized_expr == "1d20+3"


def test_parse_with_comments():
    e1 = parse_dice_expression("1d20+5 Атака мечом")
    assert e1.normalized_expr == "1d20+5"
    assert e1.comment == "Атака мечом"

    e2 = parse_dice_expression("1d20 + 2 2й удар + бонус")
    assert e2.normalized_expr == "1d20+2"
    assert e2.comment == "2й удар + бонус"

    e3 = parse_dice_expression("1d100 Проверка удачи <тест>")
    assert e3.normalized_expr == "1d100"
    assert e3.comment == "Проверка удачи <тест>"


def test_parse_complex_and_keep_drop():
    e = parse_dice_expression("4d6kh3 + 1d4 - 2 Характеристика")
    assert e.normalized_expr == "4d6kh3+1d4-2"
    assert e.comment == "Характеристика"

    e2 = parse_dice_expression("2d20kl1 Помеха")
    assert e2.normalized_expr == "2d20kl1"
    assert e2.comment == "Помеха"


def test_parse_errors_and_limits():
    for bad in ["", "   ", "привет", "5+3", "0d20", "1d0", "101d6", "1d10001", "2d6kh2", "2d6kh5"]:
        with pytest.raises(DiceParseError):
            parse_dice_expression(bad)


def test_roll_deterministic_rng():
    rng = random.Random(42)
    res = roll_expression("1d20+5 Атака", rng=rng)
    assert 6 <= res.total <= 25
    html_out = format_roll_html(res)
    assert "<b>1d20+5</b>" in html_out
    assert "<i>Атака</i>" in html_out
    assert f"Итог: <b>{res.total}</b>" in html_out


def test_roll_keep_highest_and_lowest():
    # Use a fixed RNG and verify kept vs dropped logic
    class FakeRNG(random.Random):
        def __init__(self, seq):
            super().__init__()
            self._seq = iter(seq)

        def randint(self, a, b):
            return next(self._seq)

    res_kh = roll_expression("2d20kh1+5", rng=FakeRNG([4, 18]))
    assert res_kh.total == 23
    html_kh = format_roll_html(res_kh)
    assert "<b>18</b>" in html_kh
    assert "<s>4</s>" in html_kh

    res_kl = roll_expression("2d20kl1+5", rng=FakeRNG([4, 18]))
    assert res_kl.total == 9

    res_dl = roll_expression("4d6dl1", rng=FakeRNG([2, 6, 3, 5]))
    assert res_dl.total == 14


def test_d20_crit_and_fumble():
    class FakeRNG(random.Random):
        def __init__(self, val):
            super().__init__()
            self._val = val

        def randint(self, a, b):
            return self._val

    crit = roll_expression("1d20+3", rng=FakeRNG(20))
    assert crit.is_d20_crit is True
    assert crit.is_d20_fumble is False
    assert "Крит!" in format_roll_html(crit)

    fumble = roll_expression("1d20+3", rng=FakeRNG(1))
    assert fumble.is_d20_crit is False
    assert fumble.is_d20_fumble is True
    assert "Провал!" in format_roll_html(fumble)


def test_make_d20_variant():
    parsed = parse_dice_expression("1d20+5 Удар")
    adv = make_d20_variant(parsed, advantage=True)
    dis = make_d20_variant(parsed, advantage=False)
    assert adv is not None and adv.normalized_expr == "2d20kh1+5"
    assert dis is not None and dis.normalized_expr == "2d20kl1+5"
    assert adv.comment == "Удар"

    not_d20 = parse_dice_expression("1d100")
    assert make_d20_variant(not_d20, advantage=True) is None


def test_html_escaping_in_comment():
    res = roll_expression("1d20 <script>alert(1)</script>")
    html_out = format_roll_html(res)
    assert "<script>" not in html_out
    assert "&lt;script&gt;alert(1)&lt;/script&gt;" in html_out
