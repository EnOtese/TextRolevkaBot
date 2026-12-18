# Архитектура проекта TextRolevkaBot

Телеграм-бот для текстовой ролевой игры (aiogram 3, Python 3.12, SQLite `bot_data.db`).

---

## 1. Карта файлов

| Файл | Назначение |
| --- | --- |
| [`bot.py`](bot.py) | Точка входа `aiogram`: команды, коллбэки, инлайн-режим (`inline_roll`), middleware логирования действий в консоль (`SessionActionLogMiddleware`). |
| [`characters.py`](characters.py) | Модели `Character`, `InventoryItem`, `CharacterStore`, `LootDropStore`, `AttackStore`; три корзины инвентаря (`backpack`, `stash`, `equipment`), разгрузка, патроны/магазины, броня/КЗ/ПБ, магазин с модификатором Харизмы, крафт с СЛ от Интеллекта, система энергии/голода, космический корвет (`has_ship`). |
| [`char_wizard.py`](char_wizard.py) | `CharacterFlow` и `BotAction`: пошаговое создание/редактирование персонажа, навигация по инвентарю, интерфейсы магазина, крафта, ремонта/улучшений, меню корвета и все `chr:*` коллбэки. |
| [`encounters.py`](encounters.py) | Генератор и трекер боёв (`EncounterStore`, `EncounterState`, `EncounterParticipant`, `EncounterEnemy`): лобби, инициатива, пошаговые раунды, укрытия, подавление, прицел в голову, клины/осечки, расход энергии и дебаффы, трофеи после боя, ЛС-уведомления о ходе (`notify_turn_dm`). |
| [`loot.py`](loot.py) | Категории лута (`LootCategory`, `LootItem`, `Rarity`), генератор (`roll_loot`), парсер `/loot`, справка, каталог предметов и таблица баланса оружия (`format_weapons_balance_html`). |
| [`dice.py`](dice.py) | Парсер и роллер кубиков (`parse_dice_expression`, `roll_expression`, `make_d20_variant` для преимущества/помехи). |
| [`build_single_file.py`](build_single_file.py) / [`bot_mobile.py`](bot_mobile.py) | Сборка однофайловой версии [`TextRolevkaBot_mobile.py`](TextRolevkaBot_mobile.py) для запуска на Android / Termux. |
| `test_*.py` | Автотесты `pytest` (`test_characters.py`, `test_encounters.py`, `test_loot.py`, `test_dice.py`, `test_bot_mobile.py`). |

---

## 2. База данных SQLite (`bot_data.db`)

Все таблицы создаются автоматически при инициализации сторов (с `ALTER TABLE`-миграциями для новых колонок):

- `characters` (`CharacterStore` в `characters.py`): персонажи, `stats_json` (`Сила`, `Реакция`, `Интеллект`, `Харизма`, `Телосложение` от `-2` до `+4`, сумма ≤ `5`), `hp`/`max_hp`, `energy`/`max_energy` (`10/10`), `credits`, JSON-поля `inventory` (рюкзак), `stash` (схрон), `equipment` (снаряжение), `combat_stats_json`, `has_ship` (`0/1`, открывается только в БД), `ship_json`.
- `loot_drops` (`LootDropStore` в `characters.py`): активные и выданные дропы лута (`drop_id`, `header_html`, `items_json`).
- `attack_logs` (`AttackStore` в `characters.py`): история инлайн-атак и выстрелов (`WPN_SHOT_CB_PREFIX`, `WPN_DMG_CB_PREFIX`, `WPN_RELOAD_CB_PREFIX`).
- `encounters` (`EncounterStore` в `encounters.py`): состояние боевых сцен (`status`: `lobby` / `active` / `finished`, `turn_order`, `turn_pos`, `round_num`, `participants_json`, `enemies_json`, `combat_log_json`).

---

## 3. Команды и коллбэки (`bot.py`)

