#!/usr/bin/env python3
"""
Генерація XML-файлу цін і залишків для Rozetka.

Навіщо: товари на Rozetka ведуться через Pricecreator. Раз на годину він
оновлює ціну, наявність і залишок із зовнішнього XML за збігом offer id.
Цей скрипт робить такий XML з Airtable (таблиця Avto.pro).

  - offer id        = Prom ID (на Rozetka той самий ID стоїть як «ID в прайсі»)
  - price           = avto.pro Ціна(грн) × 1.25 (округлення вгору)
  - available       = true, якщо залишок > 0, інакше false
  - stock_quantity  = Qty Kyiv + Qty Lviv

Беруться лише рядки з Prom ID і прив'язаним товаром (Product) — так само,
як у generate_prom.py. Товар без ціни у файл не потрапляє.

Файл призначений ТІЛЬКИ для оновлення цін і залишків (Pricecreator:
XML → Імпорт → «оновити статус, ціни и кількість» і XML → Автооновлення).
У ньому немає описів і фото, тому створювати з нього нові картки не можна.

УВАГА. XML → Імпорт у Pricecreator створює порожню картку для кожного offer,
якого ще немає в кабінеті, а назву й опис потім через XML уже не змінити.
Тому у файл ідуть лише товари, які вже є в Pricecreator. Нові картки Prom
(їх Prom ID починається з "rec") пропускаються, доки їх не додано на Rozetka
з повним описом. Після цього приберіть "rec" із SKIP_ID_PREFIXES.

Запобіжники:
  - файл переписується, лише коли змінилися ціни або залишки
    (щоб не було порожніх комітів щогодини);
  - якщо товарів стало менше ніж 70% від попереднього файлу, скрипт
    зупиняється з помилкою і старий файл лишається (захист від неповної
    відповіді Airtable). Обійти: --force.

Запуск:
  python generate_rozetka.py            звичайний
  python generate_rozetka.py --dry-run  порахувати й показати, файл не чіпати
  python generate_rozetka.py --force    записати попри запобіжник
"""

import argparse
import math
import os
import re
import sys
import time
from datetime import datetime
from xml.sax.saxutils import escape, quoteattr

import requests

try:
    from zoneinfo import ZoneInfo
    KYIV = ZoneInfo("Europe/Kyiv")
except Exception:  # дуже старий Python або немає tzdata
    KYIV = None

SCRIPT_VERSION = "2026-12-13.2"

AIRTABLE_TOKEN = os.environ.get("AIRTABLE_TOKEN", "")
AIRTABLE_BASE_ID = "appTBCTC4YhAW69K2"
AVTOPRO_TABLE = "tblQ3fnNWWDtbeNym"

FIELD_PROM_ID = "fldFCJybMlLQ2Yg7h"
FIELD_PRICE = "fldz926sEy2QmMdqq"
FIELD_QTY_KYIV = "fldMKMA8nGstCxV6G"
FIELD_QTY_LVIV = "fld5GbIHhKlgf7YD8"
FIELD_PRODUCT = "fldUkIKXgn0rLLmdr"
FIELD_CODE = "fldQqKlxEwVC9IYaz"
FIELD_BRAND = "fldSKZKJY5VmVbrNR"

ROZETKA_MARKUP = 1.25

# Prom ID з такими початками у файл не йдуть: цих товарів ще немає в Pricecreator.
# "rec" = нові картки Prom (грудень 2026). Див. УВАГА в описі вгорі.
SKIP_ID_PREFIXES = ("rec",)

OUTPUT_FILE = "rozetka.xml"
MIN_KEEP_RATIO = 0.7          # запобіжник: частка товарів від попереднього файлу
RETRY_STATUSES = {429, 500, 502, 503, 504}
RETRY_DELAYS = [2, 5, 10, 20, 30]

SHOP_NAME = "Mopar Market"
SHOP_COMPANY = "ФОП Цимбалюк Валентин Ігорович"
SHOP_URL = "https://moparmarket.com.ua/"
CATEGORY_ID = "1"
CATEGORY_NAME = "Автозапчастини"


