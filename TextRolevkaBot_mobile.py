"""TextRolevkaBot — автономный однофайловый бот для запуска с телефона.
Не требует установки библиотек (только стандартный Python 3.10+).
"""

from __future__ import annotations

# === [1/6] DICE ENGINE ===
import html
import random
import re
from dataclasses import dataclass

MAX_DICE_PER_TERM = 100
MAX_SIDES = 10000
MAX_TERMS = 20

_RNG = random.SystemRandom()

# Matches a dice term: [count]d<sides>[kh|kl|dh|dl<N>] (supports Latin 'd' and Cyrillic 'к')
_DICE_TERM_RE = re.compile(
    r"^(?P<count>\d*)[dDкК](?P<sides>\d+)(?:(?P<mod>kh|kl|dh|dl)(?P<mod_n>\d+))?(?=$|\s|[+-])"
)
# Matches a constant integer modifier
_CONST_TERM_RE = re.compile(r"^(?P<value>\d+)(?=$|\s|[+-])")
_OP_RE = re.compile(r"^\s*(?P<op>[+-])\s*")


class DiceParseError(ValueError):
    """Raised when a dice expression cannot be parsed or violates limits."""


@dataclass(frozen=True)
class DiceTerm:
    sign: int
    count: int
    sides: int
    keep_mode: str | None = None  # 'kh', 'kl', 'dh', 'dl', or None
    keep_count: int | None = None

    def normalized(self) -> str:
        base = f"{self.count}d{self.sides}"
        if self.keep_mode and self.keep_count is not None:
            base += f"{self.keep_mode}{self.keep_count}"
        return base


@dataclass(frozen=True)
class ConstTerm:
    sign: int
    value: int


Term = DiceTerm | ConstTerm


@dataclass(frozen=True)
class ParsedExpression:
    terms: tuple[Term, ...]
    comment: str
    normalized_expr: str


@dataclass(frozen=True)
class RolledDiceTerm:
    term: DiceTerm
    rolls: tuple[int, ...]
    kept_indices: frozenset[int]
    subtotal: int  # unsigned sum of kept dice


@dataclass(frozen=True)
class RollResult:
    expression: ParsedExpression
    rolled_terms: tuple[RolledDiceTerm | ConstTerm, ...]
    total: int
    is_d20_crit: bool = False
    is_d20_fumble: bool = False


def _parse_single_term(text: str, pos: int, sign: int) -> tuple[Term, int] | None:
    sub = text[pos:]
    m_dice = _DICE_TERM_RE.match(sub)
    if m_dice:
        count_str = m_dice.group("count")
        count = int(count_str) if count_str else 1
        sides = int(m_dice.group("sides"))
        mod = m_dice.group("mod")
        mod_n_str = m_dice.group("mod_n")
        mod_n = int(mod_n_str) if mod_n_str is not None else None

        if count < 1 or count > MAX_DICE_PER_TERM:
            raise DiceParseError(f"Количество кубиков должно быть от 1 до {MAX_DICE_PER_TERM}.")
        if sides < 1 or sides > MAX_SIDES:
            raise DiceParseError(f"Количество граней должно быть от 1 до {MAX_SIDES}.")
        if mod is not None and mod_n is not None:
            if mod_n < 1 or mod_n >= count:
                raise DiceParseError(
                    f"Модификатор {mod}{mod_n} некорректен для {count} кубиков."
                )

        return (
            DiceTerm(
                sign=sign,
                count=count,
                sides=sides,
                keep_mode=mod.lower() if mod else None,
                keep_count=mod_n,
            ),
            pos + m_dice.end(),
        )

    m_const = _CONST_TERM_RE.match(sub)
    if m_const:
        value = int(m_const.group("value"))
        return ConstTerm(sign=sign, value=value), pos + m_const.end()

    return None


def _build_normalized(terms: list[Term]) -> str:
    parts: list[str] = []
    for idx, term in enumerate(terms):
        body = term.normalized() if isinstance(term, DiceTerm) else str(term.value)
        if idx == 0:
            parts.append(f"-{body}" if term.sign < 0 else body)
        else:
            op = "-" if term.sign < 0 else "+"
            parts.append(f"{op}{body}")
    return "".join(parts)


def parse_dice_expression(raw: str) -> ParsedExpression:
    """Parse a dice expression like '1d20+5 Атака мечом' into structured terms."""
    text = raw.strip()
    if not text:
        raise DiceParseError("Пустой запрос.")

    pos = 0
    first_sign = 1
    if text[0] in "+-":
        first_sign = -1 if text[0] == "-" else 1
        pos = 1
        while pos < len(text) and text[pos].isspace():
            pos += 1

    first = _parse_single_term(text, pos, first_sign)
    if first is None:
        raise DiceParseError("Не найдена формула броска (например: 1d20+5).")

    terms: list[Term] = [first[0]]
    pos = first[1]

    while pos < len(text):
        m_op = _OP_RE.match(text[pos:])
        if not m_op:
            break
        op_sign = -1 if m_op.group("op") == "-" else 1
        next_pos = pos + m_op.end()
        parsed = _parse_single_term(text, next_pos, op_sign)
        if parsed is None:
            # The '+' or '-' belongs to the trailing comment, not the formula.
            break
        terms.append(parsed[0])
        pos = parsed[1]
        if len(terms) > MAX_TERMS:
            raise DiceParseError(f"Слишком много слагаемых (максимум {MAX_TERMS}).")

    if not any(isinstance(t, DiceTerm) for t in terms):
        raise DiceParseError("В формуле должен быть хотя бы один кубик (например: 1d20).")

    comment = text[pos:].strip()
    normalized = _build_normalized(terms)
    return ParsedExpression(terms=tuple(terms), comment=comment, normalized_expr=normalized)


def _select_kept_indices(rolls: list[int], keep_mode: str | None, keep_count: int | None) -> frozenset[int]:
    if keep_mode is None or keep_count is None:
        return frozenset(range(len(rolls)))

    # Sort indices by roll value ascending
    sorted_indices = sorted(range(len(rolls)), key=lambda i: rolls[i])
    if keep_mode == "kh":
        return frozenset(sorted_indices[-keep_count:])
    if keep_mode == "kl":
        return frozenset(sorted_indices[:keep_count])
    if keep_mode == "dh":
        return frozenset(sorted_indices[:-keep_count])
    if keep_mode == "dl":
        return frozenset(sorted_indices[keep_count:])
    return frozenset(range(len(rolls)))


def roll_expression(expr: ParsedExpression | str, rng: random.Random | None = None) -> RollResult:
    """Roll a parsed expression or raw dice string."""
    parsed = parse_dice_expression(expr) if isinstance(expr, str) else expr
    generator = rng if rng is not None else _RNG

    rolled_terms: list[RolledDiceTerm | ConstTerm] = []
    total = 0

    for term in parsed.terms:
        if isinstance(term, ConstTerm):
            rolled_terms.append(term)
            total += term.sign * term.value
        else:
            rolls = [generator.randint(1, term.sides) for _ in range(term.count)]
            kept = _select_kept_indices(rolls, term.keep_mode, term.keep_count)
            subtotal = sum(rolls[i] for i in kept)
            rolled_terms.append(
                RolledDiceTerm(
                    term=term,
                    rolls=tuple(rolls),
                    kept_indices=kept,
                    subtotal=subtotal,
                )
            )
            total += term.sign * subtotal

    is_d20_crit = False
    is_d20_fumble = False
    dice_terms = [r for r in rolled_terms if isinstance(r, RolledDiceTerm)]
    if len(dice_terms) == 1 and dice_terms[0].term.sides == 20 and len(dice_terms[0].kept_indices) == 1:
        kept_idx = next(iter(dice_terms[0].kept_indices))
        d20_val = dice_terms[0].rolls[kept_idx]
        is_d20_crit = d20_val == 20
        is_d20_fumble = d20_val == 1

    return RollResult(
        expression=parsed,
        rolled_terms=tuple(rolled_terms),
        total=total,
        is_d20_crit=is_d20_crit,
        is_d20_fumble=is_d20_fumble,
    )


def make_d20_variant(parsed: ParsedExpression, advantage: bool) -> ParsedExpression | None:
    """If expression has a single plain 1d20 term, return an advantage (2d20kh1) or disadvantage (2d20kl1) variant."""
    dice_indices = [i for i, t in enumerate(parsed.terms) if isinstance(t, DiceTerm)]
    if len(dice_indices) != 1:
        return None
    idx = dice_indices[0]
    term = parsed.terms[idx]
    assert isinstance(term, DiceTerm)
    if term.count != 1 or term.sides != 20 or term.keep_mode is not None:
        return None

    new_term = DiceTerm(
        sign=term.sign,
        count=2,
        sides=20,
        keep_mode="kh" if advantage else "kl",
        keep_count=1,
    )
    new_terms = list(parsed.terms)
    new_terms[idx] = new_term
    return ParsedExpression(
        terms=tuple(new_terms),
        comment=parsed.comment,
        normalized_expr=_build_normalized(new_terms),
    )


def format_roll_html(result: RollResult, label: str | None = None) -> str:
    """Format a RollResult as clean Telegram HTML."""
    expr = result.expression
    header = f"🎲 <b>{html.escape(expr.normalized_expr)}</b>"
    if label:
        header += f" ({html.escape(label)})"
    if expr.comment:
        header += f" — <i>{html.escape(expr.comment)}</i>"

    breakdown_parts: list[str] = []
    for idx, item in enumerate(result.rolled_terms):
        sign = item.term.sign if isinstance(item, RolledDiceTerm) else item.sign
        if idx == 0:
            prefix = "-" if sign < 0 else ""
        else:
            prefix = " - " if sign < 0 else " + "

        if isinstance(item, ConstTerm):
            breakdown_parts.append(f"{prefix}{item.value}")
        else:
            dice_strs: list[str] = []
            has_dropped = len(item.kept_indices) < len(item.rolls)
            for i, val in enumerate(item.rolls):
                if i in item.kept_indices:
                    dice_strs.append(f"<b>{val}</b>" if has_dropped else str(val))
                else:
                    dice_strs.append(f"<s>{val}</s>")
            breakdown_parts.append(f"{prefix}[{', '.join(dice_strs)}]")

    breakdown = "".join(breakdown_parts)
    total_line = f"Итог: <b>{result.total}</b>"
    if result.is_d20_crit:
        total_line += " 🎯 <b>Крит!</b>"
    elif result.is_d20_fumble:
        total_line += " 💀 <b>Провал!</b>"

    return f"{header}\nБроски: {breakdown}\n{total_line}"

# === [2/6] LOOT ENGINE ===
"""Loot generation engine for TTRPG (modern setting + salvageable future tech)."""

import html
import random
import re
from dataclasses import dataclass
from enum import Enum

_RNG = random.SystemRandom()

MIN_MODIFIER = -20
MAX_MODIFIER = 30
MIN_COUNT = 1
MAX_COUNT = 22
DEFAULT_COUNT_SIDES = 6
MIN_COUNT_SIDES = 2
MAX_COUNT_SIDES = 12
MAX_COUNT_BONUS = 10


class Rarity(str, Enum):
    JUNK = "junk"
    COMMON = "common"
    RARE = "rare"
    EPIC = "epic"
    LEGENDARY = "legendary"
    TRANS_MATTER = "trans_matter"


CURRENCY_NAME = "кр."

RARITY_META: dict[Rarity, tuple[str, str]] = {
    Rarity.JUNK: ("🪨", "Мусор"),
    Rarity.COMMON: ("🔧", "Обычное"),
    Rarity.RARE: ("🔹", "Редкое"),
    Rarity.EPIC: ("💎", "Ценное"),
    Rarity.LEGENDARY: ("⚡", "Реликт будущего"),
    Rarity.TRANS_MATTER: ("🟣", "Транс-материя"),
}

RARITY_PRICE_RANGE: dict[Rarity, tuple[int, int]] = {
    Rarity.JUNK: (1, 10),
    Rarity.COMMON: (12, 50),
    Rarity.RARE: (70, 200),
    Rarity.EPIC: (250, 650),
    Rarity.LEGENDARY: (900, 2000),
    Rarity.TRANS_MATTER: (5000, 10000),
}

# Base weights sum to 1000.0 (59.99%, 26%, 10%, 3.3%, 0.7%, 0.01%)
BASE_RARITY_WEIGHTS: dict[Rarity, float] = {
    Rarity.JUNK: 599.9,
    Rarity.COMMON: 260.0,
    Rarity.RARE: 100.0,
    Rarity.EPIC: 33.0,
    Rarity.LEGENDARY: 7.0,
    Rarity.TRANS_MATTER: 0.1,
}

# How shifted probability mass is distributed across non-junk tiers
_UPGRADE_SHARE: dict[Rarity, float] = {
    Rarity.COMMON: 0.45,
    Rarity.RARE: 0.35,
    Rarity.EPIC: 0.15,
    Rarity.LEGENDARY: 0.05,
}

_MOD_TOKEN_RE = re.compile(r"^[+-]\d+$")
_COUNT_DICE_RE = re.compile(
    r"^(?P<count>\d*)[dDкК](?P<sides>\d+)(?:\+(?P<bonus>\d+))?$"
)


class LootError(ValueError):
    """Raised when a loot query or category is invalid."""


@dataclass(frozen=True)
class LootItem:
    name: str
    rarity: Rarity
    condition: str
    price: int
    tags: tuple[str, ...]
    item_data: tuple[tuple[str, object], ...] = ()


@dataclass(frozen=True)
class LootCategory:
    key: str
    icon: str
    title: str
    aliases: tuple[str, ...]
    description: str
    items: tuple[LootItem, ...]


@dataclass(frozen=True)
class ParsedLootQuery:
    category_key: str
    count_sides: int = DEFAULT_COUNT_SIDES
    count_bonus: int = 0
    modifier: int = 0
    comment: str = ""


@dataclass(frozen=True)
class LootRollResult:
    category: LootCategory
    count_roll: int | None  # die roll (1..count_sides) if count was rolled automatically
    modifier: int
    items: tuple[LootItem, ...]
    count_sides: int = DEFAULT_COUNT_SIDES
    count_bonus: int = 0
    comment: str = ""


def _i(name: str, rarity: Rarity, condition: str, price: int, *tags: str) -> LootItem:
    return LootItem(name=name, rarity=rarity, condition=condition, price=price, tags=tags)


def _eq(
    name: str,
    rarity: Rarity,
    condition: str,
    price: int,
    tags: tuple[str, ...],
    **item_fields: object,
) -> LootItem:
    return LootItem(
        name=name,
        rarity=rarity,
        condition=condition,
        price=price,
        tags=tags,
        item_data=tuple(item_fields.items()),
    )