### Slash-команды
- `/me [stash|backpack|equipment]` — показать активного персонажа (или конкретную корзину); `/char` — карточка; `/chars` — список и переключение; `/newchar` — создание; `/cancel` — отмена ввода.
- `/shop` — магазин (покупка/продажа); `/craft` — крафт из схрона.
- `/enc` — создать боевое столкновение; `/loot` — генерация лута; `/roll` — бросок кубиков; `/items` — каталог предметов и таблица баланса оружия; `/help` — справка.

### Префиксы inline-кнопок (`CallbackQuery`)
- `chr:` (`CHAR_CB_PREFIX` в `char_wizard.py`) → `CharacterFlow.handle_callback` (персонаж, инвентарь, магазин, крафт, разгрузка, корвет, восстановление энергии).
- `enc:` (`ENC_CB_PREFIX` в `encounters.py`) → `handle_encounter_callback` (лобби, ход игрока, атака, укрытие, подсумки, ход врага, трофеи).
- `take:` (`TAKE_CB_PREFIX`), `wpnshot:`, `wpndmg:`, `wpnrel:` (`bot.py`, `characters.py`) → взятие лута и быстрые инлайн-атаки оружием.
- `cat:` (`loot.py`) → переключение вкладок каталога `/items`.

---

## 4. Ключевые игровые механики и где они лежат

- **Инвентарь и теги крафта** (`characters.py`): три корзины (`backpack` → `stash` → `equipment`). Теги материалов (`#металл`, `#ткань`, `#медицина` и др.) с множителем `X1..X5` (`get_item_material_units`, `get_stash_materials`).
- **Броня, шлем, оружие и разгрузка** (`characters.py`, `char_wizard.py`):
  - Прочность брони (`durability`/`max_durability`) и эффективный КЗ (`effective_armor_kz`, `resolve_armor_hit`).
  - Разгрузка (`clothing` с `rig_slots` от `1` до `6` слотов) хранит магазины, гранаты, аптечки, стимуляторы для быстрого использования/перезарядки в бою.
  - Типы патронов (`9x19`, `.357`, `5.56`, `7.62`, `12к`) проверяются при зарядке магазинов и оружия.
- **Магазин и Харизма** (`characters.py` `get_charisma_shop_rates`, `calc_shop_buy_price`, `calc_shop_sell_price`; `char_wizard.py` `build_shop_action`):
  - Покупка: `100% − 4% × Харизма` (`108%` при `-2` .. `84%` при `+4`).
  - Продажа: `55% + 3% × Харизма` (`49%` при `-2` .. `67%` при `+4`), строго ниже покупки (защита от арбитража).
- **Крафт и Интеллект** (`characters.py` `CRAFT_DIFFICULTIES`, `craft_from_stash`; `char_wizard.py` `build_craft_action`):
  - Проверка `1d20 + Интеллект ≥ СЛ` (уровни СЛ: `7 / 10 / 13 / 15`).
  - Обычный провал портит только 1 ед. материала; крит. провал (`1`) — половину; крит. успех (`20`) экономит 1 ед.
- **Энергия / Голод** (`characters.py` `get_energy_debuffs`, `consume_food_item`, `spend_energy`, `restore_full_energy`; `encounters.py`; `bot.py` `cb_take_loot`):
  - Максимум `10/10`. Старт боя тратит `2 ⚡`, взятие предмета из `/loot` тратит `1 ⚡` (при `0 ⚡` лут заблокирован).
  - `< 50%` (`1..4 ⚡`): **-1 атака, -1 уклонение, -1 инициатива**. `0 ⚡`: **-3 атака, -2 уклонение, -3 инициатива**.
  - Восстанавливается едой/водой и кнопкой `⚡ Восст. энергию` в карточке персонажа.
- **Космический корвет** (`characters.py` `render_corvette_ascii`, `SHIP_HULL_LEVELS`, `SHIP_MODULES`; `char_wizard.py` `build_ship_action`):
  - Доступен только при `has_ship = 1` в таблице `characters`. Корпус ур. 1–3, до 5 отсеков, ASCII-схема в `<pre>`.

---

## 5. Запуск и тесты

- Виртуальное окружение: `.venv\Scripts\python.exe`
- Тесты: `.\.venv\Scripts\pytest.exe -q`