def airtable_get(url, headers, params):
    """GET з повторами: Airtable інколи віддає 429 або 5xx."""
    last_error = None
    for attempt in range(len(RETRY_DELAYS) + 1):
        try:
            resp = requests.get(url, headers=headers, params=params, timeout=30)
            if resp.status_code in RETRY_STATUSES:
                last_error = f"HTTP {resp.status_code}"
            else:
                resp.raise_for_status()
                return resp.json()
        except requests.RequestException as exc:
            if getattr(exc, "response", None) is not None and \
                    exc.response.status_code not in RETRY_STATUSES:
                raise
            last_error = str(exc)
        if attempt < len(RETRY_DELAYS):
            delay = RETRY_DELAYS[attempt]
            print(f"  Airtable: {last_error}, повтор через {delay} с")
            time.sleep(delay)
    raise RuntimeError(f"Airtable не відповів після повторів: {last_error}")


def get_records():
    url = f"https://api.airtable.com/v0/{AIRTABLE_BASE_ID}/{AVTOPRO_TABLE}"
    headers = {"Authorization": f"Bearer {AIRTABLE_TOKEN}"}
    fields = [FIELD_PROM_ID, FIELD_PRICE, FIELD_QTY_KYIV, FIELD_QTY_LVIV,
              FIELD_PRODUCT, FIELD_CODE, FIELD_BRAND]
    records = []
    offset = None
    while True:
        params = [("pageSize", 100), ("returnFieldsByFieldId", "true")]
        params += [("fields[]", f) for f in fields]
        if offset:
            params.append(("offset", offset))
        data = airtable_get(url, headers, params)
        records.extend(data.get("records", []))
        offset = data.get("offset")
        if not offset:
            break
    return records


def lookup_sum(value):
    """Сума lookup-поля. Розуміє формат REST API (список) і конектора (словник)."""
    if value is None:
        return 0
    if isinstance(value, dict):
        total = 0
        for vals in value.get("valuesByLinkedRecordId", {}).values():
            if not isinstance(vals, list):
                vals = [vals]
            for v in vals:
                try:
                    total += float(v)
                except (ValueError, TypeError):
                    pass
        return int(total)
    if isinstance(value, list):
        total = 0
        for v in value:
            try:
                total += float(v)
            except (ValueError, TypeError):
                pass
        return int(total)
    try:
        return int(float(value))
    except (ValueError, TypeError):
        return 0


def record_fields(rec):
    """Поля запису: REST API кладе їх у fields, конектор у cellValuesByFieldId."""
    return rec.get("fields") or rec.get("cellValuesByFieldId") or {}


def build_offers(records):
    """Повертає (offers, stats). offers відсортовані за id."""
    offers = {}
    stats = {"no_prom_id": 0, "no_product": 0, "not_on_rozetka": 0,
             "no_price": [], "bad_id": [], "duplicate": []}
    for rec in records:
        f = record_fields(rec)
        prom_id = str(f.get(FIELD_PROM_ID) or "").strip()
        if not prom_id:
            stats["no_prom_id"] += 1
            continue
        if not f.get(FIELD_PRODUCT):
            stats["no_product"] += 1
            continue
        if prom_id.startswith(SKIP_ID_PREFIXES):
            stats["not_on_rozetka"] += 1
            continue
        code = str(f.get(FIELD_CODE) or "").strip()
        if not re.fullmatch(r"[A-Za-z0-9]+", prom_id):
            stats["bad_id"].append(f"{prom_id} ({code})")
            continue
        try:
            price_av = float(f.get(FIELD_PRICE))
        except (ValueError, TypeError):
            price_av = 0
        if price_av <= 0:
            stats["no_price"].append(f"{prom_id} ({code})")
            continue
        qty = max(lookup_sum(f.get(FIELD_QTY_KYIV)) + lookup_sum(f.get(FIELD_QTY_LVIV)), 0)
        if prom_id in offers:
            stats["duplicate"].append(f"{prom_id} ({code})")
        brand = " ".join(str(f.get(FIELD_BRAND) or "").split())
        # Назва тут лише для зручності читання файлу: бренд і код з Avto.pro.
        name = " ".join(x for x in (brand, code) if x)[:250]
        offers[prom_id] = {
            "id": prom_id,
            "price": math.ceil(price_av * ROZETKA_MARKUP),
            "qty": qty,
            "available": qty > 0,
            "name": name or prom_id,
        }
    ordered = [offers[k] for k in sorted(offers)]
    return ordered, stats