CATEGORIES: tuple[LootCategory, ...] = (
    LootCategory(
        key="стройка",
        icon="🧱",
        title="Строительный ящик / стройплощадка",
        aliases=("строй", "строительный", "стройка", "инструменты", "construction"),
        description="Стройматериалы, крепёж, инструмент и редкие узлы под крафт",
        items=(
            _i("Горсть ржавых гвоздей", Rarity.JUNK, "Хлам", 2, "металл", "крепёж"),
            _i("Гнутые саморезы (5 шт.)", Rarity.JUNK, "Хлам", 3, "металл", "крепёж"),
            _i("Кусок мокрого гипсокартона", Rarity.JUNK, "Хлам", 1, "стройматериал"),
            _i("Обломок красного кирпича", Rarity.JUNK, "Хлам", 2, "камень"),
            _i("Пустое пластиковое ведро", Rarity.JUNK, "Хлам", 4, "пластик", "тара"),
            _i("Обрывок сигнальной ленты", Rarity.JUNK, "Хлам", 1, "пластик"),
            _i("Сломанная деревянная линейка", Rarity.JUNK, "Хлам", 2, "дерево"),
            _i("Помятый ланчбокс с засохшим бутербродом", Rarity.JUNK, "Хлам", 3, "пластик", "мусор_еда"),
            _i("Начатая пачка дешёвого печенья в бытовке", Rarity.COMMON, "Целое", 14, "еда"),
            _i("Стальная арматура (1 м)", Rarity.COMMON, "Б/у", 25, "металл", "каркас"),
            _i("Моток медной проволоки", Rarity.COMMON, "Целое", 35, "медь", "проводка"),
            _i("Рулон армированного скотча", Rarity.COMMON, "Целое", 22, "крепёж", "изоляция"),
            _i("Упаковка дюбелей и анкеров", Rarity.COMMON, "Целое", 20, "металл", "крепёж"),
            _i("Сварочные электроды (пачка)", Rarity.COMMON, "Целое", 38, "металл", "сварка"),
            _i("Лист фанеры", Rarity.COMMON, "Б/у", 24, "дерево", "обшивка"),
            _i("Мешок сухой цементной смеси", Rarity.COMMON, "Целое", 30, "стройматериал", "камень"),
            _i("Строительный степлер со скобами", Rarity.COMMON, "Б/у", 32, "инструмент", "крепёж"),
            _i("Строительный уровень", Rarity.COMMON, "Целое", 28, "инструмент"),
            _i("Аккумуляторный перфоратор (разряжен)", Rarity.RARE, "Б/у", 130, "инструмент", "двигатель", "металл"),
            _i("Угловая шлифмашина (болгарка)", Rarity.RARE, "Целое", 145, "инструмент", "двигатель"),
            _i("Композитная строительная плита", Rarity.RARE, "Целое", 110, "композит", "броня"),
            _i("Промышленный полиуретановый герметик", Rarity.RARE, "Целое", 85, "химия", "герметик"),
            _i("Набор алмазных дисков и свёрл", Rarity.RARE, "Целое", 120, "инструмент", "сверхтвёрдый_сплав"),
            _i("Сломанный лазерный нивелир будущего", Rarity.EPIC, "Сломан — под разбор", 360, "оптика", "микрочип", "лазер"),
            _i("Повреждённый грави-домкрат", Rarity.EPIC, "Сломан — под разбор", 520, "электромагнит", "титан", "энергоузел"),
            _i("Слиток технического серебряного припоя", Rarity.EPIC, "Целое", 420, "серебро", "драгоценность", "электроника"),
            _i("Сгоревший плазменный резак строительного дрона", Rarity.LEGENDARY, "Не рабочий — под разбор", 1350, "плазма", "энергоядро", "редкий_сплав"),
        ),
    ),
    LootCategory(
        key="военный",
        icon="🔫",
        title="Военный оружейный кейс",
        aliases=("военный", "оружие", "кейс", "армия", "military"),
        description="Боеприпасы, обвесы, броня и редкая военная электроника",
        items=(
            _i("Горсть стреляных латунных гильз", Rarity.JUNK, "Хлам", 5, "латунь", "металл"),
            _i("Рваный оружейный ремень", Rarity.JUNK, "Хлам", 3, "ткань", "ремень"),
            _i("Погнутый пустой магазин", Rarity.JUNK, "Хлам", 4, "металл", "пружина"),
            _i("Пустой подсумок", Rarity.JUNK, "Б/у", 6, "ткань"),
            _i("Просроченный армейский сухпаёк", Rarity.JUNK, "Хлам", 2, "тара"),
            _i("Целый армейский сухпаёк (ИРП)", Rarity.COMMON, "Целое", 40, "еда", "вода", "огонь"),
            _eq(
                "Тактический жгут-турникет",
                Rarity.COMMON,
                "Целое",
                35,
                ("медицина", "резина"),
                slot="medkit",
                note="+2 HP | Стаб. тяжёлую травму",
            ),
            _i("Моток паракорда (10 м)", Rarity.COMMON, "Целое", 20, "верёвка", "крепёж"),
            _i("Флакон оружейного масла", Rarity.COMMON, "Целое", 25, "химия", "смазка"),
            _i("Сигнальная дымовая шашка", Rarity.COMMON, "Целое", 30, "пиротехника", "химия"),
            _eq(
                "Магазин с патронами (неполный)",
                Rarity.COMMON,
                "Целое",
                45,
                ("боеприпас", "порох", "латунь"),
                slot="mag",
                ammo=12,
                max_ammo=30,
                ammo_type="5.56",
            ),
            _i("Кевларовая бронепластина (класс III)", Rarity.RARE, "Целое", 165, "кевлар", "броня"),
            _i("Коллиматорный прицел", Rarity.RARE, "Целое", 150, "оптика", "электроника"),
            _i("Глушитель (потёртый)", Rarity.RARE, "Б/у", 135, "металл", "оружейный_узел"),
            _i("Тактический подствольный фонарь", Rarity.RARE, "Целое", 90, "оптика", "аккумулятор"),
            _i("Защищённая армейская рация", Rarity.RARE, "Б/у", 125, "электроника", "связь"),
            _i("Треснувший шлем с тепловизором", Rarity.EPIC, "Сломан — под разбор", 480, "оптика", "сенсор", "кевлар"),
            _i("Разряженный конденсатор гаусс-карабина", Rarity.EPIC, "Сломан — под разбор", 540, "энергоядро", "сверхпроводник"),
            _i("Золотой офицерский перстень с гравировкой", Rarity.EPIC, "Целое", 450, "золото", "драгоценность"),
            _i("Коллиматорный прицел (штурмовая винтовка)", Rarity.EPIC, "Целое", 380, "обвес", "оптика", "оружейный_узел"),
            _i("Модульное цевьё (штурмовая винтовка)", Rarity.EPIC, "Целое", 340, "обвес", "металл", "пластик", "оружейный_узел"),
            _i("Подствольный гранатомёт (штурмовая винтовка)", Rarity.EPIC, "Целое", 590, "обвес", "титан", "оружейный_узел"),
            _i("Охлаждаемый ствол (ручной пулемёт)", Rarity.EPIC, "Целое", 520, "обвес", "сталь", "теплоотвод", "оружейный_узел"),
            _i("Тяжёлый дульный тормоз (ручной пулемёт)", Rarity.EPIC, "Целое", 420, "обвес", "сталь", "оружейный_узел"),
            _i("Сгоревший блок наведения орбитального целеуказателя", Rarity.LEGENDARY, "Не рабочий — под разбор", 1500, "микрочип", "оптика", "редкий_сплав"),
        ),
    ),
    LootCategory(
        key="гараж",
        icon="🔧",
        title="Гараж / автосервис",
        aliases=("гараж", "сервис", "автосервис", "garage"),
        description="Автозапчасти, инструмент, ГСМ и детали ховер-техники",
        items=(
            _i("Промасленная ветошь", Rarity.JUNK, "Хлам", 1, "ткань"),
            _i("Старая свеча зажигания с нагаром", Rarity.JUNK, "Хлам", 3, "металл", "керамика"),
            _i("Рваная велосипедная камера", Rarity.JUNK, "Хлам", 2, "резина"),
            _i("Пустая канистра из-под тосола", Rarity.JUNK, "Хлам", 4, "пластик", "тара"),
            _i("Сломанный домкрат", Rarity.JUNK, "Хлам", 7, "металл", "шестерня"),
            _i("Набор гаечных ключей", Rarity.COMMON, "Б/у", 34, "инструмент", "металл"),
            _i("Бутыль машинного масла (1 л)", Rarity.COMMON, "Целое", 28, "смазка", "топливо"),
            _i("Хомуты и патрубки", Rarity.COMMON, "Целое", 18, "металл", "резина", "крепёж"),
            _i("Автомобильный аккумулятор (полуживой)", Rarity.COMMON, "Б/у", 42, "свинец", "кислота", "аккумулятор"),
            _i("Стальной трос с крюком", Rarity.COMMON, "Целое", 30, "металл", "трос"),
            _i("Пневмогайковёрт", Rarity.RARE, "Целое", 140, "инструмент", "пневматика"),
            _i("Набор подшипников и цепей", Rarity.RARE, "Целое", 95, "металл", "механика"),
            _i("Сварочный инвертор (рабочий)", Rarity.RARE, "Б/у", 185, "инструмент", "сварка", "трансформатор"),
            _i("Канистра высокооктанового бензина (10 л)", Rarity.RARE, "Целое", 110, "топливо", "химия"),
            _i("Повреждённый репульсорный статор ховербайка", Rarity.EPIC, "Сломан — под разбор", 500, "магнит", "титан", "энергоузел"),
            _i("Серебряный портсигар механика", Rarity.EPIC, "Целое", 310, "серебро", "драгоценность"),
            _i("Дульный компенсатор (пистолет)", Rarity.EPIC, "Целое", 310, "обвес", "сталь", "оружейный_узел"),
            _i("Дульный тормоз-компенсатор (револьвер)", Rarity.EPIC, "Целое", 350, "обвес", "сталь", "оружейный_узел"),
            _i("Вентилируемое цевьё (дробовик)", Rarity.EPIC, "Целое", 330, "обвес", "металл", "оружейный_узел"),
            _i("Утяжелённый противовес рукояти (боевой нож)", Rarity.EPIC, "Целое", 280, "обвес", "сталь", "металл"),
            _i("Усиленная гарда (боевой нож)", Rarity.EPIC, "Целое", 270, "обвес", "сталь", "титан"),
            _i("Нерабочий компактный ионный турбонагнетатель", Rarity.LEGENDARY, "Не рабочий — под разбор", 1400, "сверхпроводник", "турбина", "редкий_сплав"),
        ),
    ),
    LootCategory(
        key="транспорт",
        icon="🚗",
        title="Брошенный транспорт",
        aliases=("транспорт", "машина", "авто", "багажник", "бардачок", "car"),
        description="Находки в салоне, бардачке и багажнике",
        items=(
            _i("Смятый дорожный атлас", Rarity.JUNK, "Хлам", 2, "бумага"),
            _i("Пустая бутылка из-под воды", Rarity.JUNK, "Хлам", 2, "пластик", "тара"),
            _i("Сломанный освежитель воздуха", Rarity.JUNK, "Хлам", 1, "пластик"),
            _i("Сгоревший прикуриватель", Rarity.JUNK, "Хлам", 4, "металл", "проводка"),
            _i("Розовый вибратор (забытый в бардачке)", Rarity.JUNK, "Б/у", 8, "пластик", "вибромотор", "шутка"),
            _i("Пачка жвачки и мятных леденцов", Rarity.COMMON, "Целое", 12, "еда"),
            _i("Бутылка энергетика в подстаканнике", Rarity.COMMON, "Целое", 18, "еда", "вода"),
            _i("Светоотражающий жилет", Rarity.COMMON, "Целое", 16, "ткань", "снаряжение"),
            _i("Знак аварийной остановки + трос", Rarity.COMMON, "Целое", 26, "пластик", "трос"),
            _eq(
                "Автомобильная аптечка (базовая)",
                Rarity.COMMON,
                "Целое",
                35,
                ("медицина",),
                slot="medkit",
                note="+4 HP | Стаб. тяжёлую травму",
            ),
            _i("Светодиодный фонарь в прикуриватель", Rarity.COMMON, "Целое", 22, "оптика", "проводка"),
            _i("Набор предохранителей и изолента", Rarity.COMMON, "Целое", 18, "электроника", "крепёж"),
            _i("Портативный пуско-зарядник (PowerBank для авто)", Rarity.RARE, "Целое", 130, "аккумулятор", "электроника"),
            _i("GPS-навигатор с картами региона", Rarity.RARE, "Б/у", 115, "электроника", "связь"),
            _eq(
                "Сапёрная лопатка из багажника",
                Rarity.RARE,
                "Целое",
                80,
                ("инструмент", "металл"),
                slot="weapon",
                attack_expr="0",
                damage_expr="1d6+1",
            ),
            _i("Золотая цепочка в щели сиденья", Rarity.EPIC, "Целое", 390, "золото", "драгоценность"),
            _i("Битый модуль бортового ИИ-автопилота", Rarity.EPIC, "Сломан — под разбор", 470, "микрочип", "память", "золото"),
            _i("Сгоревший голографический проектор приборной панели", Rarity.LEGENDARY, "Не рабочий — под разбор", 1150, "микрооптика", "кристалл", "редкий_сплав"),
        ),
    ),
    LootCategory(
        key="мехи",
        icon="🤖",
        title="Ангар / обломки меха",
        aliases=("мехи", "мех", "робот", "ангар", "mech"),
        description="Тяжёлая броня, титановый крепёж, гидравлика и приводы будущего",
        items=(
            _i("Оплавленный кусок обшивки", Rarity.JUNK, "Хлам", 5, "металл"),
            _i("Лопнувший гидравлический шланг", Rarity.JUNK, "Хлам", 4, "резина", "металл"),
            _i("Раскрошенный изолятор", Rarity.JUNK, "Хлам", 3, "керамика"),
            _i("Горелый силовой жгут (2 м)", Rarity.JUNK, "Хлам", 8, "медь", "проводка"),
            _i("Титановый болт крепления сервопривода", Rarity.COMMON, "Целое", 36, "титан", "крепёж"),
            _i("Баллон технической гидравлической жидкости", Rarity.COMMON, "Целое", 32, "химия", "смазка"),
            _i("Усиленный силовой кабель (целый)", Rarity.COMMON, "Целое", 40, "медь", "проводка"),
            _i("Ремонтная бронезаплатка из карбида", Rarity.COMMON, "Целое", 48, "композит", "броня"),
            _i("Исправный сервопривод манипулятора", Rarity.RARE, "Б/у", 175, "двигатель", "механика", "титан"),
            _i("Внешний сенсорный модуль камеры", Rarity.RARE, "Целое", 140, "оптика", "сенсор"),
            _i("Бронеплита лёгкого меха (снята с корпуса)", Rarity.RARE, "Б/у", 190, "титан", "композит", "броня"),
            _i("Повреждённый гиростабилизатор балансировки", Rarity.EPIC, "Сломан — под разбор", 520, "магнит", "микрочип", "титан"),
            _i("Разряженная термоядерная буферная батарея", Rarity.EPIC, "Сломан — под разбор", 600, "энергоядро", "редкий_сплав"),
            _i("Оплавленный рельсотронный ствол (фрагмент)", Rarity.EPIC, "Сломан — под разбор", 580, "сверхпроводник", "вольфрам"),
            _i("Нерабочий световой привод маневрового сопла", Rarity.LEGENDARY, "Не рабочий — под разбор", 1800, "фотоника", "сверхпроводник", "энергоядро"),
        ),
    ),
    LootCategory(
        key="наёмник",
        icon="🥷",
        title="Труп наёмника / мародёра",
        aliases=("наёмник", "наемник", "труп", "мародёр", "мародер", "merc"),
        description="Трофейная снаряга, медикаменты, нажива и вырванные импланты",
        items=(
            _i("Пустая пачка сигарет и зажигалка без газа", Rarity.JUNK, "Хлам", 2, "пластик"),
            _i("Порванный тактический жетон (нечитаемый)", Rarity.JUNK, "Хлам", 3, "металл"),
            _i("Простреленная фляга", Rarity.JUNK, "Хлам", 4, "алюминий"),
            _i("Пустой блистер обезболивающего", Rarity.JUNK, "Хлам", 1, "пластик"),
            _i("Затрёпанный журнал «для взрослых»", Rarity.JUNK, "Хлам", 6, "бумага", "шутка"),
            _eq(
                "Разгрузочный жилет (поношенный)",
                Rarity.COMMON,
                "Б/у",
                38,
                ("ткань", "снаряжение"),
                slot="clothing",
                armor_def="2 подсумка",
                rig_slots=2,
                rig_items=(None, None),
            ),
            _i("Упаковка протеиновых батончиков (3 шт.)", Rarity.COMMON, "Целое", 24, "еда"),
            _i("Самогон «Первач»", Rarity.COMMON, "Целое", 25, "еда", "спирт"),
            _i("Перцовка «Сталкер»", Rarity.COMMON, "Целое", 50, "еда", "спирт", "медицина"),
            _i("Пачка презервативов «на удачу»", Rarity.COMMON, "Целое", 15, "резина", "шутка"),
            _eq(
                "Индивидуальный перевязочный пакет",
                Rarity.COMMON,
                "Целое",
                30,
                ("медицина",),
                slot="medkit",
                note="+4 HP | Стаб. тяжёлую травму",
            ),
            _i("Горсть патронов разного калибра", Rarity.COMMON, "Целое", 36, "боеприпас", "порох"),
            _i("Фонарик налобный + батарейки", Rarity.COMMON, "Целое", 28, "оптика", "аккумулятор"),
            _eq(
                "Складной боевой нож",
                Rarity.COMMON,
                "Б/у",
                42,
                ("оружие", "металл"),
                slot="weapon",
                attack_expr="+1",
                damage_expr="1d4+1",
            ),
            _eq(
                "Исправный пистолет / ПП с полупустым магазином",
                Rarity.RARE,
                "Б/у",
                180,
                ("оружие", "оружейный_узел"),
                slot="weapon",
                attack_expr="+1",
                damage_expr="1d6+1",
                ammo=6,
                max_ammo=12,
                ammo_type="9x19",
                allow_single=True,
                allow_burst=False,
                allow_auto=False,
            ),
            _eq(
                "Бронежилет скрытого ношения",
                Rarity.RARE,
                "Б/у",
                170,
                ("кевлар", "броня"),
                slot="armor",
                armor_def="КЗ 4",
                armor_kz=4,
                durability=9,
                max_durability=12,
            ),
            _eq(
                "Стимулятор-инъектор (рабочий)",
                Rarity.RARE,
                "Целое",
                130,
                ("медицина", "стимулятор"),
                slot="stim",
                note="+4 HP, +2 к след. атаке и стаб. шока",
            ),
            _i("Таблетки «Искра»", Rarity.RARE, "Целое", 90, "еда", "химия", "стимулятор"),
            _i("Защищённый ПДА / планшет (заблокирован)", Rarity.RARE, "Б/у", 115, "электроника", "память"),
            _i("Треснувший кибернетический глаз (вырванный имплант)", Rarity.EPIC, "Сломан — под разбор", 550, "оптика", "нейрочип", "титан"),
            _i("Кожаный мешочек с золотыми коронками и кольцами", Rarity.EPIC, "Целое", 460, "золото", "драгоценность"),
            _i("Капсулы «Нейро-Фокус»", Rarity.EPIC, "Целое", 260, "еда", "химия", "стимулятор"),
            _i("Мини-коллиматорный прицел (пистолет)", Rarity.EPIC, "Целое", 360, "обвес", "оптика", "оружейный_узел"),
            _i("Глушитель (ПБС) (пистолет)", Rarity.EPIC, "Целое", 410, "обвес", "металл", "оружейный_узел"),
            _i("Дульный тормоз-компенсатор (штурмовая винтовка)", Rarity.EPIC, "Целое", 390, "обвес", "сталь", "оружейный_узел"),
            _i("Усиленные тяжёлые сошки (ручной пулемёт)", Rarity.EPIC, "Целое", 440, "обвес", "сталь", "оружейный_узел"),
            _i("Серрейторная заточка обуха (боевой нож)", Rarity.EPIC, "Целое", 290, "обвес", "сталь"),
            _i("Повреждённый персональный энергощит (поясной)", Rarity.LEGENDARY, "Не рабочий — под разбор", 1650, "энергоядро", "генератор_поля", "редкий_сплав"),
        ),
    ),
    LootCategory(
        key="техника",
        icon="⚙️",
        title="Технический шкаф / серверная",
        aliases=("техника", "серверная", "мастерская", "электроника", "tech"),
        description="Платы, медь, контроллеры и сгоревшие модули будущего",
        items=(
            _i("Сгоревшие предохранители", Rarity.JUNK, "Хлам", 2, "стекло", "металл"),
            _i("Пучок спутанных патч-кордов", Rarity.JUNK, "Хлам", 5, "медь", "проводка"),
            _i("Заклинивший кулер", Rarity.JUNK, "Хлам", 4, "пластик", "медь"),
            _i("Пустая катушка от припоя", Rarity.JUNK, "Хлам", 2, "пластик"),
            _i("Медный радиатор охлаждения", Rarity.COMMON, "Целое", 35, "медь", "теплоотвод"),
            _i("Литий-ионная ячейка 18650", Rarity.COMMON, "Б/у", 25, "аккумулятор"),
            _i("Шприц термопасты и набор отвёрток", Rarity.COMMON, "Целое", 28, "инструмент", "химия"),
            _i("Текстолитовая плата с реле", Rarity.COMMON, "Целое", 30, "электроника", "проводка"),
            _i("Цифровой мультиметр", Rarity.COMMON, "Целое", 45, "инструмент", "электроника"),
            _i("Промышленный ПЛК-контроллер", Rarity.RARE, "Целое", 150, "электроника", "микрочип"),
            _i("Оптоволоконный трансивер", Rarity.RARE, "Целое", 110, "оптика", "связь"),
            _i("Мощный DC-DC преобразователь", Rarity.RARE, "Целое", 125, "электроника", "энергоузел"),
            _i("Сгоревший квантовый сопроцессор", Rarity.EPIC, "Сломан — под разбор", 560, "золото", "кристалл", "микрочип"),
            _i("Платиновая контактная группа", Rarity.EPIC, "Целое", 490, "платина", "драгоценность", "электроника"),
            _i("Лазерный целеуказатель (ЛЦУ) (пистолет)", Rarity.EPIC, "Целое", 370, "обвес", "оптика", "электроника", "оружейный_узел"),
            _i("Тактический фонарь с ЛЦУ (дробовик)", Rarity.EPIC, "Целое", 390, "обвес", "оптика", "электроника", "оружейный_узел"),
            _i("Короткий оптический прицел (револьвер)", Rarity.EPIC, "Целое", 420, "обвес", "оптика", "оружейный_узел"),
            _i("Улучшенная переменная оптика (снайперская винтовка)", Rarity.EPIC, "Целое", 610, "обвес", "оптика", "оружейный_узел"),
            _i("Голографический прицел (ручной пулемёт)", Rarity.EPIC, "Целое", 460, "обвес", "оптика", "электроника", "оружейный_узел"),
            _i("Нерабочий световой двигатель малого орбитального зонда", Rarity.LEGENDARY, "Не рабочий — под разбор", 1900, "фотоника", "сверхпроводник", "магнит", "энергоядро"),
        ),
    ),
    LootCategory(
        key="медицина",
        icon="💊",
        title="Медпункт / полевая аптечка",
        aliases=("медицина", "мед", "медпункт", "аптечка", "med"),
        description="Медикаменты, хирургия и редкая биотехника",
        items=(
            _i("Использованный шприц без иглы", Rarity.JUNK, "Хлам", 1, "пластик"),
            _i("Рваная окровавленная марля", Rarity.JUNK, "Хлам", 1, "ткань"),
            _i("Треснувшая стеклянная ампула", Rarity.JUNK, "Хлам", 2, "стекло"),
            _i("Пустой пластиковый контейнер для анализов", Rarity.JUNK, "Хлам", 3, "пластик", "тара"),
            _i("Стерильный бинт (2 рулона)", Rarity.COMMON, "Целое", 20, "медицина", "ткань"),
            _i("Флакон антисептика / медспирта", Rarity.COMMON, "Целое", 26, "медицина", "химия", "топливо"),
            _i("Упаковка сильного обезболивающего", Rarity.COMMON, "Целое", 35, "медицина", "химия"),
            _i("Медицинский пластырь и скальпель", Rarity.COMMON, "Целое", 28, "медицина", "инструмент"),
            _eq(
                "Шина / Фиксатор",
                Rarity.COMMON,
                "Целое",
                50,
                ("медицина", "ткань", "пластик"),
                slot="medkit",
                note="+2 HP | Лечение травм рук и ног",
            ),
            _eq(
                "Офтальмо-гель / Нейро-спрей",
                Rarity.RARE,
                "Целое",
                75,
                ("медицина", "химия"),
                slot="medkit",
                note="+2 HP | Лечение травм головы и глаз",
            ),
            _eq(
                "Пневмопластырь",
                Rarity.RARE,
                "Целое",
                85,
                ("медицина", "химия", "ткань"),
                slot="medkit",
                note="+3 HP | Лечение травм торса и лёгких",
            ),
            _eq(
                "Полевой хирургический набор",
                Rarity.RARE,
                "Целое",
                145,
                ("медицина", "инструмент", "сталь"),
                slot="medkit",
                note="+4 HP | Лечит тяжёлые травмы",
            ),
            _eq(
                "Автоинъектор адреналина",
                Rarity.RARE,
                "Целое",
                130,
                ("медицина", "стимулятор"),
                slot="stim",
                note="+4 HP, +2 к след. атаке и стаб. шока",
            ),
            _eq(
                "Гемостатическая губка (остановка кровотечения)",
                Rarity.RARE,
                "Целое",
                110,
                ("медицина",),
                slot="medkit",
                note="+4 HP | Стаб. тяжёлую травму",
            ),
            _eq(
                "Портативный пульсоксиметр",
                Rarity.RARE,
                "Целое",
                95,
                ("медицина", "электроника"),
                slot="medkit",
                note="+3 HP | Лечение травм торса и лёгких",
            ),
            _i("Разряженный биогель-картридж будущего", Rarity.EPIC, "Сломан — под разбор", 410, "биополимер", "микрочип"),
            _i("Сломанный ручной диагностический сканер", Rarity.EPIC, "Сломан — под разбор", 480, "сенсор", "оптика", "аккумулятор"),
            _i("Деактивированный стазис-контейнер для органов", Rarity.LEGENDARY, "Не рабочий — под разбор", 1550, "криоузел", "энергоядро", "титан"),
        ),
    ),
    LootCategory(
        key="офис",
        icon="💼",
        title="Жилое / офис / личные вещи",
        aliases=("офис", "жилое", "квартира", "дом", "office"),
        description="Личные вещи, перекус, наличные, украшения и неловкие находки",
        items=(
            _i("Мятые кассовые чеки", Rarity.JUNK, "Хлам", 1, "бумага"),
            _i("Высохшая шариковая ручка и скрепки", Rarity.JUNK, "Хлам", 2, "пластик", "металл"),
            _i("Сломанные очки в пластиковой оправе", Rarity.JUNK, "Хлам", 3, "пластик", "стекло"),
            _i("Пустой кожаный кошелёк", Rarity.JUNK, "Хлам", 5, "кожа"),
            _i("Разряженный вибратор из прикроватной тумбочки", Rarity.JUNK, "Б/у", 8, "силикон", "вибромотор", "шутка"),
            _i("Наручники с розовым мехом (игрушечные)", Rarity.JUNK, "Б/у", 9, "металл", "ткань", "шутка"),
            _i("Газовая зажигалка", Rarity.COMMON, "Целое", 15, "топливо", "инструмент"),
            _i("Пачка растворимого кофе и сахара", Rarity.COMMON, "Целое", 22, "еда"),
            _i("Банка шоколадной пасты", Rarity.COMMON, "Целое", 24, "еда"),
            _i("Сухарики и пачка орешков", Rarity.COMMON, "Целое", 16, "еда"),
            _i("Сигара «Командор»", Rarity.COMMON, "Целое", 45, "еда", "химия"),
            _i("Упаковка батареек АА", Rarity.COMMON, "Целое", 20, "аккумулятор"),
            _i("Флешка (16 ГБ)", Rarity.COMMON, "Целое", 25, "электроника", "память"),
            _i("Мелкие наличные купюры", Rarity.COMMON, "Целое", 35, "деньги"),
            _i("Швейцарский мультитул", Rarity.RARE, "Целое", 145, "инструмент", "металл"),
            _i("Пачка крупных купюр", Rarity.RARE, "Целое", 190, "деньги"),
            _i("Внешний аккумулятор (PowerBank 20000 мАч)", Rarity.RARE, "Целое", 130, "аккумулятор", "электроника"),
            _i("Ингалятор «Лёгкий бриз»", Rarity.RARE, "Целое", 140, "еда", "химия", "стимулятор"),
            _i("Золотые наручные часы", Rarity.EPIC, "Целое", 510, "золото", "драгоценность", "механика"),
            _i("Серебряная цепочка с кулоном", Rarity.EPIC, "Целое", 380, "серебро", "драгоценность"),
            _i("Облегчённый ударно-спусковой механизм (пистолет)", Rarity.EPIC, "Целое", 350, "обвес", "механика", "оружейный_узел"),
            _i("Анатомическая прорезиненная рукоять (револьвер)", Rarity.EPIC, "Целое", 300, "обвес", "резина", "оружейный_узел"),
            _i("Облегчённый курок и УСМ (револьвер)", Rarity.EPIC, "Целое", 360, "обвес", "механика", "оружейный_узел"),
            _i("Титановое напыление клинка (боевой нож)", Rarity.EPIC, "Целое", 340, "обвес", "титан", "сталь"),
            _i("Углепластиковая рукоять (боевой нож)", Rarity.EPIC, "Целое", 290, "обвес", "композит", "пластик"),
            _i("Треснувший голографический проектор личного секретаря", Rarity.LEGENDARY, "Не рабочий — под разбор", 1100, "микрооптика", "кристалл", "память"),
        ),
    ),
    LootCategory(
        key="склад",
        icon="📦",
        title="Заброшенный склад / контейнер",
        aliases=("склад", "контейнер", "свалка", "warehouse"),
        description="Тара, металл, трубы, брезент и потерянные грузы",
        items=(
            _i("Щепки от деревянного поддона", Rarity.JUNK, "Хлам", 2, "дерево"),
            _i("Обрывки стрейч-плёнки", Rarity.JUNK, "Хлам", 1, "пластик"),
            _i("Ржавая консервная банка", Rarity.JUNK, "Хлам", 2, "металл"),
            _i("Картонная коробка (размокшая)", Rarity.JUNK, "Хлам", 1, "бумага"),
            _i("Стальная цепь (2 м)", Rarity.COMMON, "Б/у", 30, "металл", "крепёж"),
            _i("Пластиковая тара с крышкой", Rarity.COMMON, "Целое", 20, "пластик", "тара"),
            _i("Металлическая труба (1.5 м)", Rarity.COMMON, "Б/у", 28, "металл", "каркас"),
            _i("Рулон брезента", Rarity.COMMON, "Целое", 35, "ткань", "укрытие"),
            _i("Гидравлическая рокла (на колёса и металл)", Rarity.RARE, "Б/у", 120, "металл", "подшипник"),
            _i("Запечатанный ящик с промтоварами (фонари, скотч, ножи)", Rarity.RARE, "Целое", 145, "инструмент", "крепёж"),
            _i("Слиток технического алюминия / меди", Rarity.EPIC, "Целое", 320, "медь", "металл"),
            _i("Контейнер с антикварным фарфором и серебром", Rarity.EPIC, "Целое", 430, "серебро", "драгоценность"),
            _i("Усиленный ствол (дробовик)", Rarity.EPIC, "Целое", 430, "обвес", "сталь", "оружейный_узел"),
            _i("Телескопический приклад (штурмовая винтовка)", Rarity.EPIC, "Целое", 370, "обвес", "пластик", "металл", "оружейный_узел"),
            _i("Складной упорный приклад (ручной пулемёт)", Rarity.EPIC, "Целое", 410, "обвес", "сталь", "оружейный_узел"),
            _i("Утяжелённый матчевый ствол (снайперская винтовка)", Rarity.EPIC, "Целое", 580, "обвес", "титан", "сталь", "оружейный_узел"),
            _i("Регулируемый приклад (снайперская винтовка)", Rarity.EPIC, "Целое", 450, "обвес", "композит", "оружейный_узел"),
            _i("Разбитый транспортный стазис-ящик корпорации", Rarity.LEGENDARY, "Не рабочий — под разбор", 1450, "криоузел", "титан", "энергоядро"),
        ),
    ),
    LootCategory(
        key="лаборатория",
        icon="🧪",
        title="Заброшенная лаборатория / НИИ",
        aliases=("лаборатория", "лаба", "нии", "lab"),
        description="Химреактивы, химзащита, оптика и экспериментальные узлы",
        items=(
            _i("Осколки лабораторной колбы", Rarity.JUNK, "Хлам", 2, "стекло"),
            _i("Порванные латексные перчатки", Rarity.JUNK, "Хлам", 1, "резина"),
            _i("Испорченный журнал наблюдений", Rarity.JUNK, "Хлам", 3, "бумага"),
            _i("Флакон дистиллированной воды", Rarity.COMMON, "Целое", 18, "химия", "тара"),
            _i("Банка с химическим реактивом (селитра/кислота)", Rarity.COMMON, "Целое", 38, "химия", "порох"),
            _i("Лабораторный штатив и зажимы", Rarity.COMMON, "Целое", 26, "металл", "крепёж"),
            _eq(
                "Костюм химзащиты (целый)",
                Rarity.RARE,
                "Целое",
                160,
                ("защита", "ткань", "резина"),
                slot="armor",
                armor_def="КЗ 2",
                armor_kz=2,
                durability=8,
                max_durability=8,
            ),
            _i("Портативный дозиметр / газоанализатор", Rarity.RARE, "Б/у", 140, "электроника", "сенсор"),
            _i("Микроскоп с прецизионными линзами", Rarity.RARE, "Целое", 130, "оптика", "механика"),
            _i("Образец искусственного монокристалла", Rarity.EPIC, "Целое", 490, "кристалл", "оптика", "лазер"),
            _i("Сгоревший настольный молекулярный принтер", Rarity.EPIC, "Сломан — под разбор", 580, "микрочип", "сервопривод", "платина"),
            _i("Нестабильная микроячейка антиматерии (разряженная)", Rarity.LEGENDARY, "Не рабочая — под разбор", 1950, "энергоядро", "магнит", "редкий_сплав"),
        ),
    ),
    LootCategory(
        key="бункер",
        icon="🛡️",
        title="Убежище / бункер выживших",
        aliases=("бункер", "убежище", "bunker"),
        description="Запасы еды и воды, фильтры, противогазы и припрятанные ценности",
        items=(
            _i("Пустые консервные банки", Rarity.JUNK, "Хлам", 2, "металл"),
            _i("Огарок свечи", Rarity.JUNK, "Хлам", 2, "воск"),
            _i("Пробитый фильтр противогаза", Rarity.JUNK, "Хлам", 4, "уголь", "металл"),
            _i("Банка тушёнки (срок годности в норме)", Rarity.COMMON, "Целое", 32, "еда"),
            _i("Консервированная фасоль и сгущёнка", Rarity.COMMON, "Целое", 28, "еда"),
            _i("Пакет гречки и сублимированный суп", Rarity.COMMON, "Целое", 26, "еда"),
            _i("Пятилитровая канистра питьевой воды", Rarity.COMMON, "Целое", 25, "вода", "тара"),
            _i("Травяная настойка на спирту", Rarity.COMMON, "Целое", 40, "еда", "спирт", "медицина"),
            _i("Новый угольный фильтр для противогаза", Rarity.COMMON, "Целое", 42, "фильтр", "защита"),
            _i("Ручной динамо-фонарь", Rarity.COMMON, "Целое", 34, "оптика", "генератор"),
            _i("Моток колючей проволоки", Rarity.COMMON, "Целое", 30, "металл", "укрепление"),
            _eq(
                "Противогаз в сумке",
                Rarity.RARE,
                "Целое",
                135,
                ("защита", "резина"),
                slot="helmet",
                armor_def="КЗ 1",
                armor_kz=1,
                durability=6,
                max_durability=6,
            ),
            _i("Портативная солнечная панель (складная)", Rarity.RARE, "Б/у", 165, "энергия", "электроника"),
            _i("Настойка «Бодряк»", Rarity.RARE, "Целое", 95, "еда", "спирт", "медицина"),
            _i("Сейфовая шкатулка с ювелирными украшениями", Rarity.EPIC, "Целое", 520, "золото", "драгоценность"),
            _i("Старый автономный очиститель воды", Rarity.EPIC, "Сломан — под разбор", 400, "фильтр", "насос", "титан"),
            _i("Дульное сужение (Чок) (дробовик)", Rarity.EPIC, "Целое", 340, "обвес", "сталь", "оружейный_узел"),
            _i("Демпферный приклад (дробовик)", Rarity.EPIC, "Целое", 380, "обвес", "резина", "пластик", "оружейный_узел"),
            _i("Усиленный удлинённый ствол (револьвер)", Rarity.EPIC, "Целое", 440, "обвес", "сталь", "оружейный_узел"),
            _i("Складные сошки (снайперская винтовка)", Rarity.EPIC, "Целое", 420, "обвес", "сталь", "оружейный_узел"),
            _i("Тактический глушитель (снайперская винтовка)", Rarity.EPIC, "Целое", 560, "обвес", "титан", "оружейный_узел"),
            _i("Законсервированный модуль нейросети-переводчика", Rarity.LEGENDARY, "Не рабочий — под разбор", 1300, "микрочип", "память", "редкий_сплав"),
        ),
    ),
    LootCategory(
        key="магазин",
        icon="🛒",
        title="Разграбленный магазин / супермаркет",
        aliases=("магазин", "супермаркет", "продукт", "продукты", "shop", "store"),
        description="Основной источник еды, воды, бытовых мелочей и внезапных находок",
        items=(
            _i("Смятые пластиковые пакеты", Rarity.JUNK, "Хлам", 1, "пластик"),
            _i("Пустая стеклянная бутылка", Rarity.JUNK, "Хлам", 2, "стекло"),
            _i("Сломанная пластиковая корзинка", Rarity.JUNK, "Хлам", 3, "пластик"),
            _i("Просроченный йогурт (вздувшийся)", Rarity.JUNK, "Хлам", 1, "пластик"),
            _i("Смазка с клубничным вкусом", Rarity.JUNK, "Целое", 9, "химия", "шутка"),
            _i("Упаковка лапши / сухих галет", Rarity.COMMON, "Целое", 15, "еда"),
            _i("Бутылка питьевой воды (1.5 л)", Rarity.COMMON, "Целое", 14, "вода"),
            _i("Консервы: шпроты и паштет", Rarity.COMMON, "Целое", 24, "еда"),
            _i("Пачка чипсов и газировка", Rarity.COMMON, "Целое", 18, "еда", "вода"),
            _i("Плитка тёмного шоколада и орехи", Rarity.COMMON, "Целое", 22, "еда"),
            _i("Банка кофе и сгущённое молоко", Rarity.COMMON, "Целое", 28, "еда"),
            _i("Пиво «Ржавый болт»", Rarity.COMMON, "Целое", 16, "еда", "спирт"),
            _i("Пачка сигарет «Дым-9»", Rarity.COMMON, "Целое", 18, "еда", "химия"),
            _i("Косяк «Зелёный луг»", Rarity.COMMON, "Целое", 35, "еда", "химия", "стимулятор"),
            _i("Упаковка презервативов у кассы", Rarity.COMMON, "Целое", 16, "резина", "шутка"),
            _i("Упаковка хозяйственного мыла и спичек", Rarity.COMMON, "Целое", 15, "химия", "огонь"),
            _i("Скотч, ножницы и канцелярский нож", Rarity.COMMON, "Целое", 20, "инструмент", "крепёж"),
            _i("Корзина деликатесов (сыр в вакууме, колбаса, специи)", Rarity.RARE, "Целое", 95, "еда"),
            _i("Газовая туристическая горелка с баллоном", Rarity.RARE, "Целое", 120, "топливо", "инструмент"),
            _i("Бутылка элитного алкоголя (обмен/медицина)", Rarity.RARE, "Целое", 130, "еда", "спирт", "обмен"),
            _i("Виски «Космодром»", Rarity.RARE, "Целое", 75, "еда", "спирт"),
            _i("Ментоловые стики «Крио»", Rarity.RARE, "Целое", 85, "еда", "химия"),
            _i("Абсент «Зелёная пыль»", Rarity.RARE, "Целое", 140, "еда", "спирт"),
            _i("Вскрытый кассовый лоток с купюрами и монетами", Rarity.RARE, "Целое", 150, "деньги"),
            _i("Забытая ювелирная витрина: кольцо с бриллиантом", Rarity.EPIC, "Целое", 620, "золото", "драгоценность"),
            _i("Разбитый автономный дрон-доставщик", Rarity.EPIC, "Сломан — под разбор", 440, "двигатель", "аккумулятор", "сенсор"),
            _i("Сгоревший голографический манекен-консультант", Rarity.LEGENDARY, "Не рабочий — под разбор", 1050, "микрооптика", "кристалл", "электроника"),
        ),
    ),
)

