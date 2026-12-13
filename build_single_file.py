"""Bundle all pure-stdlib modules into a single standalone Python file for mobile."""

from __future__ import annotations

import re
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent
OUTPUT_PATH = BASE_DIR / "TextRolevkaBot_mobile.py"

_FUTURE_RE = re.compile(r"^from __future__ import annotations\s*\n", re.MULTILINE)
_LOCAL_IMPORT_RE = re.compile(
    r"^from (?:dice|loot|characters|char_wizard|encounters) import (?:\([\s\S]*?\)|[^\n]+)\s*\n",
    re.MULTILINE,
)


def _strip_headers(source: str) -> str:
    cleaned = _FUTURE_RE.sub("", source)
    cleaned = _LOCAL_IMPORT_RE.sub("", cleaned)
    return cleaned.strip()


def build() -> Path:
    dice_src = _strip_headers((BASE_DIR / "dice.py").read_text(encoding="utf-8"))
    loot_src = _strip_headers((BASE_DIR / "loot.py").read_text(encoding="utf-8"))
    chars_src = _strip_headers((BASE_DIR / "characters.py").read_text(encoding="utf-8"))
    wizard_src = _strip_headers((BASE_DIR / "char_wizard.py").read_text(encoding="utf-8"))
    encounters_src = _strip_headers((BASE_DIR / "encounters.py").read_text(encoding="utf-8"))
    bot_src = _strip_headers((BASE_DIR / "bot_mobile.py").read_text(encoding="utf-8"))

    bundle = (
        '"""TextRolevkaBot — автономный однофайловый бот для запуска с телефона.\n'
        "Не требует установки библиотек (только стандартный Python 3.10+).\n"
        '"""\n\n'
        "from __future__ import annotations\n\n"
        "# === [1/6] DICE ENGINE ===\n"
        f"{dice_src}\n\n"
        "# === [2/6] LOOT ENGINE ===\n"
        f"{loot_src}\n\n"
        "# === [3/6] CHARACTERS ===\n"
        f"{chars_src}\n\n"
        "# === [4/6] CHARACTER WIZARD ===\n"
        f"{wizard_src}\n\n"
        "# === [5/6] ENCOUNTERS ===\n"
        f"{encounters_src}\n\n"
        "# === [6/6] TELEGRAM MOBILE BOT ===\n"
        f"{bot_src}\n"
    )
    OUTPUT_PATH.write_text(bundle, encoding="utf-8")
    return OUTPUT_PATH


if __name__ == "__main__":
    out = build()
    print(f"Built {out}")