def offers_xml(offers):
    """Блок <offers> без дати — за ним видно, чи змінилися дані."""
    lines = ["<offers>"]
    for o in offers:
        lines.append(f'<offer id={quoteattr(o["id"])} available="{"true" if o["available"] else "false"}">')
        lines.append(f'<price>{o["price"]}</price>')
        lines.append("<currencyId>UAH</currencyId>")
        lines.append(f"<categoryId>{CATEGORY_ID}</categoryId>")
        lines.append(f'<stock_quantity>{o["qty"]}</stock_quantity>')
        lines.append(f'<name>{escape(o["name"])}</name>')
        lines.append("</offer>")
    lines.append("</offers>")
    return "\n".join(lines)


def full_xml(offers_block):
    now = datetime.now(KYIV) if KYIV else datetime.now()
    return "\n".join([
        '<?xml version="1.0" encoding="UTF-8"?>',
        "<!-- Тільки ціни й залишки для автооновлення в Pricecreator. Генерує generate_rozetka.py -->",
        f'<yml_catalog date="{now.strftime("%Y-%m-%d %H:%M")}">',
        "<shop>",
        f"<name>{escape(SHOP_NAME)}</name>",
        f"<company>{escape(SHOP_COMPANY)}</company>",
        f"<url>{escape(SHOP_URL)}</url>",
        '<currencies><currency id="UAH" rate="1"/></currencies>',
        f'<categories><category id="{CATEGORY_ID}">{escape(CATEGORY_NAME)}</category></categories>',
        offers_block,
        "</shop>",
        "</yml_catalog>",
        "",
    ])


def read_previous(path):
    """Повертає (блок offers попереднього файлу, кількість товарів у ньому)."""
    if not os.path.exists(path):
        return None, 0
    with open(path, encoding="utf-8") as fh:
        text = fh.read()
    m = re.search(r"<offers>.*</offers>", text, flags=re.S)
    block = m.group(0) if m else None
    return block, len(re.findall(r"<offer\s", text))


def main():
    sha = (os.environ.get("GITHUB_SHA") or "local")[:7]
    print(f"generate_rozetka.py версія {SCRIPT_VERSION}, коміт {sha}")

    parser = argparse.ArgumentParser(description="XML цін і залишків для Rozetka")
    parser.add_argument("--dry-run", action="store_true", help="порахувати, файл не чіпати")
    parser.add_argument("--force", action="store_true", help="записати попри запобіжник")
    args = parser.parse_args()

    if not AIRTABLE_TOKEN:
        print("ПОМИЛКА: встановіть AIRTABLE_TOKEN")
        sys.exit(1)

    print("Завантажую дані Airtable...")
    records = get_records()
    print(f"  Отримано {len(records)} рядків Avto.pro")

    offers, stats = build_offers(records)
    in_stock = sum(1 for o in offers if o["available"])
    print(f"  Товарів у файлі: {len(offers)} (в наявності {in_stock}, немає {len(offers) - in_stock})")
    print(f"  Пропущено без Prom ID: {stats['no_prom_id']}, без Product: {stats['no_product']}")
    print(f"  Пропущено нових карток Prom, яких ще немає на Rozetka: {stats['not_on_rozetka']}")
    for label, key in (("без ціни", "no_price"), ("ID не з латиниці й цифр", "bad_id"),
                       ("повторний Prom ID (узято останній)", "duplicate")):
        if stats[key]:
            print(f"  УВАГА, {label}: {', '.join(stats[key])}")

    if not offers:
        print("ПОМИЛКА: жодного товару для файлу. Файл не чіпаю.")
        sys.exit(1)

    block = offers_xml(offers)
    prev_block, prev_count = read_previous(OUTPUT_FILE)

    if prev_count and len(offers) < prev_count * MIN_KEEP_RATIO and not args.force:
        print(f"ПОМИЛКА: товарів {len(offers)}, а в попередньому файлі було {prev_count}.")
        print("Схоже на неповну відповідь Airtable. Файл не чіпаю. Якщо так і має бути: --force")
        sys.exit(1)

    if prev_block == block:
        print("Ціни й залишки не змінилися, файл не переписую.")
        return

    if args.dry_run:
        print(f"--dry-run: {OUTPUT_FILE} не записано.")
        return

    with open(OUTPUT_FILE, "w", encoding="utf-8", newline="\n") as fh:
        fh.write(full_xml(block))
    print(f"Записано {OUTPUT_FILE}.")


if __name__ == "__main__":
    main()