_TRANS_MATTER_ITEM = _i(
    "Единица транс-материи",
    Rarity.TRANS_MATTER,
    "Целое",
    5000,
    "транс_материя",
    "редчайший_ресурс",
    "крафт",
)

CATEGORIES = tuple(
    LootCategory(
        key=_cat.key,
        icon=_cat.icon,
        title=_cat.title,
        aliases=_cat.aliases,
        description=_cat.description,
        items=_cat.items + (_TRANS_MATTER_ITEM,),
    )
    for _cat in CATEGORIES
)

_ALIAS_MAP: dict[str, LootCategory] = {}
for _cat in CATEGORIES:
    _ALIAS_MAP[_cat.key] = _cat
    for _alias in _cat.aliases:
        _ALIAS_MAP[_alias.lower()] = _cat


def resolve_category(name: str) -> LootCategory | None:
    """Resolve a category by key or alias (case-insensitive)."""
    return _ALIAS_MAP.get(name.strip().lower())


def get_rarity_weights(modifier: int = 0) -> dict[Rarity, float]:
    """Compute rarity weights adjusted by search modifier (-20..+30)."""
    clamped = max(MIN_MODIFIER, min(MAX_MODIFIER, modifier))
    weights = dict(BASE_RARITY_WEIGHTS)
    if clamped == 0:
        return weights

    if clamped > 0:
        # Each +1 shifts 15 weight units (1.5%) out of JUNK, keeping JUNK >= 150 (15%)
        shift = min(clamped * 15.0, weights[Rarity.JUNK] - 150.0)
        weights[Rarity.JUNK] -= shift
        for tier, share in _UPGRADE_SHARE.items():
            weights[tier] += shift * share
    else:
        # Negative modifier shifts weight from higher tiers back into JUNK
        shift_back = abs(clamped) * 15.0
        non_junk_total = sum(weights[t] for t in _UPGRADE_SHARE)
        actual_shift = min(shift_back, non_junk_total - 50.0)
        for tier in _UPGRADE_SHARE:
            portion = (weights[tier] / non_junk_total) * actual_shift
            weights[tier] -= portion
        weights[Rarity.JUNK] += actual_shift

    return weights


def _pick_rarity(weights: dict[Rarity, float], rng: random.Random) -> Rarity:
    tiers = list(weights.keys())
    probs = [weights[t] for t in tiers]
    return rng.choices(tiers, weights=probs, k=1)[0]


def roll_loot(
    category_key: str,
    modifier: int = 0,
    count: int | None = None,
    count_sides: int = DEFAULT_COUNT_SIDES,
    count_bonus: int = 0,
    comment: str = "",
    rng: random.Random | None = None,
) -> LootRollResult:
    """Roll loot from a category. If count is None, rolls 1d<count_sides> + count_bonus."""
    category = resolve_category(category_key)
    if category is None:
        raise LootError(f"Неизвестная категория: «{category_key}».")

    if modifier < MIN_MODIFIER or modifier > MAX_MODIFIER:
        raise LootError(f"Модификатор поиска должен быть от {MIN_MODIFIER} до +{MAX_MODIFIER}.")
    if count_sides < MIN_COUNT_SIDES or count_sides > MAX_COUNT_SIDES:
        raise LootError(f"Кубик количества должен быть от 1d{MIN_COUNT_SIDES} до 1d{MAX_COUNT_SIDES}.")
    if count_bonus < 0 or count_bonus > MAX_COUNT_BONUS:
        raise LootError(f"Гарантированный бонус количества должен быть от 0 до +{MAX_COUNT_BONUS}.")

    generator = rng if rng is not None else _RNG
    count_roll: int | None = None
    if count is None:
        count_roll = generator.randint(1, count_sides)
        actual_count = count_roll + count_bonus
    else:
        if count < MIN_COUNT or count > MAX_COUNT:
            raise LootError(f"Количество предметов должно быть от {MIN_COUNT} до {MAX_COUNT}.")
        actual_count = count

    weights = get_rarity_weights(modifier)
    by_rarity: dict[Rarity, list[LootItem]] = {r: [] for r in Rarity}
    for item in category.items:
        by_rarity[item.rarity].append(item)

    found: list[LootItem] = []
    for _ in range(actual_count):
        tier = _pick_rarity(weights, generator)
        pool = by_rarity.get(tier) or list(category.items)
        found.append(generator.choice(pool))

    return LootRollResult(
        category=category,
        count_roll=count_roll,
        count_sides=count_sides,
        count_bonus=count_bonus,
        modifier=modifier,
        items=tuple(found),
        comment=comment.strip(),
    )


def parse_loot_query(raw: str) -> ParsedLootQuery:
    """Parse '<category> [1dN[+B]] [+/-mod] [comment...]' in any option order."""
    tokens = raw.strip().split()
    if not tokens:
        raise LootError("Укажите категорию лута (например: стройка, военный, мехи).")

    cat_token = tokens[0]
    if resolve_category(cat_token) is None:
        raise LootError(f"Неизвестная категория: «{cat_token}».")

    count_sides = DEFAULT_COUNT_SIDES
    count_bonus = 0
    modifier = 0
    seen_dice = False
    seen_mod = False
    idx = 1

    while idx < len(tokens):
        tok = tokens[idx]
        m_dice = _COUNT_DICE_RE.match(tok)
        if m_dice and not seen_dice:
            cnt_str = m_dice.group("count")
            if cnt_str and int(cnt_str) != 1:
                raise LootError("Для количества лута используется один кубик (от 1d2 до 1d12).")
            sides = int(m_dice.group("sides"))
            if sides < MIN_COUNT_SIDES or sides > MAX_COUNT_SIDES:
                raise LootError(
                    f"Кубик количества должен быть от 1d{MIN_COUNT_SIDES} до 1d{MAX_COUNT_SIDES}."
                )
            bonus_str = m_dice.group("bonus")
            bonus = int(bonus_str) if bonus_str else 0
            if bonus > MAX_COUNT_BONUS:
                raise LootError(
                    f"Гарантированный бонус количества не может превышать +{MAX_COUNT_BONUS}."
                )
            count_sides = sides
            count_bonus = bonus
            seen_dice = True
            idx += 1
            continue

        if _MOD_TOKEN_RE.match(tok) and not seen_mod:
            mod_val = int(tok)
            if mod_val < MIN_MODIFIER or mod_val > MAX_MODIFIER:
                raise LootError(f"Модификатор должен быть от {MIN_MODIFIER} до +{MAX_MODIFIER}.")
            modifier = mod_val
            seen_mod = True
            idx += 1
            continue

        break

    comment = " ".join(tokens[idx:])
    return ParsedLootQuery(
        category_key=cat_token,
        count_sides=count_sides,
        count_bonus=count_bonus,
        modifier=modifier,
        comment=comment,
    )


def format_loot_header_html(result: LootRollResult) -> str:
    """Format only the header + count/modifier metadata line for a LootRollResult."""
    cat = result.category
    header = f"{cat.icon} <b>Лут: {html.escape(cat.title)}</b>"
    if result.comment:
        header += f" — <i>{html.escape(result.comment)}</i>"

    meta_parts: list[str] = []
    if result.count_roll is not None:
        if result.count_bonus > 0:
            formula = f"1d{result.count_sides}+{result.count_bonus}"
            total_items = result.count_roll + result.count_bonus
            meta_parts.append(
                f"Количество ({formula}): {result.count_roll} + {result.count_bonus} = <b>{total_items}</b>"
            )
        else:
            meta_parts.append(f"Количество (1d{result.count_sides}): <b>{result.count_roll}</b>")
    else:
        meta_parts.append(f"Количество: <b>{len(result.items)}</b>")
    if result.modifier != 0:
        sign = "+" if result.modifier > 0 else ""
        meta_parts.append(f"Модификатор: <b>{sign}{result.modifier}</b>")
    meta_line = " | ".join(meta_parts)
    return f"{header}\n{meta_line}"


def loot_items_to_dicts(result: LootRollResult) -> list[dict[str, object]]:
    """Serialize rolled LootItems into dicts suitable for LootDropStore."""
    out: list[dict[str, object]] = []
    for item in result.items:
        r_icon, r_name = RARITY_META[item.rarity]
        d: dict[str, object] = dict(item.item_data)
        d.update(
            {
                "name": item.name,
                "price": item.price,
                "rarity": item.rarity.value,
                "rarity_icon": r_icon,
                "rarity_name": r_name,
                "condition": item.condition,
                "tags": list(item.tags),
            }
        )
        out.append(d)
    return out


def format_loot_html(result: LootRollResult) -> str:
    """Format a LootRollResult as Telegram HTML."""
    lines = [format_loot_header_html(result), ""]
    total_price = 0
    for idx, item in enumerate(result.items, start=1):
        r_icon, r_name = RARITY_META[item.rarity]
        tags_str = ", ".join(f"#{t}" for t in item.tags)
        total_price += item.price
        lines.append(
            f"{idx}. {r_icon} <b>{html.escape(item.name)}</b> — 💰 <b>{item.price} {CURRENCY_NAME}</b>\n"
            f"    <i>{r_name} • {html.escape(item.condition)}</i> | <code>{html.escape(tags_str)}</code>"
        )

    lines.extend(["", f"💰 <b>Общая стоимость находки: {total_price} {CURRENCY_NAME}</b>"])
    return "\n".join(lines)


_LOOT_PREFIXES = ("лут", "loot", "поиск")
_CATALOG_PREFIXES = ("items", "catalog", "каталог", "предметы", "экономика", "economy")
_HELP_PREFIXES = ("help", "start", "помощь", "команды")
_ROLL_PREFIXES = ("roll", "r")
_CHAR_PREFIXES = ("чарник", "перс", "персонаж", "char", "me")
_BACKPACK_PREFIXES = ("рюкзак", "инвентарь", "сумка", "inv", "inventory", "backpack")
_STASH_PREFIXES = ("схрон", "stash")
_EQUIP_PREFIXES = ("снаряжение", "снаряга", "экипировка", "equip", "equipment")
_CHECK_PREFIXES = ("проверка", "чек", "check")
_ATTACK_PREFIXES = ("атака", "выстрел", "attack", "atk")
_DAMAGE_PREFIXES = ("урон", "dmg", "damage")
_WEAPON_PREFIXES = ("оружие", "пушка", "weapon", "wpn")
_ENCOUNTER_PREFIXES = ("бой", "столкновение", "встреча", "враги", "enc", "encounter")
_STAT_TOKENS = (
    "сила", "сил", "str",
    "реакция", "реак", "ловкость", "лов", "rea", "dex",
    "интеллект", "инт", "int",
    "харизма", "хар", "cha",
    "телосложение", "тел", "выносливость", "вын", "con",
)


