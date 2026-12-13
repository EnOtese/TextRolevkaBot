from __future__ import annotations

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