def resolve_char_bucket_arg(arg: str) -> str | None:
    """Resolve an optional /me or /char argument like 'stash', 'equipment', 'backpack' to a bucket."""
    clean = arg.strip().lstrip("/").lower()
    if not clean:
        return None
    if clean in _BACKPACK_PREFIXES:
        return "backpack"
    if clean in _STASH_PREFIXES:
        return "stash"
    if clean in _EQUIP_PREFIXES:
        return "equipment"
    return None


def classify_inline_query(raw: str) -> tuple[str, str]:
    """Classify an inline query into ('empty'|'catalog'|'help'|'char'|'check'|'loot'|'dice', args)."""
    stripped = raw.strip()
    if not stripped:
        return "empty", ""

    first, _, rest = stripped.partition(" ")
    low = first.lstrip("/").lower()
    if low in _CATALOG_PREFIXES:
        return "catalog", rest.strip()
    if low in _HELP_PREFIXES:
        return "help", rest.strip()
    if low in _CHAR_PREFIXES:
        rest_str = rest.strip()
        if rest_str:
            sub_first, _, sub_rest = rest_str.partition(" ")
            sub_low = sub_first.lstrip("/").lower()
            if sub_low in _BACKPACK_PREFIXES:
                return "inv_backpack", sub_rest.strip()
            if sub_low in _STASH_PREFIXES:
                return "inv_stash", sub_rest.strip()
            if sub_low in _EQUIP_PREFIXES:
                return "inv_equipment", sub_rest.strip()
            if sub_low in _ATTACK_PREFIXES:
                return "wpn_attack", sub_rest.strip()
            if sub_low in _DAMAGE_PREFIXES:
                return "wpn_damage", sub_rest.strip()
            if sub_low in _WEAPON_PREFIXES:
                return "wpn_all", sub_rest.strip()
            if sub_low in _CHECK_PREFIXES:
                return "check", sub_rest.strip()
            if sub_low in _STAT_TOKENS:
                return "check", rest_str
        return "char", rest_str
    if low in _BACKPACK_PREFIXES:
        return "inv_backpack", rest.strip()
    if low in _STASH_PREFIXES:
        return "inv_stash", rest.strip()
    if low in _EQUIP_PREFIXES:
        return "inv_equipment", rest.strip()
    if low in _ATTACK_PREFIXES:
        return "wpn_attack", rest.strip()
    if low in _DAMAGE_PREFIXES:
        return "wpn_damage", rest.strip()
    if low in _WEAPON_PREFIXES:
        return "wpn_all", rest.strip()
    if low in _ENCOUNTER_PREFIXES:
        return "encounter", rest.strip()
    if low in _CHECK_PREFIXES:
        return "check", rest.strip()
    if low in _STAT_TOKENS:
        return "check", stripped
    if low in _ROLL_PREFIXES:
        return "dice", rest.strip()
    if low in _LOOT_PREFIXES:
        return "loot", rest.strip()
    if resolve_category(low) is not None:
        return "loot", stripped
    return "dice", stripped


def extract_loot_query(raw: str) -> tuple[bool, str]:
    """Check if raw inline query is a loot request and return (is_loot, args_str)."""
    kind, args = classify_inline_query(raw)
    return kind == "loot", args


def build_loot_inline_entries(
    loot_args: str,
    drop_store: object | None = None,
    render_drop_fn: object | None = None,
) -> list[tuple[str, str, str, list[list[tuple[str, str]]] | None]]:
    """Return list of (title, description, html_message, keyboard_rows) for inline results."""
    args = loot_args.strip()
    if not args:
        entries: list[tuple[str, str, str, list[list[tuple[str, str]]] | None]] = []
        for cat in CATEGORIES:
            res = roll_loot(cat.key)
            kb_rows: list[list[tuple[str, str]]] | None = None
            msg_html = format_loot_html(res)
            if drop_store is not None and render_drop_fn is not None:
                header_html = format_loot_header_html(res)
                item_dicts = loot_items_to_dicts(res)
                drop_id = drop_store.create_drop(header_html, item_dicts)  # type: ignore[attr-defined]
                msg_html, kb_rows = render_drop_fn(drop_id, header_html, item_dicts)  # type: ignore[operator]
            entries.append(
                (
                    f"{cat.icon} Лут: {cat.key}",
                    f"1d6 предметов — {cat.description}",
                    msg_html,
                    kb_rows,
                )
            )
        return entries

    try:
        parsed = parse_loot_query(args)
        res = roll_loot(
            parsed.category_key,
            modifier=parsed.modifier,
            count_sides=parsed.count_sides,
            count_bonus=parsed.count_bonus,
            comment=parsed.comment,
        )
        count_label = f"1d{parsed.count_sides}"
        if parsed.count_bonus > 0:
            count_label += f"+{parsed.count_bonus}"
        mod_label = (
            f" ({'+' if parsed.modifier > 0 else ''}{parsed.modifier})"
            if parsed.modifier != 0
            else ""
        )
        desc = parsed.comment if parsed.comment else f"Обыск ({count_label}): {res.category.title}"
        kb_rows = None
        msg_html = format_loot_html(res)
        if drop_store is not None and render_drop_fn is not None:
            header_html = format_loot_header_html(res)
            item_dicts = loot_items_to_dicts(res)
            drop_id = drop_store.create_drop(header_html, item_dicts)  # type: ignore[attr-defined]
            msg_html, kb_rows = render_drop_fn(drop_id, header_html, item_dicts)  # type: ignore[operator]
        return [
            (
                f"{res.category.icon} Обыскать: {res.category.key} [{count_label}]{mod_label}",
                desc,
                msg_html,
                kb_rows,
            )
        ]
    except LootError as exc:
        return [
            (
                "⚠️ Ошибка поиска лута",
                f"{exc} Пример: лут стройка 1d8+2 +5",
                format_categories_help_html(),
                None,
            )
        ]


def format_categories_help_html() -> str:
    """Format list of all available loot categories for /loot or /help."""
    lines = [
        "🎒 <b>Доступные категории лута (по умолчанию 1d6, можно 1d2..1d12 + бонус):</b>",
        "",
    ]
    for cat in CATEGORIES:
        lines.append(f"• {cat.icon} <code>{cat.key}</code> — {html.escape(cat.description)}")
    lines.extend(
        [
            "",
            "<b>Примеры:</b>",
            "• <code>/loot стройка</code> — обычный обыск (1d6 предметов)",
            "• <code>/loot стройка 1d8+2</code> — бросок 1d8 и +2 гарантированных предмета",
            "• <code>/loot мехи 1d12+1 +5 Осмотр ангара</code> — кубик 1d12+1, модификатор удачи +5",
            "• В инлайне: <code>@бот лут</code> или <code>@бот лут наёмник 1d4+1 +3</code>",
        ]
    )
    return "\n".join(lines)


CATALOG_CB_PREFIX = "cat:"
CATALOG_ECONOMY_KEY = "_economy"
CATALOG_WEAPONS_KEY = "_weapons"

# Standardized balanced weapon classes (HP baseline: 16 + Тел*2 = 12..24 HP; Reaction: -2..+4)
WEAPON_STANDARDS: tuple[tuple[str, str, str, str, str, str], ...] = (
    # (name, accuracy, damage, ammo/burst, price_range, role_note)
    (
        "🔪 Лёгкое холодное (нож)",
        "+1 (упор +1 / ближ. 0)",
        "1d4+1 (ср. 3.5) | -1 КЗ",
        "Без патронов",
        "25–60 кр.",
        "Точность от max(Реак, Сила); тихое, через Авангард в тыл не пройти",
    ),
    (
        "⚔️ Тяжёлое холодное (тесак / энергоклинок)",
        "+1 (упор +1 / ближ. 0)",
        "1d8+1 / 1d10+1 | -2 КЗ",
        "Без патронов",
        "140–320 кр.",
        "Точность строго от Силы; пробивает тяжёлую броню (-2 КЗ)",
    ),
    (
        "🔫 Лёгкий пистолет",
        "+1 (дальн. -2/-3)",
        "1d6+1 (ср. 4.5)",
        "12 патр. | одиноч.",
        "90–140 кр.",
        "Надёжная точность на ближней/средней, лёгкий вес, дешёвый патрон",
    ),
    (
        "🔫 Тяжёлый пистолет / револьвер",
        "0 (дальн. -2/-3)",
        "1d8+2 (ср. 6.5)",
        "6–8 патр. | одиноч.",
        "140–210 кр.",
        "Высокий разовый урон на ближней/средней, малый барабан",
    ),
    (
        "💥 Дробовик",
        "+1 (ближ. +1 / сред. -1 / дальн. -4)",
        "2d6 (ср. 7.0) | упор d0: +2 урон",
        "6 патр. | одиноч.",
        "160–240 кр.",
        "Король Авангарда и ближней дистанции, слаб на средней и дальней",
    ),
    (
        "🪖 Штурмовая винтовка",
        "+1 (упор/макс -1)",
        "1d8+1 (ср. 5.5) | оч.: 2d8+1 (точн. -1) | авто: 3× (точн. -2)",
        "30 патр. | оч.: -3 | авто: -6 (до 2 целей)",
        "240–360 кр.",
        "Универсал для Центра: одиночный, пробивная очередь или автоогонь",
    ),
    (
        "🎯 Снайперская винтовка",
        "+2 (упор -4 / ближ. -2 / дальн. +1)",
        "2d6+3 (ср. 10.0) | упор/ближ. d0..d1: -2 урон",
        "5 патр. | одиноч.",
        "380–520 кр.",
        "Макс. точность и убойность из Тыла, уязвима в упор",
    ),
    (
        "🔥 Пулемёт",
        "0 (упор -2 / при Сила ≥3: -1 / макс -1)",
        "1d10+1 (ср. 6.5) | оч.: 2d10+1 (точн. -1) | авто: 4× (точн. -2)",
        "80 патр. | оч.: -3 | авто: -8 (до 2 целей)",
        "420–650 кр.",
        "Эксклюзивный автоогонь на 4 выстрела; при Сила ≤0 штраф -1 на авто",
    ),
)
_CATALOG_TIER_ORDER = (
    Rarity.TRANS_MATTER,
    Rarity.LEGENDARY,
    Rarity.EPIC,
    Rarity.RARE,
    Rarity.COMMON,
    Rarity.JUNK,
)


def format_catalog_category_html(category: LootCategory) -> str:
    """Format all items in a category grouped by rarity using collapsible blockquotes."""
    lines = [
        f"{category.icon} <b>Каталог: {html.escape(category.title)}</b>",
        f"<i>{html.escape(category.description)}</i>",
        f"Всего предметов: <b>{len(category.items)}</b> (нажмите на блок редкости, чтобы развернуть)",
    ]

    by_tier: dict[Rarity, list[LootItem]] = {r: [] for r in _CATALOG_TIER_ORDER}
    for item in category.items:
        by_tier[item.rarity].append(item)

    for tier in _CATALOG_TIER_ORDER:
        items = by_tier[tier]
        if not items:
            continue
        r_icon, r_name = RARITY_META[tier]
        tier_lines = [f"{r_icon} <b>{r_name} ({len(items)})</b>"]
        for item in sorted(items, key=lambda x: x.price, reverse=True):
            tags_str = ", ".join(f"#{t}" for t in item.tags)
            tier_lines.append(
                f"• <b>{html.escape(item.name)}</b> — 💰 {item.price} {CURRENCY_NAME} "
                f"<i>({html.escape(item.condition)})</i> <code>{html.escape(tags_str)}</code>"
            )
        lines.append(f"<blockquote expandable>{'\n'.join(tier_lines)}</blockquote>")

    return "\n".join(lines)


def format_economy_overview_html() -> str:
    """Format economy balance summary across all rarity tiers and categories."""
    total_items = sum(len(c.items) for c in CATEGORIES)
    lines = [
        "📊 <b>Экономика и редкость предметов</b>",
        f"Категорий: <b>{len(CATEGORIES)}</b> | Всего предметов в базе: <b>{total_items}</b>",
        "",
        "<b>Тиры редкости (при модификаторе 0):</b>",
    ]
    for tier in _CATALOG_TIER_ORDER:
        r_icon, r_name = RARITY_META[tier]
        chance = BASE_RARITY_WEIGHTS[tier] / 10.0
        min_p, max_p = RARITY_PRICE_RANGE[tier]
        lines.append(
            f"• {r_icon} <b>{r_name}</b> — шанс <b>{chance:g}%</b> | цена <b>{min_p}–{max_p} {CURRENCY_NAME}</b>"
        )
    lines.extend(
        [
            "",
            "<i>Выберите категорию кнопкой ниже, чтобы посмотреть полный список предметов и цен.</i>",
        ]
    )
    return "\n".join(lines)


def format_weapons_balance_html() -> str:
    """Format the standardized balanced weapon table for /items catalog."""
    lines = [
        "🔫 <b>Стандартизированный баланс оружия</b>",
        "Формула атаки: <code>1d20 + Реакция + Точность оружия</code>",
        "<i>Ориентир по ХП: обычный персонаж имеет 16 ХП (от 12 до 24 ХП при Тел -2..+4).</i>",
        "",
    ]
    for w_name, acc, dmg, ammo_info, price_rng, note in WEAPON_STANDARDS:
        lines.append(
            f"<blockquote expandable><b>{html.escape(w_name)}</b> — 💰 {html.escape(price_rng)}\n"
            f"🎯 Точность: <code>{html.escape(acc)}</code> | 💥 Урон: <code>{html.escape(dmg)}</code>\n"
            f"🔫 Боезапас: {html.escape(ammo_info)}\n"
            f"<i>{html.escape(note)}</i></blockquote>"
        )
    lines.extend(
        [
            "",
            "🛡 <b>Стандарты брони (Порог КЗ и Прочность ПБ):</b>",
            "<blockquote expandable><b>• Лёгкая (КЗ 3–4 | ПБ 9–12)</b> — куртка, кевлар: останавливает ножи и слабые попадания пистолетов.\n"
            "<b>• Средняя (КЗ 5–6 | ПБ 15–18)</b> — армейский жилет ЧВК/Клонов: лёгкий пистолет почти всегда рикошетит (-1 ПБ), пробивают винтовки и очереди.\n"
            "<b>• Тяжёлая (КЗ 7–8 | ПБ 21–24)</b> — штурмовая/титановая: одиночный огонь отскакивает, нужны очереди, снайперка или пулемёт.\n"
            "<b>• Мехи (КЗ 9–11 | ПБ 27–33)</b> — бронетехника: пехотное стрелковое оружие бессильно до разрушения брони.\n"
            "<i>Правило: урон &lt; КЗ → рикошет (0 HP, -1 ПБ); урон ≥ КЗ → пробитие (урон - КЗ, -2 ПБ). При ПБ ≤ 50% КЗ падает вдвое.</i></blockquote>",
            "<i>Пример ввода в ⚔️ Снаряжение:</i> <code>АК-74 | +1 | 1d8+1 | 30 | 280</code>",
        ]
    )
    return "\n".join(lines)


def build_catalog_keyboard_rows(active_key: str) -> list[list[tuple[str, str]]]:
    """Build inline keyboard rows of (label, callback_data) for switching catalog views."""
    rows: list[list[tuple[str, str]]] = []
    current_row: list[tuple[str, str]] = []
    for cat in CATEGORIES:
        label = f"• {cat.icon} {cat.key} •" if cat.key == active_key else f"{cat.icon} {cat.key}"
        current_row.append((label, f"{CATALOG_CB_PREFIX}{cat.key}"))
        if len(current_row) == 3:
            rows.append(current_row)
            current_row = []
    if current_row:
        rows.append(current_row)

    econ_label = "• 📊 Экономика •" if active_key == CATALOG_ECONOMY_KEY else "📊 Экономика"
    wpn_label = "• 🔫 Баланс оружия •" if active_key == CATALOG_WEAPONS_KEY else "🔫 Баланс оружия"
    rows.append(
        [
            (econ_label, f"{CATALOG_CB_PREFIX}{CATALOG_ECONOMY_KEY}"),
            (wpn_label, f"{CATALOG_CB_PREFIX}{CATALOG_WEAPONS_KEY}"),
        ]
    )
    return rows


def render_catalog_view(target_key: str | None = None) -> tuple[str, list[list[tuple[str, str]]]]:
    """Return (html_text, keyboard_rows) for /items or a catalog callback."""
    key = (target_key or "").strip().lower()
    if not key or key == CATALOG_ECONOMY_KEY:
        return format_economy_overview_html(), build_catalog_keyboard_rows(CATALOG_ECONOMY_KEY)
    if key in (CATALOG_WEAPONS_KEY, "оружие", "стволы", "weapons", "gun"):
        return format_weapons_balance_html(), build_catalog_keyboard_rows(CATALOG_WEAPONS_KEY)

    cat = resolve_category(key)
    if cat is None:
        return format_economy_overview_html(), build_catalog_keyboard_rows(CATALOG_ECONOMY_KEY)
    return format_catalog_category_html(cat), build_catalog_keyboard_rows(cat.key)


def build_help_html(bot_username: str | None) -> str:
    """Build concise command & argument cheat-sheet in Telegram HTML."""
    mention = f"@{bot_username}" if bot_username else "@bot"
    return (
        "<b>Команды и инлайн:</b>\n\n"
        "<b>Кубики:</b>\n"
        "• <code>/roll 1d20+5 Атака</code> (<code>/r</code>) — бросок (<code>1d20</code>, <code>1d100</code>, <code>2d6+3</code>, <code>4d6kh3</code>, <code>2d20kl1</code>)\n"
        f"• Инлайн: <code>{mention} 1d20+5 Атака</code>\n\n"
        "<b>Лут:</b>\n"
        "• <code>/loot &lt;категория&gt; [1dN+B] [+/-мод] [заметка]</code> — обыск (пр.: <code>/loot стройка 1d8+2 +5</code>)\n"
        "• <code>/loot</code> — список категорий\n"
        f"• Инлайн: <code>{mention} лут стройка 1d8+2 +5</code>\n"
        f"• <code>/items</code> (<code>/catalog</code>) — каталог и цены (инлайн: <code>{mention} catalog</code>)\n\n"
        "<b>Персонаж:</b>\n"
        "• <code>/newchar</code> — создать персонажа\n"
        "• <code>/char</code> (<code>/me</code>) — активный чарник\n"
        "• <code>/chars</code> — список и переключение\n"
        "• <code>/shop</code> (<code>/магазин</code>) — магазин (покупка и продажа)\n"
        "• <code>/craft</code> (<code>/крафт</code>) — крафт предметов из схрона\n"
        "• <code>/cancel</code> — отменить ввод\n"
        f"• Инлайн: <code>{mention} /me</code> | <code>{mention} /me stash</code> | <code>{mention} /me backpack</code> | <code>{mention} /me equipment</code> | <code>{mention} атака</code> | <code>{mention} урон</code> | <code>{mention} инт +2</code>\n\n"
        "<b>Бой и столкновения:</b>\n"
        "• <code>/enc</code> (<code>/encounter</code>, <code>/бой</code>) — конструктор боя\n"
        "• <code>/enc [сложность] [игроки] [фракция]</code> — быстрый старт (пр.: <code>/enc тяж 2 рейдеры</code>)\n"
        f"• Инлайн: <code>{mention} бой [сложность] [фракция]</code>"
    )


def build_inline_command_hints(bot_username: str | None) -> list[tuple[str, str, str]]:
    """Return compact inline hint entries (loot guide + commands help)."""
    cat_list = ", ".join(cat.key for cat in CATEGORIES)
    return [
        (
            "🎒 Лут: лут <категория> [1dN+B] [+/-мод]",
            f"Категории: {cat_list}",
            format_categories_help_html(),
        ),
        (
            "📖 Все команды и аргументы",
            "/roll, /loot, /enc, /shop, /craft, /items, /newchar, /char, /chars",
            build_help_html(bot_username),
        ),
    ]

# === [3/6] CHARACTERS ===
"""SQLite-backed character sheets, stat point-buy validation, and HTML formatting."""

import html
import json
import random
import re
import sqlite3
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path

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

# === [4/6] CHARACTER WIZARD ===
"""Interactive character creation wizard, editor, and callback router."""

import html
import json
import math
import re
import time
from dataclasses import dataclass, field
from typing import Any, Callable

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

# === [5/6] ENCOUNTERS ===
"""Random combat encounter generator, balance scaling, and SQLite combat tracker."""

import html
import json
import random
import re
import sqlite3
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path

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
    if tmpl.key in ("merc_sniper", "merc_ew"):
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
    if "бортовая автопушка" in low_name:
        if dist == 0 or dist >= 4:
            return -1
        return 0
    if "бортовой энергоизлучатель" in low_name:
        if dist <= 2:
            return 0
        if dist == 3:
            return -1
        return -2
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


def _get_participant_weapons(char: Character | None, p: "EncounterParticipant | None") -> list[tuple[int, InventoryItem]]:
    """Return equipped weapons plus mounted mech weapon (eq_idx == -2) if active."""
    if p is not None and p.in_mech and p.mech_hp > 0 and p.mech_class == "light_mech":
        weapons: list[tuple[int, InventoryItem]] = []
    else:
        weapons = [
            (eq_i, it)
            for eq_i, it in (enumerate(char.equipment_items) if char else ())
            if it.slot == "weapon"
        ]
    if p is not None and p.in_mech and p.mech_hp > 0 and p.mech_weapon_key in MECH_MODULES:
        _, title, _, base_price, w_stats, desc = MECH_MODULES[p.mech_weapon_key]
        atk_b = int(w_stats.get("atk", 0))
        dmg = str(w_stats.get("damage", "2d6"))
        w_mode = str(w_stats.get("mode", "single"))
        max_a = p.mech_max_ammo if p.mech_max_ammo > 0 else int(w_stats.get("ammo", 6))
        mech_it = InventoryItem(
            name=title,
            qty=1,
            price=base_price,
            slot="weapon",
            attack_expr=f"1d20+{atk_b}" if atk_b > 0 else "1d20",
            damage_expr=dmg,
            ammo=max(0, min(max_a, p.mech_ammo)),
            max_ammo=max_a,
            allow_single=True,
            allow_burst=(w_mode == "burst_auto"),
            allow_auto=(w_mode == "burst_auto"),
            burst_cost=3,
            auto_cost=6,
        )
        weapons.append((-2, mech_it))
    elif p is not None and p.in_mech and p.mech_hp > 0 and p.mech_class == "light_mech" and not weapons:
        weapons.append((
            -2,
            InventoryItem(
                name="Таран манипулятором",
                qty=1,
                price=0,
                slot="weapon",
                attack_expr="1d20",
                damage_expr="1d6",
                ammo=0,
                max_ammo=0,
                allow_single=True,
            ),
        ))
    return weapons


def _is_melee_enemy_text(low_name: str, low_trait: str = "") -> bool:
    return any(
        kw in low_name or kw in low_trait
        for kw in ("клинок", "когт", "дубин", "кулак", "рукопаш", "меч", "топор", "ближн", "нож", "мачете")
    )


def _is_mechanical_enemy(enemy: "EncounterEnemy") -> bool:
    low_name = enemy.name.lower()
    return any(kw in low_name for kw in ("дрон", "турель", "мех", "бот", "робот"))


def _is_cyborg_enemy(enemy: "EncounterEnemy") -> bool:
    low = (enemy.name + " " + enemy.trait).lower()
    return any(kw in low for kw in ("киборг", "имплант", "рэб"))


def _get_enemy_distance_mod(enemy: "EncounterEnemy", dist: int) -> int:
    low_name = enemy.name.lower()
    if _is_melee_enemy_text(low_name, enemy.trait.lower()):
        if dist <= 0:
            return 1
        if dist == 1:
            return 0
        return -3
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
        "Осколочная граната 1 раз за бой (2d6 по зоне; ЭМИ против мехов/киборгов)",
    ),
    EnemyTemplate(
        "merc_ew",
        "Оператор РЭБ ЧВК",
        "mercs",
        "elite",
        1.65,
        13,
        4,
        2,
        1,
        "1d6+1",
        "РЭБ (Инт +3, RAM 4): взлом оптики и замыкание по мехам/киборгам",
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
_ENEMY_TROPHY_POOLS: dict[
    str, tuple[tuple[str, Rarity, str, int, tuple[str, ...], dict[str, object]], ...]
] = {
    "mercs": (
        (
            "Потрёпанный магазин 5.45/5.56",
            Rarity.COMMON,
            "Б/у",
            35,
            ("сталь", "оружейный_узел"),
            {"slot": "mag", "ammo": 0, "max_ammo": 30, "ammo_type": "5.56"},
        ),
        (
            "Индивидуальный перевязочный пакет",
            Rarity.COMMON,
            "Целое",
            40,
            ("медицина", "ткань"),
            {"slot": "medkit", "note": "+4 HP | Стаб. тяжёлую травму"},
        ),
        (
            "Тактические перчатки и подсумок",
            Rarity.COMMON,
            "Б/у",
            45,
            ("кевлар", "ткань"),
            {"slot": "clothing", "armor_def": "1 подсумок", "rig_slots": 1, "rig_items": [None]},
        ),
        ("Кевларовая бронепластина (целая)", Rarity.RARE, "Целое", 140, ("кевлар", "броня"), {}),
        (
            "Полевая аптечка ЧВК",
            Rarity.RARE,
            "Целое",
            125,
            ("медицина", "стимулятор"),
            {"slot": "medkit", "note": "+6 HP | Лечит 1 лёгкую травму"},
        ),
        ("Коллиматорный прицел ЧВК", Rarity.RARE, "Б/у", 155, ("оптика", "оружейный_узел"), {}),
        (
            "Штурмовой жилет ЧВК (КЗ 4)",
            Rarity.EPIC,
            "Б/у",
            380,
            ("кевлар", "титан", "броня"),
            {"slot": "armor", "armor_def": "КЗ 4", "armor_kz": 4, "durability": 10, "max_durability": 12},
        ),
        ("Зашифрованный тактический планшет", Rarity.EPIC, "Рабочее", 340, ("электроника", "память"), {}),
        ("Глушитель и ЛЦУ спецназа", Rarity.LEGENDARY, "Отличное", 780, ("титан", "оптика", "оружейный_узел"), {}),
    ),
    "clones": (
        (
            "Магазин STANAG 5.56 (30 патр.)",
            Rarity.COMMON,
            "Стандарт",
            40,
            ("сталь", "оружейный_узел"),
            {"slot": "mag", "ammo": 0, "max_ammo": 30, "ammo_type": "5.56"},
        ),
        (
            "Штатный ИПП Виши",
            Rarity.COMMON,
            "Целое",
            38,
            ("медицина", "ткань"),
            {"slot": "medkit", "note": "+4 HP | Стаб. тяжёлую травму"},
        ),
        ("Тактическая гарнитура Виши", Rarity.COMMON, "Б/у", 50, ("электроника", "пластик"), {}),
        (
            "Карабин AR-15 (5.56, стандарт Виши)",
            Rarity.RARE,
            "Рабочее",
            240,
            ("оружейный_узел", "сталь"),
            {
                "slot": "weapon",
                "attack_expr": "+1",
                "damage_expr": "1d8+1",
                "ammo": 15,
                "max_ammo": 30,
                "ammo_type": "5.56",
                "auto_cost": 6,
                "allow_single": True,
                "allow_burst": True,
                "allow_auto": True,
            },
        ),
        (
            "Унифицированный жилет Виши (КЗ 3)",
            Rarity.RARE,
            "Б/у",
            175,
            ("кевлар", "броня"),
            {"slot": "armor", "armor_def": "КЗ 3", "armor_kz": 3, "durability": 8, "max_durability": 9},
        ),
        ("Биометрический жетон Клона Виши", Rarity.RARE, "Целое", 110, ("электроника", "память"), {}),
        ("Прицел ACOG 4x (стандарт Виши)", Rarity.EPIC, "Отличное", 360, ("оптика", "оружейный_узел"), {}),
    ),
    "drones": (
        ("Повреждённый сервопривод", Rarity.COMMON, "Под разбор", 42, ("сталь", "механика"), {}),
        ("Промышленная аккумуляторная ячейка", Rarity.COMMON, "Б/у", 48, ("электроника", "энергия"), {}),
        ("Оптический сенсор дрона", Rarity.RARE, "Целое", 135, ("оптика", "электроника"), {}),
        ("Гиростабилизатор турели", Rarity.RARE, "Б/у", 150, ("механика", "сталь"), {}),
        ("Модуль наведения авто-бота", Rarity.EPIC, "Рабочее", 410, ("электроника", "нейрочип"), {}),
        ("Титановая пластина шасси", Rarity.EPIC, "Целое", 430, ("титан", "броня"), {}),
    ),
    "mechs": (
        ("Оплавленный силовой кабель", Rarity.COMMON, "Под разбор", 38, ("медь", "проводка"), {}),
        ("Титановый крепёж сервопривода", Rarity.COMMON, "Целое", 44, ("титан", "крепёж"), {}),
        ("Осколок титановой брони меха", Rarity.RARE, "Под разбор", 160, ("титан", "сталь"), {}),
        ("Силовой гидравлический цилиндр", Rarity.RARE, "Б/у", 190, ("механика", "титан"), {}),
        ("Блок управления автопушкой", Rarity.EPIC, "Рабочее", 460, ("оружейный_узел", "электроника"), {}),
        ("Титановая бронеплита «Голиаф»", Rarity.EPIC, "Целое", 520, ("титан", "броня"), {}),
        ("Ядро микрореактора меха", Rarity.LEGENDARY, "Целое", 950, ("энергия", "титан", "электроника"), {}),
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
    ram: int = 0
    max_ram: int = 0
    optic_jammed: bool = False
    ping_vuln_owner_id: int | None = None
    ping_vuln_cycles: int = 0
    hijacked_turns: int = 0
    hijack_used: bool = False
    jammed: bool = False

    @property
    def evasion(self) -> int:
        bonus = 1 if ("уклонению" in self.trait and not self.optic_jammed) else 0
        ping_pen = -2 if self.ping_vuln_cycles > 0 else 0
        return 10 + self.reaction + bonus + ping_pen

    @property
    def effective_kz(self) -> int:
        base = effective_armor_kz(
            self.armor_kz, self.armor_durability, self.max_armor_durability
        )
        if self.ping_vuln_cycles > 0 and base > 0:
            return max(0, base - 1)
        return base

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
            "ram": self.ram,
            "max_ram": self.max_ram,
            "optic_jammed": self.optic_jammed,
            "ping_vuln_owner_id": self.ping_vuln_owner_id,
            "ping_vuln_cycles": self.ping_vuln_cycles,
            "hijacked_turns": self.hijacked_turns,
            "hijack_used": self.hijack_used,
            "jammed": self.jammed,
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
            ram=max(0, int(data.get("ram", 0) or 0)),
            max_ram=max(0, int(data.get("max_ram", 0) or 0)),
            optic_jammed=bool(data.get("optic_jammed", False)),
            ping_vuln_owner_id=int(data["ping_vuln_owner_id"]) if data.get("ping_vuln_owner_id") is not None else None,
            ping_vuln_cycles=max(0, int(data.get("ping_vuln_cycles", 0) or 0)),
            hijacked_turns=max(0, int(data.get("hijacked_turns", 0) or 0)),
            hijack_used=bool(data.get("hijack_used", False)),
            jammed=bool(data.get("jammed", False)),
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
    knocked_down: bool = False
    # v2.2 Hacking, Implants, Mechs, Drones
    ram: int = 0
    max_ram: int = 0
    deck_bonus: int = 0
    deck_reloaded: bool = False
    implant_count: int = 0
    dist_fix: int = 0
    first_atk_bonus: int = 0
    first_atk_used_round: int = 0
    in_mech: bool = False
    mech_class: str = ""
    mech_name: str = ""
    mech_hp: int = 0
    mech_max_hp: int = 0
    mech_kz: int = 0
    mech_pb: int = 0
    mech_max_pb: int = 0
    mech_str: int = 0
    mech_rea: int = 0
    mech_weapon_key: str = ""
    mech_ammo: int = 0
    mech_max_ammo: int = 0
    mech_anti_emp: int = 0
    mech_hack_sl: int = 0
    mech_atk_bonus: int = 0
    mech_init_bonus: int = 0
    drone_kind: str = ""
    drone_name: str = ""
    drone_hp: int = 0
    drone_max_hp: int = 0
    drone_charges: int = 0

    @property
    def is_alive(self) -> bool:
        return self.hp > 0

    @property
    def evasion(self) -> int:
        inj = get_injury_debuffs(self.injuries)
        eff_max_e = max(5, self.max_energy - inj.max_energy_pen)
        _, _, en_eva_pen, _ = get_energy_debuffs(min(self.energy, eff_max_e), eff_max_e)
        in_live_mech = self.in_mech and self.mech_hp > 0
        if in_live_mech:
            cover_bonus = (
                max(0, 2 + inj.cover_bonus_pen)
                if (self.in_cover and self.mech_class != "light_mech")
                else 0
            )
            kd_pen = -2 if self.knocked_down else 0
            return calc_evasion(self.mech_rea) + en_eva_pen + self.effect_eva + cover_bonus + kd_pen
        heavy_pen = inj.heavy_armor_eva_pen if self.armor_heavy else 0
        cover_bonus = max(0, 2 + inj.cover_bonus_pen) if self.in_cover else 0
        kd_pen = -2 if self.knocked_down else 0
        return calc_evasion(self.reaction) + en_eva_pen + self.effect_eva + inj.eva_pen + heavy_pen + cover_bonus + kd_pen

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
            "knocked_down": self.knocked_down,
            "ram": self.ram,
            "max_ram": self.max_ram,
            "deck_bonus": self.deck_bonus,
            "deck_reloaded": self.deck_reloaded,
            "implant_count": self.implant_count,
            "dist_fix": self.dist_fix,
            "first_atk_bonus": self.first_atk_bonus,
            "first_atk_used_round": self.first_atk_used_round,
            "in_mech": self.in_mech,
            "mech_class": self.mech_class,
            "mech_name": self.mech_name,
            "mech_hp": self.mech_hp,
            "mech_max_hp": self.mech_max_hp,
            "mech_kz": self.mech_kz,
            "mech_pb": self.mech_pb,
            "mech_max_pb": self.mech_max_pb,
            "mech_str": self.mech_str,
            "mech_rea": self.mech_rea,
            "mech_weapon_key": self.mech_weapon_key,
            "mech_ammo": self.mech_ammo,
            "mech_max_ammo": self.mech_max_ammo,
            "mech_anti_emp": self.mech_anti_emp,
            "mech_hack_sl": self.mech_hack_sl,
            "mech_atk_bonus": self.mech_atk_bonus,
            "mech_init_bonus": self.mech_init_bonus,
            "drone_kind": self.drone_kind,
            "drone_name": self.drone_name,
            "drone_hp": self.drone_hp,
            "drone_max_hp": self.drone_max_hp,
            "drone_charges": self.drone_charges,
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
            knocked_down=bool(data.get("knocked_down", False)),
            ram=max(0, int(data.get("ram", 0) or 0)),
            max_ram=max(0, int(data.get("max_ram", 0) or 0)),
            deck_bonus=int(data.get("deck_bonus", 0) or 0),
            deck_reloaded=bool(data.get("deck_reloaded", False)),
            implant_count=max(0, int(data.get("implant_count", 0) or 0)),
            dist_fix=max(0, int(data.get("dist_fix", 0) or 0)),
            first_atk_bonus=max(0, int(data.get("first_atk_bonus", 0) or 0)),
            first_atk_used_round=max(0, int(data.get("first_atk_used_round", 0) or 0)),
            in_mech=bool(data.get("in_mech", False)),
            mech_class=str(data.get("mech_class", "") or ""),
            mech_name=str(data.get("mech_name", "") or ""),
            mech_hp=max(0, int(data.get("mech_hp", 0) or 0)),
            mech_max_hp=max(0, int(data.get("mech_max_hp", 0) or 0)),
            mech_kz=max(0, int(data.get("mech_kz", 0) or 0)),
            mech_pb=max(0, int(data.get("mech_pb", 0) or 0)),
            mech_max_pb=max(0, int(data.get("mech_max_pb", 0) or 0)),
            mech_str=int(data.get("mech_str", 0) or 0),
            mech_rea=int(data.get("mech_rea", 0) or 0),
            mech_weapon_key=str(data.get("mech_weapon_key", "") or ""),
            mech_ammo=max(0, int(data.get("mech_ammo", 0) or 0)),
            mech_max_ammo=max(0, int(data.get("mech_max_ammo", 0) or 0)),
            mech_anti_emp=max(0, int(data.get("mech_anti_emp", 0) or 0)),
            mech_hack_sl=max(0, int(data.get("mech_hack_sl", 0) or 0)),
            mech_atk_bonus=int(data.get("mech_atk_bonus", 0) or 0),
            mech_init_bonus=int(data.get("mech_init_bonus", 0) or 0),
            drone_kind=str(data.get("drone_kind", "") or ""),
            drone_name=str(data.get("drone_name", "") or ""),
            drone_hp=max(0, int(data.get("drone_hp", 0) or 0)),
            drone_max_hp=max(0, int(data.get("drone_max_hp", 0) or 0)),
            drone_charges=max(0, int(data.get("drone_charges", 0) or 0)),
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
    knocked_down: bool = False,
    in_mech: bool = False,
    ram: int | None = None,
    deck_reloaded: bool = False,
    first_atk_used_round: int = 0,
    mech_hp_override: int | None = None,
    mech_pb_override: int | None = None,
    mech_ammo_override: int | None = None,
    drone_hp_override: int | None = None,
    drone_charges_override: int | None = None,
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
        elif it.slot == "armor" or (it.slot != "clothing" and it.rig_slots <= 0 and it.armor_kz > 0):
            eff = effective_armor_kz(it.armor_kz, it.durability, it.max_durability)
            if eff > best_eff or (best_eff <= 0 and it.armor_kz > best_kz):
                best_eff = eff
                best_kz = it.armor_kz
                best_dur = it.durability
                best_max = it.max_durability
    eff_atk, eff_eva, eff_init, _ = get_active_effects_totals(char)
    cloth = get_clothing_modifiers(char)
    _, max_ram, deck_bonus = get_equipped_cyberdeck(char)
    imp = get_implant_totals(char.implants)
    eff_mech = get_mech_effective_stats(char) if in_mech else None
    use_mech = bool(in_mech and eff_mech is not None and int(eff_mech["hp"]) > 0)
    wpn_k = str(eff_mech["weapon_key"]) if use_mech and eff_mech is not None else ""
    wpn_ammo_max = int(MECH_MODULES[wpn_k][4].get("ammo", 0)) if wpn_k in MECH_MODULES else 0
    drone_it, drone_kind, drone_ch = get_equipped_drone(char)
    drone_max_hp = 9 if drone_it is not None else 0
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
        effect_atk=eff_atk + cloth["atk"],
        effect_eva=eff_eva + cloth["eva"],
        effect_init=eff_init + imp["init"] + cloth["init"],
        injuries=parse_injuries(char.injuries),
        armor_heavy=has_heavy_armor_equipped(char) and not bool(imp["no_heavy_pen"]),
        position=position,
        moved_this_turn=moved_this_turn,
        knocked_down=knocked_down,
        ram=max_ram if ram is None else max(0, min(max_ram, ram)),
        max_ram=max_ram,
        deck_bonus=deck_bonus,
        deck_reloaded=deck_reloaded,
        implant_count=imp["count"],
        dist_fix=imp["dist_fix"],
        first_atk_bonus=imp["first_atk"],
        first_atk_used_round=first_atk_used_round,
        in_mech=use_mech,
        mech_class=str(eff_mech["mech_class"]) if use_mech and eff_mech is not None else "",
        mech_name=str(eff_mech["name"]) if use_mech and eff_mech is not None else "",
        mech_hp=(int(eff_mech["hp"]) if mech_hp_override is None else mech_hp_override) if use_mech and eff_mech is not None else 0,
        mech_max_hp=int(eff_mech["max_hp"]) if use_mech and eff_mech is not None else 0,
        mech_kz=int(eff_mech["kz"]) if use_mech and eff_mech is not None else 0,
        mech_pb=(int(eff_mech["pb"]) if mech_pb_override is None else mech_pb_override) if use_mech and eff_mech is not None else 0,
        mech_max_pb=int(eff_mech["max_pb"]) if use_mech and eff_mech is not None else 0,
        mech_str=int(eff_mech["str"]) if use_mech and eff_mech is not None else 0,
        mech_rea=int(eff_mech["rea"]) if use_mech and eff_mech is not None else 0,
        mech_weapon_key=wpn_k,
        mech_ammo=wpn_ammo_max if mech_ammo_override is None else mech_ammo_override,
        mech_max_ammo=wpn_ammo_max,
        mech_anti_emp=int(eff_mech["anti_emp"]) if use_mech and eff_mech is not None else 0,
        mech_hack_sl=int(eff_mech["hack_sl"]) if use_mech and eff_mech is not None else 0,
        mech_atk_bonus=int(eff_mech["atk_bonus"]) if use_mech and eff_mech is not None else 0,
        mech_init_bonus=int(eff_mech["init_bonus"]) if use_mech and eff_mech is not None else 0,
        drone_kind=drone_kind,
        drone_name=drone_it.name if drone_it is not None else "",
        drone_hp=drone_max_hp if drone_hp_override is None else drone_hp_override,
        drone_max_hp=drone_max_hp,
        drone_charges=drone_ch if drone_charges_override is None else drone_charges_override,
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
    view_mode: str = "main"  # main | add_enemy | pouch | hack
    add_faction: str = "mercs"
    round_num: int = 1
    enemies_customized: bool = False
    applied_mech_bonus: float = 0.0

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
        ram=4 if tmpl.key == "merc_ew" else 0,
        max_ram=4 if tmpl.key == "merc_ew" else 0,
    )


def generate_encounter(
    difficulty: str = "medium",
    party_size: int = 1,
    faction: str = "random",
    composition: str = "auto",
    rng: random.Random | None = None,
    mech_budget_bonus: float = 0.0,
) -> tuple[str, list[EncounterEnemy]]:
    """Generate a balanced list of enemies for the requested parameters."""
    r = rng or _ENC_RNG
    diff = difficulty if difficulty in DIFFICULTIES else "medium"
    p_size = max(1, min(6, int(party_size)))
    comp = composition if composition in COMPOSITIONS else "auto"

    _, _, diff_mult, _ = DIFFICULTIES[diff]
    # Sub-linear scaling for larger parties so groups stay punchy without turning into 20-enemy slog
    budget = max(0.6, diff_mult * (1.0 + 0.85 * (p_size - 1)) + max(0.0, float(mech_budget_bonus)))

    resolved_faction, pool = _pick_faction_pool(faction, r)
    minions = [t for t in pool if t.role == "minion"] or pool
    regulars = [t for t in pool if t.role == "regular"] or pool
    elites = [t for t in pool if t.role == "elite"] or regulars
    bosses = [t for t in pool if t.role == "boss"] or elites

    if comp == "auto":
        if budget < 1.25:
            comp = r.choice(["solo", "squad"])
        elif budget < 1.85:
            comp = r.choice(["squad", "horde"])
        elif diff == "deadly":
            comp = r.choice(["boss_guards", "squad"]) if p_size >= 2 else r.choice(["boss_guards", "solo", "squad"])
        elif diff == "easy":
            comp = r.choice(["squad", "horde"]) if p_size > 1 else r.choice(["solo", "squad"])
        else:
            comp = r.choice(["squad", "horde", "boss_guards"])

    chosen_templates: list[EnemyTemplate] = []
    hp_scale = 1.0

    if comp == "solo":
        if budget >= 1.9:
            boss_pool = bosses
        elif budget >= 1.4:
            boss_pool = elites + regulars
        else:
            boss_pool = [t for t in (minions + regulars) if t.power_cost <= budget + 0.2] or minions
        boss = r.choice(boss_pool)
        chosen_templates.append(boss)
        hp_scale = max(0.65, min(2.5, budget / max(0.5, boss.power_cost)))
    elif comp == "boss_guards":
        if budget >= 1.9:
            b_pool = bosses
        elif budget >= 1.35:
            b_pool = elites
        else:
            b_pool = regulars
        boss = r.choice([t for t in b_pool if t.power_cost <= budget * 1.15] or b_pool)
        chosen_templates.append(boss)
        remaining = budget - boss.power_cost
        guard_pool = minions + regulars + (elites if budget >= 3.0 else [])
        while remaining >= 0.45 and len(chosen_templates) < 6:
            slots_left = 6 - len(chosen_templates)
            avg_need = remaining / max(1, slots_left)
            cand_g = (elites + regulars) if (avg_need >= 1.25 and elites) else guard_pool
            affordable = [g for g in cand_g if g.power_cost <= remaining + 0.12]
            if not affordable:
                affordable = [g for g in guard_pool if g.power_cost <= remaining + 0.15]
            if not affordable:
                break
            pick = max(affordable, key=lambda x: x.power_cost) if (slots_left == 1 and remaining >= 1.1) else r.choice(affordable)
            chosen_templates.append(pick)
            remaining -= pick.power_cost
    elif comp == "horde":
        horde_pool = minions + [t for t in regulars if t.power_cost <= 1.05]
        remaining = budget
        while remaining >= 0.45 and len(chosen_templates) < 6:
            affordable = [t for t in (horde_pool or pool) if t.power_cost <= remaining + 0.10]
            if not affordable:
                break
            pick = r.choice(affordable)
            chosen_templates.append(pick)
            remaining -= pick.power_cost
        min_horde = 2 if budget < 1.3 else 3
        while len(chosen_templates) < min_horde and remaining >= 0.35:
            m_pick = r.choice(minions)
            chosen_templates.append(m_pick)
            remaining -= m_pick.power_cost
        if not chosen_templates:
            chosen_templates.append(r.choice(minions))
    else:  # squad
        if p_size == 1 and budget < 1.15:
            target_count = 1
        elif budget >= 4.5:
            target_count = 6
        else:
            target_count = max(2, min(6, 1 + p_size))
        remaining = budget
        while len(chosen_templates) < target_count and len(chosen_templates) < 6:
            slots_left = min(target_count, 6) - len(chosen_templates)
            avg_need = remaining / max(1, slots_left)
            if avg_need >= 1.4:
                cand_pool = elites + regulars
            elif avg_need >= 0.95:
                cand_pool = regulars + elites + minions
            else:
                cand_pool = minions + regulars
            affordable = [t for t in cand_pool if t.power_cost <= remaining + 0.10]
            if not affordable:
                affordable = [t for t in (minions + regulars + elites) if t.power_cost <= remaining + 0.15]
            if not affordable:
                if not chosen_templates:
                    chosen_templates.append(r.choice(minions))
                break
            pick = max(affordable, key=lambda x: x.power_cost) if (slots_left == 1 and remaining >= 1.1) else r.choice(affordable)
            chosen_templates.append(pick)
            remaining -= pick.power_cost
            if remaining < 0.35 and len(chosen_templates) >= 1:
                break
        while len(chosen_templates) < 6 and remaining >= 0.55:
            affordable = [t for t in (elites + regulars + minions) if t.power_cost <= remaining + 0.12]
            if not affordable:
                break
            pick = max(affordable, key=lambda x: x.power_cost) if len(chosen_templates) == 5 else r.choice(affordable)
            chosen_templates.append(pick)
            remaining -= pick.power_cost

    total_cost = sum(t.power_cost for t in chosen_templates)
    if total_cost > 0 and comp != "solo" and (total_cost < budget * 0.88 or total_cost > budget * 1.12):
        hp_scale = max(0.65, min(2.5, budget / total_cost))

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
                dead_ids = {pp.user_id for pp in state.participants if not pp.is_alive}
                if dead_ids:
                    for en in state.enemies:
                        if en.ping_vuln_owner_id in dead_ids and en.ping_vuln_cycles > 0:
                            en.ping_vuln_cycles -= 1
                            if en.ping_vuln_cycles <= 0:
                                en.ping_vuln_owner_id = None
            state.turn_pos = cand_pos
            new_tok = state.turn_order[cand_pos]
            if new_tok.startswith("p:"):
                np = _find_participant(state, int(new_tok[2:]))
                if np is not None:
                    for en in state.enemies:
                        if en.ping_vuln_owner_id == np.user_id and en.ping_vuln_cycles > 0:
                            en.ping_vuln_cycles -= 1
                            if en.ping_vuln_cycles <= 0:
                                en.ping_vuln_owner_id = None
                    np.in_cover = False
                    if np.knocked_down:
                        np.knocked_down = False
                        np.moved_this_turn = True
                        state.combat_log.append(
                            f"🧍 <b>{html.escape(np.name)}</b> поднимается на ноги (потрачено бесплатное перемещение)."
                        )
                    else:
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
                    if np.drone_kind == "med" and np.drone_hp > 0 and np.drone_charges > 0:
                        if np.suppressed:
                            np.drone_charges -= 1
                            np.suppressed = False
                            state.combat_log.append(
                                f"🛸 <b>{html.escape(np.drone_name)}</b> снимает Подавление с {html.escape(np.name)} до начала хода (ост. {np.drone_charges})."
                            )
                        elif np.hp < np.max_hp and not (np.in_mech and np.mech_hp > 0):
                            np.drone_charges -= 1
                            old_hp = np.hp
                            np.hp = min(np.max_hp, np.hp + 3)
                            bleed_updates.append((np.user_id, np.char_id, np.hp))
                            state.combat_log.append(
                                f"🛸 <b>{html.escape(np.drone_name)}</b> лечит {html.escape(np.name)} до начала хода (+{np.hp - old_hp} HP, ост. {np.drone_charges})."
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
            cov_bonus = max(0, 2 + inj.cover_bonus_pen)
            init_s = f" | ⚡ {p.initiative}" if p.initiative is not None else ""
            buff_s = f" | 💉 +{p.attack_buff} атк" if p.attack_buff else ""
            sup_s = " | ⚠️ Подавл." if p.suppressed else ""
            cov_s = f" | 🧱 Укрытие (+{cov_bonus})" if p.in_cover else ""
            kd_s = " | 🦶 Сбит" if p.knocked_down else ""
            jam_s = " | 💥 Клин" if p.jammed_weapons else ""
            ram_s = f" | 🧠 RAM {p.ram}/{p.max_ram}" if p.max_ram > 0 else ""
            mech_s = (
                f" | 🤖 {html.escape(p.mech_name)} ({p.mech_hp}/{p.mech_max_hp}HP, КЗ{effective_armor_kz(p.mech_kz, p.mech_pb, p.mech_max_pb)}, ПБ{p.mech_pb})"
                if p.in_mech and p.mech_hp > 0
                else ""
            )
            drone_s = (
                f" | 🛸 {html.escape(p.drone_name[:12])} ({p.drone_hp}HP, {p.drone_charges}зар.)"
                if p.drone_hp > 0
                else ""
            )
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
                f"{_format_part_armor_str(p)} | 🎯 Укл <b>{p.evasion}</b>{init_s}{mech_s}{ram_s}{drone_s}{buff_s}{sup_s}{cov_s}{kd_s}{jam_s}{en_s}{eff_s}{inj_s}"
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
            ("🤖 В мехе", f"{ENC_CB_PREFIX}joinmech:{state.encounter_id}"),
        ],
        [
            ("⚔️ Начать бой", f"{ENC_CB_PREFIX}start:{state.encounter_id}"),
        ],
    ]
    return "\n".join(lines), rows


def _render_hack_view(
    state: EncounterState, char_store: CharacterStore | None
) -> tuple[str, list[list[tuple[str, str]]]]:
    active_tok = _current_turn_token(state)
    uid = int(active_tok[2:]) if active_tok.startswith("p:") else 0
    p = _find_participant(state, uid)
    sel_e = state.enemies[state.selected_idx] if 0 <= state.selected_idx < len(state.enemies) else None
    dist = get_combat_distance(p.position, sel_e.position) if (p and sel_e) else 2
    lines = [
        f"📡 <b>Кибердека и скрипты</b> — {html.escape(p.name) if p else 'Хакер'}",
        f"🧠 RAM: <b>{p.ram if p else 0}/{p.max_ram if p else 0}</b> | 🎯 Цель: <b>{html.escape(sel_e.name) if sel_e else '—'}</b> (📏 {get_distance_label(dist)})",
        "",
    ]
    rows: list[list[tuple[str, str]]] = []
    if p is not None:
        for skey, (stitle, rcost, dmin, dmax, _, _, sdesc) in HACK_SCRIPTS.items():
            lines.append(f"• <b>{stitle}</b> (<code>{rcost} RAM</code>, <code>d{dmin}..d{dmax}</code>): {sdesc}")
            if p.ram >= rcost and dmin <= dist <= dmax:
                rows.append([(f"{stitle} (-{rcost} RAM)", f"{ENC_CB_PREFIX}hack:{state.encounter_id}:{skey}")])
        if not p.deck_reloaded and p.ram < p.max_ram:
            rows.append([("🔄 Перезагрузка деки (+2–3 RAM, 1 раз/бой)", f"{ENC_CB_PREFIX}deckrel:{state.encounter_id}")])
    rows.append([("⬅️ Назад к бою", f"{ENC_CB_PREFIX}view:{state.encounter_id}")])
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
    if state.view_mode == "hack":
        return _render_hack_view(state, char_store)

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
        weapons = _get_participant_weapons(char, ap)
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
                eff_auto_cost = (
                    (cur_w.auto_cost if is_lmg_weapon(cur_w) else min(cur_w.auto_cost, 6))
                    if cur_w.max_ammo > 0
                    else cur_w.auto_cost
                )
                if cur_w.allow_single and (cur_w.max_ammo <= 0 or cur_w.ammo >= 1):
                    lbl = "🎯 Выстрел (-1)" if cur_w.max_ammo > 0 else "🎯 Удар"
                    mode_row.append((lbl, f"{ENC_CB_PREFIX}atk:{state.encounter_id}:single"))
                    if not ap_inj.block_aim_head and cur_w.max_ammo > 0 and not is_shotgun_weapon(cur_w):
                        mode_row.append(("💀 В голову (-1)", f"{ENC_CB_PREFIX}atk:{state.encounter_id}:head"))
                if cur_w.allow_burst and cur_w.max_ammo > 0 and cur_w.ammo >= cur_w.burst_cost:
                    mode_row.append((f"💥 Очередь (-{cur_w.burst_cost})", f"{ENC_CB_PREFIX}atk:{state.encounter_id}:burst"))
                if cur_w.allow_auto and cur_w.max_ammo > 0 and cur_w.ammo >= eff_auto_cost:
                    mode_row.append((f"🔥 Авто (-{eff_auto_cost})", f"{ENC_CB_PREFIX}atk:{state.encounter_id}:auto"))
                    sel_e = state.enemies[state.selected_idx] if 0 <= state.selected_idx < len(state.enemies) else None
                    if sel_e is not None and any(
                        e.is_alive and e.idx != sel_e.idx and e.position == sel_e.position
                        for e in state.enemies
                    ):
                        mode_row.append((f"🔥 Веер 2ц (-{eff_auto_cost})", f"{ENC_CB_PREFIX}atk:{state.encounter_id}:auto_split"))
                if mode_row:
                    rows.append(mode_row)
            aux_row: list[tuple[str, str]] = []
            if cur_w.max_ammo > 0:
                aux_row.append(("🔄 Перезарядка", f"{ENC_CB_PREFIX}rel:{state.encounter_id}"))
            if not (ap is not None and ap.in_mech and ap.mech_class == "light_mech"):
                aux_row.append(("🧱 Укрытие", f"{ENC_CB_PREFIX}cover:{state.encounter_id}"))
            if ap is not None and ap.max_ram > 0:
                aux_row.append((f"📡 Взлом ({ap.ram})", f"{ENC_CB_PREFIX}hackmenu:{state.encounter_id}"))
            aux_row.append(("🎒 Подсумки", f"{ENC_CB_PREFIX}pouch:{state.encounter_id}"))
            aux_row.append(("⏭ Пасс", f"{ENC_CB_PREFIX}skip:{state.encounter_id}"))
            rows.append(aux_row[:2])
            if len(aux_row) > 2:
                rows.append(aux_row[2:4])
            if len(aux_row) > 4:
                rows.append(aux_row[4:])
            if ap is not None and not ap.moved_this_turn:
                move_row: list[tuple[str, str]] = []
                if ap.position > 0:
                    move_row.append(("⬆️ Вперёд", f"{ENC_CB_PREFIX}move:{state.encounter_id}:-1"))
                if ap.position < 2:
                    move_row.append(("⬇️ Назад", f"{ENC_CB_PREFIX}move:{state.encounter_id}:+1"))
                if move_row:
                    rows.append(move_row)
        else:
            no_wpn_row1: list[tuple[str, str]] = [("🥊 Удар вручную (1d4)", f"{ENC_CB_PREFIX}atk:{state.encounter_id}:single")]
            if not (ap is not None and ap.in_mech and ap.mech_class == "light_mech"):
                no_wpn_row1.append(("🧱 Укрытие", f"{ENC_CB_PREFIX}cover:{state.encounter_id}"))
            rows.append(no_wpn_row1)
            no_wpn_row2: list[tuple[str, str]] = []
            if ap is not None and ap.max_ram > 0:
                no_wpn_row2.append((f"📡 Взлом ({ap.ram})", f"{ENC_CB_PREFIX}hackmenu:{state.encounter_id}"))
            no_wpn_row2.append(("🎒 Подсумки", f"{ENC_CB_PREFIX}pouch:{state.encounter_id}"))
            no_wpn_row2.append(("⏭ Пропустить", f"{ENC_CB_PREFIX}skip:{state.encounter_id}"))
            rows.append(no_wpn_row2)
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


def _trigger_companion_drone(
    state: EncounterState,
    part: EncounterParticipant,
    char_store: CharacterStore | None,
    rng: random.Random | None = None,
) -> int:
    """Trigger equipped companion drone at end of owner's turn; returns kills."""
    if not part.is_alive or part.drone_hp <= 0 or part.drone_charges <= 0 or not part.drone_kind:
        return 0
    if part.drone_kind == "med":
        return 0  # Med-drone triggers at START of owner's turn to clear Suppression / heal before action
    r = rng or _ENC_RNG
    kills = 0

    alive_e = [e for e in state.enemies if e.is_alive]
    if not alive_e:
        return 0
    tgt = state.enemies[state.selected_idx] if (0 <= state.selected_idx < len(state.enemies) and state.enemies[state.selected_idx].is_alive) else alive_e[0]
    if part.drone_kind == "scout":
        if part.attack_buff > 0:
            return 0  # Do not stack or waste scout charge while +1 attack buff is already active
        part.drone_charges -= 1
        part.attack_buff += 1
        state.combat_log.append(
            f"🛸 <b>{html.escape(part.drone_name)}</b> подсвечивает {html.escape(tgt.name)} (+1 к след. атаке, ост. {part.drone_charges})."
        )
        return 0

    # Combat drone: 1d20+2 vs evasion -> -1 PB and 1-2 damage through KZ
    part.drone_charges -= 1
    atk = roll_expression("1d20+2", rng=r)
    if atk.is_d20_crit or (not atk.is_d20_fumble and atk.total >= tgt.evasion):
        dmg = r.randint(1, 2)
        if tgt.armor_durability > 0:
            tgt.armor_durability = max(0, tgt.armor_durability - 1)
        tgt.hp = max(0, tgt.hp - dmg)
        state.combat_log.append(
            f"🛸 <b>{html.escape(part.drone_name)}</b> → {html.escape(tgt.name)}: {atk.total}≥{tgt.evasion}, -{dmg} HP сквозь КЗ, -1 ПБ (ост. {part.drone_charges})."
        )
        if not tgt.is_alive:
            kills += 1
            state.combat_log.append(f"💀 <b>{html.escape(tgt.name)}</b> убит дроном!")
    else:
        state.combat_log.append(
            f"🛸 <b>{html.escape(part.drone_name)}</b> → {html.escape(tgt.name)}: {atk.total}&lt;{tgt.evasion}, промах (ост. {part.drone_charges})."
        )
    return kills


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
                ("enemies_customized", "INTEGER NOT NULL DEFAULT 0"),
                ("applied_mech_bonus", "REAL NOT NULL DEFAULT 0.0"),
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
            enemies_customized=bool(row["enemies_customized"]) if "enemies_customized" in keys else False,
            applied_mech_bonus=float(row["applied_mech_bonus"] or 0.0) if "applied_mech_bonus" in keys else 0.0,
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
                view_mode = ?, add_faction = ?, round_num = ?, enemies_customized = ?,
                applied_mech_bonus = ?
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
                1 if state.enemies_customized else 0,
                float(state.applied_mech_bonus),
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
            mech_bonus = sum(
                (0.3 if p.mech_class == "exo" else (0.5 if p.mech_class == "suit" else 0.8))
                for p in state.participants
                if p.in_mech
            )
            resolved_faction, enemies = generate_encounter(
                difficulty=state.difficulty,
                party_size=state.party_size,
                faction=state.faction,
                composition=state.composition,
                rng=rng,
                mech_budget_bonus=mech_bonus,
            )
            state.resolved_faction = resolved_faction
            state.enemies = enemies
            state.selected_idx = 0
            state.enemies_customized = False
            state.applied_mech_bonus = float(mech_bonus)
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
            state.enemies_customized = True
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
            state.enemies_customized = True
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
        self, encounter_id: str, user_id: int, char_store: CharacterStore, in_mech: bool = False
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
            if existing_idx >= 0 and not in_mech:
                left = state.participants.pop(existing_idx)
                state.combat_log.append(f"🚪 <b>{html.escape(left.name)}</b> вышел из боя.")
                alert = f"🚪 {left.name} вышел из боя"
            else:
                if char is None:
                    conn.execute("ROLLBACK")
                    return False, "Сначала создайте персонажа (/newchar в ЛС)!", None, None
                if char.hp <= 0:
                    conn.execute("ROLLBACK")
                    return False, "⚠️ У персонажа 0 HP! Вылечите его перед входом в бой.", None, None
                if in_mech:
                    eff_mech = get_mech_effective_stats(char)
                    if eff_mech is None or int(eff_mech["hp"]) <= 0:
                        conn.execute("ROLLBACK")
                        return False, "У персонажа нет целого меха/экзоскелета!", None, None
                    if existing_idx >= 0 and state.participants[existing_idx].in_mech:
                        left = state.participants.pop(existing_idx)
                        state.combat_log.append(f"🚪 <b>{html.escape(left.name)}</b> вышел из боя.")
                        alert = f"🚪 {left.name} вышел из боя"
                    else:
                        if existing_idx >= 0:
                            state.participants.pop(existing_idx)
                        part = _participant_from_char(user_id, char, position=0, in_mech=True)
                        state.participants.append(part)
                        state.combat_log.append(
                            f"🤖 <b>{html.escape(part.name)}</b> вступает в бой в «{html.escape(part.mech_name)}»!"
                        )
                        alert = f"🤖 {part.name} в мехе!"
                else:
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

            r_start = rng or _ENC_RNG
            mech_bonus = sum(
                (0.3 if p.mech_class == "exo" else (0.5 if p.mech_class == "suit" else 0.8))
                for p in state.participants
                if p.in_mech
            )
            mech_delta = max(0.0, float(mech_bonus) - float(state.applied_mech_bonus))
            if not state.enemies_customized and mech_delta >= 0.3 and len(state.enemies) < 8:
                _, f_pool = _pick_faction_pool(state.resolved_faction, r_start)
                rem = mech_delta
                added_names: list[str] = []
                while rem >= 0.3 and len(state.enemies) < 8:
                    cands = [t for t in f_pool if t.power_cost <= rem + 0.35]
                    if not cands and not added_names and f_pool:
                        min_cost = min(t.power_cost for t in f_pool)
                        cands = [t for t in f_pool if t.power_cost <= min_cost + 0.1]
                    if not cands:
                        break
                    pick = r_start.choice(cands)
                    new_e = _instantiate_enemy(pick, len(state.enemies), 1.0, r_start)
                    state.enemies.append(new_e)
                    added_names.append(new_e.name)
                    rem -= pick.power_cost
                    if rem < 0.55:
                        break
                state.applied_mech_bonus = float(mech_bonus)
                if added_names:
                    state.combat_log.append(
                        f"🤖 Подкрепление врагов под технику отряда: {', '.join(html.escape(n) for n in added_names)}."
                    )

            order_entries: list[tuple[int, int, str]] = []
            for p_idx, p in enumerate(state.participants):
                if p.user_id in refreshed_chars:
                    p = _participant_from_char(
                        p.user_id,
                        refreshed_chars[p.user_id],
                        position=p.position,
                        moved_this_turn=False,
                        in_mech=p.in_mech,
                    )
                    state.participants[p_idx] = p
                inj = get_injury_debuffs(p.injuries)
                eff_max_e = max(5, p.max_energy - inj.max_energy_pen)
                _, _, _, en_init_pen = get_energy_debuffs(min(p.energy, eff_max_e), eff_max_e)
                eff_rea = p.mech_rea if (p.in_mech and p.mech_hp > 0) else p.reaction
                init_mod = min(COMBAT_REACTION_CAP, eff_rea) + en_init_pen + p.effect_init + inj.init_pen + p.mech_init_bonus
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

        weapons = _get_participant_weapons(char, p)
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

        is_melee = weapon is None or weapon.max_ammo <= 0
        is_split_auto = mode == "auto_split"
        eff_mode = "auto" if is_split_auto else mode

        inj = get_injury_debuffs(char.injuries)
        if eff_mode == "head":
            if is_melee or is_shotgun_weapon(weapon):
                return False, "⚠️ Прицел в голову недоступен для дробовиков и ближнего боя.", None, None
            if inj.block_aim_head:
                return False, "⚠️ Травма глаз или пальцев не позволяет целиться в голову!", None, None

        if eff_mode == "burst":
            cost = weapon.burst_cost if weapon else 3
            mode_mod = -1
            shots = 1
            dmg_expr = boost_burst_damage_expr(base_dmg_expr)
            mode_name = "Очередь"
        elif eff_mode == "auto":
            is_lmg = is_lmg_weapon(weapon)
            shots = 4 if is_lmg else 3
            cost = (weapon.auto_cost if is_lmg else min(weapon.auto_cost, 6)) if weapon else (8 if is_lmg else 6)
            mode_mod = -2
            dmg_expr = base_dmg_expr
            mode_name = "Авто (2 цели)" if is_split_auto else "Авто"
        elif eff_mode == "head":
            cost = 1 if (weapon and weapon.max_ammo > 0) else 0
            mode_mod = -5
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
            if weapon.ammo < cost:
                return False, f"⚠️ Недостаточно патронов ({weapon.ammo}/{cost})!", None, None
            if eff_mode != "auto" and eq_idx >= 0:
                ok_ammo, msg_ammo, updated_char, _ = char_store.spend_weapon_ammo(
                    user_id, p.char_id, eq_idx, cost
                )
                if not ok_ammo or updated_char is None:
                    return False, msg_ammo, None, None

        sel_idx_pre = state.selected_idx
        if not (0 <= sel_idx_pre < len(state.enemies)) or not state.enemies[sel_idx_pre].is_alive:
            sel_idx_pre = next((e.idx for e in state.enemies if e.is_alive), sel_idx_pre)
        target_pre = state.enemies[sel_idx_pre] if 0 <= sel_idx_pre < len(state.enemies) else None
        dist_val = get_combat_distance(p.position, target_pre.position if target_pre else 1)
        if is_melee and target_pre is not None:
            enemy_has_front = any(e.is_alive and e.position < target_pre.position for e in state.enemies)
            can_reach_rear = p.position == 0 and not enemy_has_front
            if (target_pre.position > 0 and enemy_has_front) or (dist_val >= 2 and not can_reach_rear):
                return (
                    False,
                    "⚠️ Врага прикрывает Авангард/передняя линия или цель слишком далеко для ближнего боя! Подойдите вперёд.",
                    None,
                    None,
                )
            if can_reach_rear and dist_val >= 2:
                dist_val = 1
        dist_mod = get_weapon_distance_mod(weapon, dist_val)
        if dist_mod < 0 and p.dist_fix > 0:
            dist_mod = min(0, dist_mod + p.dist_fix)
        in_live_mech = p.in_mech and p.mech_hp > 0
        reaction = min(COMBAT_REACTION_CAP, p.mech_rea if in_live_mech else char.stats.get("Реакция", 0))
        strength = p.mech_str if in_live_mech else get_effective_strength(char)
        if is_lmg_weapon(weapon) and strength >= 3 and dist_val == 0:
            dist_mod = -1  # Strong operator controls LMG recoil at point-blank (-1 instead of -2)
        if is_shotgun_weapon(weapon) and dist_val == 0:
            dmg_expr = apply_damage_bonus(dmg_expr, 2)
        elif is_sniper_weapon(weapon) and dist_val <= 1:
            dmg_expr = apply_damage_bonus(dmg_expr, -2)

        if is_melee:
            base_stat_atk = strength if is_heavy_melee_weapon(weapon) else max(reaction, strength)
            base_str = max(0, strength) // 2 if inj.halve_melee_str else max(0, strength)
            melee_dmg_bonus = base_str + inj.melee_dmg_pen
        else:
            base_stat_atk = reaction
            melee_dmg_bonus = 0
        sup_pen = (-2 + inj.suppress_extra_pen) if p.suppressed else 0
        eff_max_e = get_effective_max_energy(char)
        _, en_atk_pen, _, _ = get_energy_debuffs(min(char.energy, eff_max_e), eff_max_e)
        eff_atk, _, _, _ = get_active_effects_totals(char)
        two_hand_pen = (inj.two_handed_atk_pen if is_two_handed_weapon(weapon) else 0) if eq_idx >= 0 else 0
        if eff_mode == "auto" and is_lmg_weapon(weapon):
            heavy_str_pen = -1 if strength <= 0 else 0
        else:
            heavy_str_pen = -1 if (strength < 0 and is_two_handed_weapon(weapon)) else 0
        aim_h_pen = inj.aim_head_pen if eff_mode == "head" else 0
        first_atk_b = p.first_atk_bonus if (p.first_atk_bonus > 0 and p.first_atk_used_round != state.round_num) else 0
        mech_atk_b = p.mech_atk_bonus if in_live_mech else 0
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
            + first_atk_b
            + mech_atk_b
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
            second_target = (
                next(
                    (
                        e
                        for e in state.enemies
                        if e.is_alive and e.idx != target.idx and e.position == target.position
                    ),
                    None,
                )
                if is_split_auto
                else None
            )

            shot_notes: list[str] = []
            total_hp_dmg = 0
            total_pb_loss = 0
            hits = 0
            misfired = False
            shots_done = 0
            bullets_fired = 0
            crits_done = 0
            misfires_done = 0
            kills_done = 0
            r_gen = rng or _ENC_RNG
            alive_enemies_cnt = sum(1 for x in state.enemies if x.is_alive)
            shots_by_target: dict[int, int] = {}
            killed_targets: list[EncounterEnemy] = []

            for s_i in range(shots):
                cur_t = target if (second_target is None or s_i % 2 == 0 or not second_target.is_alive) else second_target
                if not cur_t.is_alive:
                    cur_t = second_target if (second_target is not None and second_target.is_alive) else target
                if not cur_t.is_alive:
                    break
                cur_eva = cur_t.evasion + (
                    1 if ("укрытия" in cur_t.trait.lower() and alive_enemies_cnt > 1) else 0
                )
                shots_done += 1
                atk_res = roll_expression(atk_expr, rng=rng)
                hand_jam = (
                    eq_idx >= 0
                    and weapon is not None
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
                bullets_fired += 1
                shots_by_target[cur_t.idx] = shots_by_target.get(cur_t.idx, 0) + 1
                if atk_res.is_d20_crit:
                    crits_done += 1
                hit = atk_res.is_d20_crit or (not atk_res.is_d20_fumble and atk_res.total >= cur_eva)
                t_prefix = f"[{cur_t.name}] " if second_target is not None else ""
                if hit:
                    hits += 1
                    dmg_val = max(1, roll_expression(dmg_expr, rng=rng).total + melee_dmg_bonus)
                    if atk_res.is_d20_crit:
                        dmg_val += 2
                    kz_used = cur_t.effective_kz
                    if eff_mode == "head" and not _is_mechanical_enemy(cur_t):
                        eff_override_kz = max(0, kz_used - 1)
                    elif eq_idx == -2 and part.mech_weapon_key == "mw_emitter":
                        eff_override_kz = max(0, kz_used - 2)
                    elif is_melee:
                        melee_ignore = 2 if is_heavy_melee_weapon(weapon) else 1
                        eff_override_kz = max(0, kz_used - melee_ignore)
                    else:
                        eff_override_kz = kz_used
                    if atk_res.is_d20_crit and eff_override_kz > 0:
                        eff_override_kz = max(1, eff_override_kz // 2)
                    ares = resolve_armor_hit(
                        dmg_val,
                        eff_override_kz,
                        cur_t.armor_durability,
                        cur_t.max_armor_durability,
                    )
                    dur_loss = 0 if (ares.ricochet and "гасит" in cur_t.trait.lower()) else ares.durability_loss
                    pb_loss = dur_loss + (1 if eff_mode == "burst" and cur_t.armor_durability > 0 else 0)
                    cur_t.armor_durability = max(0, cur_t.armor_durability - pb_loss)
                    was_alive = cur_t.is_alive
                    cur_t.hp = max(0, cur_t.hp - ares.hp_damage)
                    if was_alive and not cur_t.is_alive:
                        killed_targets.append(cur_t)
                    total_hp_dmg += ares.hp_damage
                    total_pb_loss += pb_loss
                    crit_tag = "💥КРИТ " if atk_res.is_d20_crit else ""
                    if ares.ricochet:
                        shot_notes.append(f"{t_prefix}{crit_tag}{atk_res.total}≥{cur_eva}: рикошет")
                    else:
                        shot_notes.append(f"{t_prefix}{crit_tag}{atk_res.total}≥{cur_eva}: -{ares.hp_damage}HP")
                else:
                    if eff_mode == "auto" and not atk_res.is_d20_fumble and cur_t.armor_durability > 0:
                        cur_t.armor_durability = max(0, cur_t.armor_durability - 1)
                        total_pb_loss += 1
                    shot_notes.append(f"{t_prefix}{atk_res.total}&lt;{cur_eva}: промах")

            if eff_mode == "auto" and bullets_fired > 0:
                if second_target is None:
                    if target.is_alive:
                        target.suppressed = True
                else:
                    # Main target is suppressed if hit by >=1 shot; LMG (4 shots, 2+2) can suppress both on >=2 shots each
                    if target.is_alive and shots_by_target.get(target.idx, 0) > 0:
                        target.suppressed = True
                    if (
                        is_lmg_weapon(weapon)
                        and second_target.is_alive
                        and shots_by_target.get(second_target.idx, 0) >= 2
                    ):
                        second_target.suppressed = True

            auto_ammo_to_spend = 0
            ammo_note = ""
            if eff_mode == "auto" and weapon is not None and weapon.max_ammo > 0 and cost > 0:
                per_shot = max(1, cost // max(1, shots))
                auto_ammo_to_spend = min(cost, bullets_fired * per_shot + (1 if misfired else 0))
                if auto_ammo_to_spend < cost:
                    ammo_note = f" (патр. -{auto_ammo_to_spend}/{cost})"

            pb_info = f", -ПБ {total_pb_loss}" if total_pb_loss > 0 else ""
            tgt_label = (
                f"{html.escape(target.name)} + {html.escape(second_target.name)}"
                if second_target is not None
                else html.escape(target.name)
            )
            state.combat_log.append(
                f"🔫 <b>{html.escape(part.name)}</b> [{mode_name} • {html.escape(w_name)}] → "
                f"<b>{tgt_label}</b>: " + ", ".join(shot_notes) + pb_info + ammo_note
            )
            for kt in killed_targets:
                kills_done += 1
                state.combat_log.append(f"💀 <b>{html.escape(kt.name)}</b> убит!")
            if eq_idx == -2 and weapon is not None and weapon.max_ammo > 0 and cost > 0:
                spent_m = auto_ammo_to_spend if eff_mode == "auto" else cost
                part.mech_ammo = max(0, part.mech_ammo - spent_m)
            if first_atk_b > 0:
                part.first_atk_used_round = state.round_num
            kills_done += _trigger_companion_drone(state, part, char_store, r_gen)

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
            text, kb = None, None
        finally:
            conn.close()
        if eff_mode == "auto" and auto_ammo_to_spend > 0 and eq_idx >= 0:
            char_store.spend_weapon_ammo(user_id, p.char_id, eq_idx, auto_ammo_to_spend)
        fresh_state = self.get_encounter(encounter_id) or state
        text, kb = render_encounter_message(fresh_state, char_store)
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
        weapons = _get_participant_weapons(char, p)
        if not weapons:
            return False, "Нет оружия в снаряжении.", None, None
        eq_idx, w = weapons[min(state.selected_weapon_idx, len(weapons) - 1)]
        if eq_idx == -2:
            if p.mech_max_ammo <= 0:
                return False, "Это оружие не требует перезарядки.", None, None
            if p.mech_ammo >= p.mech_max_ammo and eq_idx not in p.jammed_weapons:
                return False, f"{w.name} уже полностью заряжено.", None, None
            msg = f"{w.name}: батарея/лента перезаряжена ({p.mech_max_ammo}/{p.mech_max_ammo})."
        else:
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
            if part is not None and eq_idx == -2:
                part.mech_ammo = part.mech_max_ammo
            if part is not None and eq_idx in part.jammed_weapons:
                part.jammed_weapons = tuple(j for j in part.jammed_weapons if j != eq_idx)
            if part is not None:
                part.suppressed = False
                _trigger_companion_drone(state, part, char_store, _ENC_RNG)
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
            if p.in_mech and p.mech_hp > 0 and p.mech_class == "light_mech":
                conn.execute("ROLLBACK")
                return False, "🤖 Лёгкий мех не может занимать укрытие!", None, None
            cov_bonus = max(0, 2 + get_injury_debuffs(p.injuries).cover_bonus_pen)
            p.in_cover = True
            p.suppressed = False
            state.combat_log.append(
                f"🧱 <b>{html.escape(p.name)}</b> занимает укрытие (+{cov_bonus} к уклонению до след. хода)."
            )
            _trigger_companion_drone(state, p, char_store, _ENC_RNG)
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
        weapons = _get_participant_weapons(char, p)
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
                part.suppressed = False
                _trigger_companion_drone(state, part, char_store, _ENC_RNG)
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
            if part_idx >= 0:
                state.participants[part_idx].suppressed = False
                grenade_kills += _trigger_companion_drone(state, state.participants[part_idx], char_store, rng)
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

    def reload_deck(
        self,
        encounter_id: str,
        user_id: int,
        char_store: CharacterStore,
        rng: random.Random | None = None,
    ) -> tuple[bool, str, str | None, list[list[tuple[str, str]]] | None]:
        r = rng or _ENC_RNG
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
            if p is None or p.max_ram <= 0:
                conn.execute("ROLLBACK")
                return False, "У персонажа нет кибердеки.", None, None
            if p.deck_reloaded:
                conn.execute("ROLLBACK")
                return False, "Перезагрузка деки доступна только 1 раз за бой.", None, None
            gain = r.randint(2, 3)
            old_r = p.ram
            p.ram = min(p.max_ram, p.ram + gain)
            p.deck_reloaded = True
            p.suppressed = False
            state.view_mode = "main"
            state.combat_log.append(
                f"🔄 <b>{html.escape(p.name)}</b> перезагружает деку (+{p.ram - old_r} RAM → {p.ram}/{p.max_ram})."
            )
            _trigger_companion_drone(state, p, char_store, r)
            bleed_updates = _advance_turn_and_check_victory(state)
            self._save_state(conn, state)
            conn.execute("COMMIT")
            _apply_bleed_updates(char_store, bleed_updates)
            text, kb = render_encounter_message(state, char_store)
            return True, f"🔄 Дека перезагружена (+{p.ram - old_r} RAM)!", text, kb
        finally:
            conn.close()

    def hack_enemy(
        self,
        encounter_id: str,
        user_id: int,
        script_key: str,
        char_store: CharacterStore,
        rng: random.Random | None = None,
    ) -> tuple[bool, str, str | None, list[list[tuple[str, str]]] | None]:
        meta = HACK_SCRIPTS.get(script_key)
        if meta is None:
            return False, "Неизвестный скрипт.", None, None
        stitle, rcost, dmin, dmax, sl_mod, needs_tech, _ = meta
        r = rng or _ENC_RNG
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
            if p is None or p.max_ram <= 0:
                conn.execute("ROLLBACK")
                return False, "У персонажа нет кибердеки.", None, None
            if p.ram < rcost:
                conn.execute("ROLLBACK")
                return False, f"Недостаточно RAM ({p.ram}/{rcost}).", None, None
            char = char_store.get_character(user_id, p.char_id)
            if char is None:
                conn.execute("ROLLBACK")
                return False, "Персонаж не найден.", None, None
            t_idx = state.selected_idx
            if not (0 <= t_idx < len(state.enemies)) or not state.enemies[t_idx].is_alive:
                conn.execute("ROLLBACK")
                return False, "Выберите живую цель.", None, None
            tgt = state.enemies[t_idx]
            dist = get_combat_distance(p.position, tgt.position)
            if not (dmin <= dist <= dmax):
                conn.execute("ROLLBACK")
                return False, f"Цель вне дистанции скрипта (d{dist}, нужно d{dmin}..d{dmax}).", None, None
            is_tech = _is_mechanical_enemy(tgt)
            is_cyborg = _is_cyborg_enemy(tgt)
            if script_key == "short_circuit":
                if not (is_tech or is_cyborg):
                    conn.execute("ROLLBACK")
                    return False, "Замыкание работает только по технике, дронам, мехам или киборгам.", None, None
            elif needs_tech and not is_tech:
                conn.execute("ROLLBACK")
                return False, "Этот скрипт работает только по технике/дронам/мехам.", None, None
            if script_key == "hijack" and tgt.role == "boss":
                conn.execute("ROLLBACK")
                return False, "Ледокол-защита босса блокирует Перехват!", None, None
            if script_key == "hijack" and tgt.hijack_used:
                conn.execute("ROLLBACK")
                return False, "Перехват уже применялся к этой цели в этом бою.", None, None

            base_sl = 14 if ("мех" in tgt.name.lower() or tgt.role == "boss") else (11 if is_tech else 13)
            sl = base_sl + sl_mod
            h_inj = get_injury_debuffs(char.injuries)
            h_sup = (-2 + h_inj.suppress_extra_pen) if p.suppressed else 0
            int_mod = get_effective_intellect(char) + p.deck_bonus + h_sup
            roll = roll_expression(f"1d20{int_mod:+d}" if int_mod != 0 else "1d20", rng=r)
            p.ram = max(0, p.ram - rcost)
            state.view_mode = "main"

            if roll.is_d20_fumble or (not roll.is_d20_crit and roll.total < sl):
                fb_note = ""
                if roll.is_d20_fumble:
                    p.ram = max(0, p.ram - 1)
                    p.suppressed = True  # Survives until end of hacker's NEXT turn
                    fb_note = " 💥 Обратная связь: -1 RAM и Подавление!"
                else:
                    p.suppressed = False
                state.combat_log.append(
                    f"📡 <b>{html.escape(p.name)}</b> [{stitle}] → {html.escape(tgt.name)}: провал {roll.total}&lt;СЛ {sl}.{fb_note}"
                )
                alert = f"❌ Взлом провален ({roll.total}<СЛ {sl})"
            else:
                p.suppressed = False
                crit = roll.is_d20_crit
                if script_key == "short_circuit":
                    expr = ("3d4" if is_tech else "2d4") if crit else ("2d4" if is_tech else "1d4+1")
                    dmg = roll_expression(expr, rng=r).total
                    tgt.hp = max(0, tgt.hp - dmg)
                    if crit:
                        tgt.suppressed = True
                    eff_msg = f"-{dmg} HP сквозь КЗ" + (" + Подавление" if crit else "")
                elif script_key == "optic_jam":
                    tgt.suppressed = True
                    tgt.optic_jammed = True
                    is_melee_e = _is_melee_enemy_text(tgt.name.lower(), tgt.trait.lower())
                    if crit and not is_melee_e:
                        tgt.jammed = True
                    jam_note = " + 💥 Клин/сбой систем!" if (crit and not is_melee_e) else ""
                    eff_msg = "Подавление (-2 атк), срыв укрытия/уклонения" + jam_note
                elif script_key == "ping_vuln":
                    tgt.ping_vuln_owner_id = p.user_id
                    tgt.ping_vuln_cycles = 2 if crit else 1
                    eff_msg = f"-2 укл, -1 КЗ ({'2 цикла' if crit else 'до след. хода'})"
                else:  # hijack
                    tgt.hijack_used = True
                    tgt.hijacked_turns = 2 if crit else 1
                    eff_msg = f"перехвачен на {tgt.hijacked_turns} ход(а)!"
                state.combat_log.append(
                    f"📡 <b>{html.escape(p.name)}</b> [{stitle}] → <b>{html.escape(tgt.name)}</b> ({roll.total}≥СЛ {sl}): {eff_msg}"
                )
                if not tgt.is_alive:
                    state.combat_log.append(f"💀 <b>{html.escape(tgt.name)}</b> уничтожен взломом!")
                    char_store.increment_combat_stats(user_id, p.char_id, kills=1)
                alert = f"📡 Успех: {eff_msg}"

            kills_d = _trigger_companion_drone(state, p, char_store, r)
            if kills_d > 0:
                char_store.increment_combat_stats(user_id, p.char_id, kills=kills_d)
            bleed_updates = _advance_turn_and_check_victory(state)
            self._save_state(conn, state)
            conn.execute("COMMIT")
            _apply_bleed_updates(char_store, bleed_updates)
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

        # 0. Hijacked enemy attacks a random alive ally instead of players
        if enemy.hijacked_turns > 0:
            allies = [e for e in state.enemies if e.is_alive and e.idx != enemy.idx]
            conn = self._connect()
            try:
                conn.execute("BEGIN IMMEDIATE")
                row = conn.execute("SELECT * FROM encounters WHERE encounter_id = ?", (encounter_id,)).fetchone()
                if row is None:
                    conn.execute("ROLLBACK")
                    return False, "Бой не найден.", None, None
                state = self._row_to_state(row)
                cur_e = state.enemies[e_idx]
                cur_e.hijacked_turns = max(0, cur_e.hijacked_turns - 1)
                cur_e.suppressed = False
                cur_e.optic_jammed = False
                if allies:
                    ally = r.choice(allies)
                    t_ally = state.enemies[ally.idx]
                    atk_r = roll_expression(cur_e.attack_expr, rng=r)
                    if atk_r.is_d20_crit or (not atk_r.is_d20_fumble and atk_r.total >= t_ally.evasion):
                        dmg_v = max(1, roll_expression(cur_e.damage_expr, rng=r).total)
                        ares = resolve_armor_hit(dmg_v, t_ally.effective_kz, t_ally.armor_durability, t_ally.max_armor_durability)
                        t_ally.armor_durability = ares.new_durability
                        t_ally.hp = max(0, t_ally.hp - ares.hp_damage)
                        state.combat_log.append(
                            f"🤖 <b>{html.escape(cur_e.name)}</b> (взломан!) бьёт {html.escape(t_ally.name)}: -{ares.hp_damage} HP!"
                        )
                    else:
                        state.combat_log.append(
                            f"🤖 <b>{html.escape(cur_e.name)}</b> (взломан!) промахивается по {html.escape(t_ally.name)}."
                        )
                else:
                    state.combat_log.append(f"🤖 <b>{html.escape(cur_e.name)}</b> сбоит от перехвата (пропуск хода).")
                bleed_updates = _advance_turn_and_check_victory(state)
                self._save_state(conn, state)
                conn.execute("COMMIT")
                _apply_bleed_updates(char_store, bleed_updates)
                text, kb = render_encounter_message(state, char_store)
                return True, f"🤖 {enemy.name} перехвачен!", text, kb
            finally:
                conn.close()

        # 0a. Jammed enemy spends 1 turn unjamming / clearing critical glitch
        if enemy.jammed:
            conn = self._connect()
            try:
                conn.execute("BEGIN IMMEDIATE")
                row = conn.execute("SELECT * FROM encounters WHERE encounter_id = ?", (encounter_id,)).fetchone()
                if row is None:
                    conn.execute("ROLLBACK")
                    return False, "Бой не найден.", None, None
                state = self._row_to_state(row)
                cur_e = state.enemies[e_idx]
                cur_e.jammed = False
                cur_e.suppressed = False
                cur_e.optic_jammed = False
                state.combat_log.append(
                    f"🔧 <b>{html.escape(cur_e.name)}</b> тратит ход на устранение клина/сбоя систем."
                )
                bleed_updates = _advance_turn_and_check_victory(state)
                self._save_state(conn, state)
                conn.execute("COMMIT")
                _apply_bleed_updates(char_store, bleed_updates)
                text, kb = render_encounter_message(state, char_store)
                return True, f"🔧 {enemy.name} устраняет клин!", text, kb
            finally:
                conn.close()

        # 0b. EW Operator hacking AI (merc_ew)
        if enemy.ram > 0 and ("рэб" in low_ename or "рэб" in low_trait):
            cyborg_or_mech = [p for p in alive_players if (p.in_mech and p.mech_hp > 0) or p.implant_count >= 2]
            use_sc = enemy.ram >= 2 and bool(cyborg_or_mech)
            htgt = r.choice(cyborg_or_mech) if use_sc else r.choice(alive_players)
            new_ew_pos = enemy.position
            if use_sc and get_combat_distance(new_ew_pos, htgt.position) > 3:
                if new_ew_pos > 0:
                    new_ew_pos -= 1
                else:
                    use_sc = False
            in_live_m = htgt.in_mech and htgt.mech_hp > 0
            sl_base = (14 + htgt.mech_hack_sl) if in_live_m else (13 - htgt.implant_count)
            hroll = roll_expression("1d20+3", rng=r)
            conn = self._connect()
            try:
                conn.execute("BEGIN IMMEDIATE")
                row = conn.execute("SELECT * FROM encounters WHERE encounter_id = ?", (encounter_id,)).fetchone()
                if row is None:
                    conn.execute("ROLLBACK")
                    return False, "Бой не найден.", None, None
                state = self._row_to_state(row)
                cur_e = state.enemies[e_idx]
                cur_e.position = new_ew_pos
                cur_e.ram = max(0, cur_e.ram - (2 if use_sc else 1))
                cur_e.suppressed = False
                cur_e.optic_jammed = False
                hp_idx = next((i for i, pp in enumerate(state.participants) if pp.user_id == htgt.user_id), -1)
                if hroll.is_d20_fumble or (not hroll.is_d20_crit and hroll.total < sl_base):
                    state.combat_log.append(
                        f"📡 <b>{html.escape(cur_e.name)}</b> взламывает {html.escape(htgt.name)}: провал ({hroll.total}&lt;СЛ {sl_base})."
                    )
                elif hp_idx >= 0:
                    tp = state.participants[hp_idx]
                    if use_sc:
                        is_m = tp.in_mech and tp.mech_hp > 0
                        hdmg = roll_expression("2d4" if is_m else "1d4+1", rng=r).total
                        if is_m and tp.mech_anti_emp > 0:
                            hdmg = max(1, hdmg // 2)
                        if is_m:
                            tp.mech_hp = max(0, tp.mech_hp - hdmg)
                            if tp.mech_hp <= 0:
                                tp.in_mech = False
                                tp.suppressed = True
                                char_store.set_mech_hp_pb(tp.user_id, tp.char_id, 0, 0)
                            else:
                                char_store.set_mech_hp_pb(tp.user_id, tp.char_id, tp.mech_hp, tp.mech_pb)
                        else:
                            tp.hp = max(0, tp.hp - hdmg)
                            char_store.update_field(tp.user_id, tp.char_id, "hp", tp.hp)
                        state.combat_log.append(
                            f"📡 <b>{html.escape(cur_e.name)}</b> [Замыкание] → <b>{html.escape(tp.name)}</b> ({hroll.total}≥СЛ {sl_base}): -{hdmg} HP сквозь КЗ!"
                        )
                    else:
                        tp.suppressed = True
                        tp.in_cover = False
                        state.combat_log.append(
                            f"📡 <b>{html.escape(cur_e.name)}</b> [Сбой оптики] → <b>{html.escape(tp.name)}</b> ({hroll.total}≥СЛ {sl_base}): Подавление и срыв укрытия!"
                        )
                bleed_updates = _advance_turn_and_check_victory(state)
                self._save_state(conn, state)
                conn.execute("COMMIT")
                _apply_bleed_updates(char_store, bleed_updates)
                text, kb = render_encounter_message(state, char_store)
                return True, f"📡 Ход {enemy.name} выполнен!", text, kb
            finally:
                conn.close()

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

        # 2. Automated Sapper trait: throws Frag (2d6) or EMP if party has Mech or Cyborg (>=2 implants)
        if not enemy.trait_used and ("сапёр" in low_ename or "гранат" in low_trait):
            g_targets = alive_players[:2]
            use_emp_sapper = any((gp.in_mech and gp.mech_hp > 0) or gp.implant_count >= 2 for gp in alive_players)
            g_results: dict[int, tuple[Character | None, str]] = {}
            emp_notes: dict[int, str] = {}
            if not use_emp_sapper:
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
                state.enemies[e_idx].optic_jammed = False
                state.enemies[e_idx].trait_used = True
                g_notes: list[str] = []
                for pi, pp in enumerate(state.participants):
                    if use_emp_sapper and pp.user_id in {gp.user_id for gp in g_targets}:
                        if pp.in_mech and pp.mech_hp > 0:
                            edmg = roll_expression("3d4", rng=r).total
                            if pp.mech_anti_emp > 0:
                                edmg = max(1, edmg // 2)
                            pp.mech_hp = max(0, pp.mech_hp - edmg)
                            pp.suppressed = True
                            if pp.mech_hp <= 0:
                                pp.in_mech = False
                                char_store.set_mech_hp_pb(pp.user_id, pp.char_id, 0, 0)
                                g_notes.append(f"{html.escape(pp.name)}: ⚡-{edmg} меху (РАЗРУШЕН!)")
                            else:
                                char_store.set_mech_hp_pb(pp.user_id, pp.char_id, pp.mech_hp, pp.mech_pb)
                                g_notes.append(f"{html.escape(pp.name)}: ⚡-{edmg} меху")
                        elif pp.implant_count >= 2:
                            edmg = roll_expression("1d6", rng=r).total
                            burn = r.randint(1, 2) if pp.ram > 0 else 0
                            pp.ram = max(0, pp.ram - burn)
                            pp.hp = max(0, pp.hp - edmg)
                            pp.suppressed = True
                            char_store.update_field(pp.user_id, pp.char_id, "hp", pp.hp)
                            burn_s = f", -{burn} RAM" if burn else ""
                            g_notes.append(f"{html.escape(pp.name)}: ⚡-{edmg} HP сквозь КЗ{burn_s}")
                        else:
                            edmg = max(1, roll_expression("2d4", rng=r).total // 2)
                            _, amsg, uchar = char_store.apply_incoming_damage_with_armor(
                                pp.user_id, pp.char_id, edmg, hit_zone="body", damage_source="explosion", rng=r
                            )
                            if uchar is not None:
                                pp.hp = uchar.hp
                                char_store.update_field(pp.user_id, pp.char_id, "hp", pp.hp)
                            g_notes.append(f"{html.escape(pp.name)}: ⚡-{edmg} (шок)")
                    elif pp.user_id in g_results:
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
                                knocked_down=pp.knocked_down,
                                in_mech=pp.in_mech,
                                ram=pp.ram,
                                deck_reloaded=pp.deck_reloaded,
                                first_atk_used_round=pp.first_atk_used_round,
                                mech_hp_override=pp.mech_hp if pp.in_mech else None,
                                mech_pb_override=pp.mech_pb if pp.in_mech else None,
                                drone_hp_override=pp.drone_hp,
                                drone_charges_override=pp.drone_charges,
                            )
                            res_lbl = "рикошет" if "Рикошет" in amsg else f"-{lost}HP"
                            g_notes.append(f"{html.escape(pp.name)}: {res_lbl}")
                g_kind = "ЭМИ-гранату" if use_emp_sapper else "гранату"
                state.combat_log.append(
                    f"💣 <b>{html.escape(enemy.name)}</b> бросил {g_kind}: " + "; ".join(g_notes)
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
        enemy_src = "melee" if _is_melee_enemy_text(low_ename, low_trait) else "ranged"
        new_enemy_pos = enemy.position
        if enemy_src == "melee" or any(kw in low_ename for kw in ("разведчик", "дробовик", "мех")):
            if new_enemy_pos > 0:
                new_enemy_pos -= 1
        elif "снайпер" in low_ename:
            if new_enemy_pos < 2 and any(p.position == 0 for p in alive_players):
                new_enemy_pos += 1
        enemy.position = new_enemy_pos

        if enemy_src == "melee":
            has_p_vanguard = any(p.position == 0 for p in alive_players)
            melee_pool = [
                p
                for p in alive_players
                if get_combat_distance(enemy.position, p.position) <= 1
                and (not has_p_vanguard or p.position == 0)
            ]
            if not melee_pool:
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
                    state.combat_log.append(
                        f"🏃 <b>{html.escape(enemy.name)}</b> сближается в Авангард (цель вне дистанции ближнего боя)."
                    )
                    bleed_updates = _advance_turn_and_check_victory(state)
                    self._save_state(conn, state)
                    conn.execute("COMMIT")
                    _apply_bleed_updates(char_store, bleed_updates)
                    text, kb = render_encounter_message(state, char_store)
                    return True, f"🏃 {enemy.name} сближается!", text, kb
                finally:
                    conn.close()
            p_pool = melee_pool
        else:
            p_pool = alive_players

        # Target weights: 5 for Mech in Vanguard, 3 for Vanguard, 2 for Center, 1 for Rear, 1 for Drone
        target_candidates: list[tuple[str, EncounterParticipant]] = []
        target_weights: list[int] = []
        for p in p_pool:
            w = 5 if (p.in_mech and p.mech_hp > 0 and p.mech_class in ("suit", "light_mech") and p.position == 0) else (3 if p.position == 0 else (2 if p.position == 1 else 1))
            target_candidates.append(("player", p))
            target_weights.append(w)
        if enemy_src != "melee":
            for p in alive_players:
                if p.drone_hp > 0:
                    target_candidates.append(("drone", p))
                    target_weights.append(1)
        tgt_kind, target_p = r.choices(target_candidates, weights=target_weights, k=1)[0]
        e_dist = get_combat_distance(enemy.position, target_p.position)
        e_dist_mod = _get_enemy_distance_mod(enemy, e_dist)
        has_commander = any(
            al.is_alive and al.idx != enemy.idx and "координирует" in al.trait.lower()
            for al in state.enemies
        )
        atk_mod = enemy.total_attack_mod + e_dist_mod + (1 if has_commander else 0) - (2 if enemy.suppressed else 0)
        atk_expr = f"1d20+{atk_mod}" if atk_mod > 0 else (f"1d20{atk_mod}" if atk_mod < 0 else "1d20")
        atk_res = roll_expression(atk_expr, rng=rng)

        if tgt_kind == "drone":
            drone_eva = 13
            hit_d = atk_res.is_d20_crit or (not atk_res.is_d20_fumble and atk_res.total >= drone_eva)
            dmg_d = max(1, roll_expression(enemy.damage_expr, rng=r).total) if hit_d else 0
            conn = self._connect()
            try:
                conn.execute("BEGIN IMMEDIATE")
                row = conn.execute("SELECT * FROM encounters WHERE encounter_id = ?", (encounter_id,)).fetchone()
                if row is None:
                    conn.execute("ROLLBACK")
                    return False, "Бой не найден.", None, None
                state = self._row_to_state(row)
                state.enemies[e_idx].suppressed = False
                state.enemies[e_idx].optic_jammed = False
                state.enemies[e_idx].position = enemy.position
                dp = _find_participant(state, target_p.user_id)
                if dp is not None and hit_d:
                    dp.drone_hp = max(0, dp.drone_hp - dmg_d)
                    ds = f"💥 {atk_res.total}≥{drone_eva}: -{dmg_d} HP дрону ({dp.drone_hp}/{dp.drone_max_hp})" + (" 💀 СБИТ!" if dp.drone_hp <= 0 else "")
                else:
                    ds = f"💨 {atk_res.total}&lt;{drone_eva}: промах по дрону!"
                state.combat_log.append(f"👾 <b>{html.escape(enemy.name)}</b> → 🛸 <b>{html.escape(target_p.drone_name)}</b>: {ds}")
                bleed_updates = _advance_turn_and_check_victory(state)
                self._save_state(conn, state)
                conn.execute("COMMIT")
                _apply_bleed_updates(char_store, bleed_updates)
                text, kb = render_encounter_message(state, char_store)
                return True, f"👾 {enemy.name} атакует дрона!", text, kb
            finally:
                conn.close()

        has_vanguard_mech = any(
            ap.is_alive and ap.in_mech and ap.mech_hp > 0 and ap.mech_class in ("suit", "light_mech") and ap.position == 0 and ap.user_id != target_p.user_id
            for ap in alive_players
        )
        behind_mech_bonus = 1 if (has_vanguard_mech and target_p.position > 0) else 0
        eff_target_eva = target_p.evasion + behind_mech_bonus
        hit = atk_res.is_d20_crit or (not atk_res.is_d20_fumble and atk_res.total >= eff_target_eva)
        applies_suppression = (
            not atk_res.is_d20_fumble
            and ("пулемёт" in low_ename or "турель" in low_ename or "подавл" in low_trait)
        )

        updated_char = None
        hit_summary = ""
        knockdown_cover = False
        mech_ejected = False
        new_mech_hp = target_p.mech_hp
        new_mech_pb = target_p.mech_pb
        target_inj = get_injury_debuffs(target_p.injuries)

        if hit and target_p.in_mech and target_p.mech_hp > 0:
            dmg_val = max(1, roll_expression(enemy.damage_expr, rng=rng).total)
            if atk_res.is_d20_crit:
                dmg_val += 2
            ares_m = resolve_armor_hit(dmg_val, target_p.mech_kz, target_p.mech_pb, target_p.mech_max_pb)
            new_mech_pb = ares_m.new_durability
            if ares_m.ricochet:
                hit_summary = f"🛡 {atk_res.total}≥{eff_target_eva} [Мех]: рикошет (0 HP, урон {dmg_val}, ПБ {new_mech_pb})!"
                char_store.set_mech_hp_pb(target_p.user_id, target_p.char_id, new_mech_hp, new_mech_pb)
            else:
                raw_m_dmg = ares_m.hp_damage
                if raw_m_dmg >= target_p.mech_hp:
                    excess = raw_m_dmg - target_p.mech_hp
                    new_mech_hp = 0
                    new_mech_pb = 0
                    mech_ejected = True
                    pilot_spill = min(4, excess // 2)
                    applies_suppression = True
                    char_store.set_mech_hp_pb(target_p.user_id, target_p.char_id, 0, 0)
                    if pilot_spill > 0:
                        new_p_hp = max(0, target_p.hp - pilot_spill)
                        updated_char = char_store.update_field(target_p.user_id, target_p.char_id, "hp", new_p_hp)
                    hit_summary = f"💥 {atk_res.total}≥{eff_target_eva} [Мех]: -{target_p.mech_hp} HP — 🤖 МЕХ РАЗРУШЕН! Катапульта (-{pilot_spill} HP пилоту)!"
                else:
                    new_mech_hp = target_p.mech_hp - raw_m_dmg
                    char_store.set_mech_hp_pb(target_p.user_id, target_p.char_id, new_mech_hp, new_mech_pb)
                    hit_summary = f"💥 {atk_res.total}≥{eff_target_eva} [Мех]: -{raw_m_dmg} HP меху ({new_mech_hp}/{target_p.mech_max_hp}, ПБ {new_mech_pb})!"
        elif hit:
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
            lost_hp = 0
            if "Рикошет" in armor_msg:
                hit_summary = f"🛡 {atk_res.total}≥{eff_target_eva}{zone_note}: рикошет (0 HP, урон {dmg_val})!"
            else:
                lost_hp = max(0, target_p.hp - (updated_char.hp if updated_char is not None else target_p.hp))
                hit_summary = f"💥 {atk_res.total}≥{eff_target_eva}{zone_note}: -{lost_hp} HP (бросок {dmg_val})!"
            if hit_zone == "head" and target_inj.auto_suppress_head_hit:
                applies_suppression = True
            if target_inj.knockdown_on_big_miss and lost_hp >= 5 and updated_char is not None:
                str_mod = updated_char.stats.get("Сила", 0) + target_inj.str_save_pen
                kd_roll = roll_expression(f"1d20{str_mod:+d}" if str_mod != 0 else "1d20", rng=r)
                if kd_roll.is_d20_fumble or (not kd_roll.is_d20_crit and kd_roll.total < 12):
                    knockdown_cover = True
                    hit_summary += f" 🦶 Сбит с ног (Сил {kd_roll.total}&lt;12)!"
            if "\n• 🩻" in armor_msg:
                inj_line = armor_msg.split("\n• ", 1)[1]
                hit_summary += f"\n    {inj_line}"
        else:
            hit_summary = f"💨 {atk_res.total}&lt;{eff_target_eva}: промах!"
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
            state.enemies[e_idx].optic_jammed = False
            state.enemies[e_idx].position = enemy.position
            for pi, pp in enumerate(state.participants):
                if pp.user_id == target_p.user_id:
                    new_sup = pp.suppressed or applies_suppression
                    new_cov = False if knockdown_cover else pp.in_cover
                    new_kd = pp.knocked_down or knockdown_cover
                    new_in_mech = False if mech_ejected else pp.in_mech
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
                            knocked_down=new_kd,
                            in_mech=new_in_mech,
                            ram=pp.ram,
                            deck_reloaded=pp.deck_reloaded,
                            first_atk_used_round=pp.first_atk_used_round,
                            mech_hp_override=new_mech_hp if new_in_mech else 0,
                            mech_pb_override=new_mech_pb if new_in_mech else 0,
                            drone_hp_override=pp.drone_hp,
                            drone_charges_override=pp.drone_charges,
                        )
                        hit_summary += f" (HP {updated_char.hp}/{updated_char.max_hp})"
                    else:
                        pp.suppressed = new_sup
                        pp.knocked_down = new_kd
                        pp.in_mech = new_in_mech
                        pp.mech_hp = new_mech_hp
                        pp.mech_pb = new_mech_pb
                        if knockdown_cover:
                            pp.in_cover = False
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
            if tok.startswith("p:"):
                sp = _find_participant(state, int(tok[2:]))
                if sp is not None:
                    sp.suppressed = False
                    _trigger_companion_drone(state, sp, char_store, _ENC_RNG)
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
            pool: list[tuple[str, Rarity, str, int, tuple[str, ...], dict[str, object]]] = []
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
        weighted_items: list[tuple[str, Rarity, str, int, tuple[str, ...], dict[str, object]]] = []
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
                **it_extra,
                "name": it_name,
                "rarity": it_rarity.value,
                "condition": it_cond,
                "price": it_price,
                "tags": list(it_tags),
            }
            for it_name, it_rarity, it_cond, it_price, it_tags, it_extra in weighted_items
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
        ok, alert, text, kb = enc_store.toggle_participant(parts[1], user_id, active_cstore, in_mech=False)
        return EncounterCallbackOutcome(ok, alert, edit_text=text, edit_kb=kb)

    if action == "joinmech" and len(parts) == 2:
        ok, alert, text, kb = enc_store.toggle_participant(parts[1], user_id, active_cstore, in_mech=True)
        return EncounterCallbackOutcome(ok, alert, edit_text=text, edit_kb=kb)

    if action == "hackmenu" and len(parts) == 2:
        st_cur = enc_store.get_encounter(parts[1])
        if st_cur is None:
            return EncounterCallbackOutcome(False, "Бой не найден.")
        if _current_turn_token(st_cur) != f"p:{user_id}":
            return EncounterCallbackOutcome(False, "⏳ Сейчас не ваш ход!")
        ok, alert, text, kb = enc_store.set_view_mode(parts[1], "hack", char_store=active_cstore)
        return EncounterCallbackOutcome(ok, alert, edit_text=text, edit_kb=kb)

    if action == "hack" and len(parts) == 3:
        ok, alert, text, kb = enc_store.hack_enemy(parts[1], user_id, parts[2], active_cstore)
        return _turn_outcome(parts[1], ok, alert, text, kb)

    if action == "deckrel" and len(parts) == 2:
        ok, alert, text, kb = enc_store.reload_deck(parts[1], user_id, active_cstore)
        return _turn_outcome(parts[1], ok, alert, text, kb)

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

# === [6/6] TELEGRAM MOBILE BOT ===
"""Zero-dependency Telegram dice bot for running on a phone (Termux, Pydroid 3, a-Shell, etc.)."""

import json
import logging
import os
import time
import urllib.error
import urllib.request
import uuid
from pathlib import Path
from typing import Any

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
                loot_bonus = 0
                if user_id:
                    active_char = char_store.get_active_character(user_id)
                    if active_char is not None:
                        loot_bonus = get_clothing_modifiers(active_char)["loot"]
                res = roll_loot(
                    parsed.category_key,
                    modifier=parsed.modifier + loot_bonus,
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
                    InventoryItem.from_dict({**claimed, "qty": 1}),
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
