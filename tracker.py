#!/usr/bin/env python3
"""
Трекер білетів на eBilet (Bedoes 2115, ORLEN Narodowy, 28.08.2027).

Що робить:
  * раз на кілька хвилин відкриває сторінку події на eBilet (як звичайний браузер),
  * шукає, чи є білети в продажу і за якою мінімальною ціною,
  * якщо з'являються білети до твоєї максимальної ціни, шле сповіщення
    (Telegram, звук/вікно на компʼютері, або просто текст у консолі).

Чого НЕ робить: не купує, не обходить черги/капчі, не б'є сайт частими запитами.
Купуєш сам, за посиланням із повідомлення.

Запуск:
  python tracker.py              # працює постійно
  python tracker.py --once       # одна перевірка і вихід (для тесту)
  python tracker.py --test-alert # перевірити, що сповіщення доходять

Потрібен лише Python 3.8+, сторонні бібліотеки не потрібні.
"""
import argparse
import html
import json
import os
import random
import re
import sys
import time
import urllib.parse
import urllib.request
from datetime import datetime

HERE = os.path.dirname(os.path.abspath(__file__))
CONFIG_PATH = os.path.join(HERE, "config.json")
STATE_PATH = os.path.join(HERE, "state.json")

DEFAULT_CONFIG = {
    "event_url": "https://www.ebilet.pl/muzyka/hip-hop-rap/bedoes2115",
    "max_price_pln": 300,
    "ticket_type": "płyta",
    "check_every_minutes": 4,
    "telegram_bot_token": "",
    "telegram_chat_id": "",
    "desktop_alert": True,
}

UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/131.0 Safari/537.36")

SOLD_OUT_WORDS = ["wyprzedane", "wyprzedany", "brak biletów", "brak dostępnych biletów",
                  "sold out", "bilety niedostępne"]
BUY_WORDS = ["kup bilet", "kup bilety", "wybierz bilet"]


def log(msg):
    print(f"[{datetime.now():%Y-%m-%d %H:%M:%S}] {msg}", flush=True)


def load_json(path, default):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except FileNotFoundError:
        return default


def save_json(path, data):
    with open(path, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)


def fetch(url):
    req = urllib.request.Request(url, headers={
        "User-Agent": UA,
        "Accept-Language": "pl-PL,pl;q=0.9,en;q=0.8",
        "Accept": "text/html,application/xhtml+xml",
    })
    with urllib.request.urlopen(req, timeout=30) as r:
        return r.read().decode("utf-8", errors="replace")


def to_price(s):
    try:
        return float(str(s).replace("\xa0", "").replace(" ", "").replace(",", "."))
    except ValueError:
        return None


def parse(page, ticket_type=""):
    """Повертає dict: status (available/sold_out/unknown), min_price, prices, why."""
    why = []
    prices = set()
    availability = []
    ld_availability = []

    # 1) JSON-LD (schema.org Event/Offer)
    for block in re.findall(r'<script[^>]+application/ld\+json[^>]*>(.*?)</script>', page, re.S | re.I):
        try:
            data = json.loads(block.strip())
        except json.JSONDecodeError:
            continue
        stack = [data]
        while stack:
            node = stack.pop()
            if isinstance(node, list):
                stack.extend(node)
            elif isinstance(node, dict):
                for k in ("price", "lowPrice", "highPrice"):
                    p = to_price(node.get(k)) if node.get(k) is not None else None
                    if p:
                        prices.add(p)
                if isinstance(node.get("availability"), str):
                    ld_availability.append(node["availability"].rsplit("/", 1)[-1].lower())
                stack.extend(v for v in node.values() if isinstance(v, (dict, list)))
    if ld_availability:
        why.append(f"JSON-LD availability={ld_availability}")

    # 2) meta-теги товару (product:availability / product:price:amount)
    for prop, content in re.findall(
            r'<meta[^>]+(?:property|name)="([^"]+)"[^>]+content="([^"]*)"', page, re.I):
        prop = prop.lower()
        if prop.endswith("availability"):
            availability.append(content.lower().replace(" ", ""))
            why.append(f"meta {prop}={content}")
        elif prop.endswith("price:amount"):
            p = to_price(content)
            if p:
                prices.add(p)

    # 3) видимий текст сторінки
    text = re.sub(r"<script.*?</script>|<style.*?</style>", " ", page, flags=re.S | re.I)
    text = html.unescape(re.sub(r"<[^>]+>", " ", text))
    text = re.sub(r"\s+", " ", text).lower()
    for m in re.finditer(r"(\d[\d\s\xa0]{0,6}[.,]\d{2})\s*zł", text):
        p = to_price(m.group(1))
        if p and 20 <= p <= 5000:
            prices.add(p)

    # ціни поруч зі словом типу білета (напр. "płyta"), якщо сторінка їх показує
    type_prices = set()
    if ticket_type:
        kw = ticket_type.lower()
        for m in re.finditer(re.escape(kw) + "|" + re.escape(kw.replace("ł", "l")), text):
            window = text[m.start(): m.start() + 120]
            pm = re.search(r"(\d[\d\s\xa0]{0,6}[.,]\d{2})\s*zł", window)  # лише перша ціна після слова
            p = to_price(pm.group(1)) if pm else None
            if p and 20 <= p <= 5000:
                type_prices.add(p)
        why.append(f"ціни біля '{ticket_type}': {sorted(type_prices) or 'не знайдено'}")

    sold_out_text = [w for w in SOLD_OUT_WORDS if w in text]
    buy_text = [w for w in BUY_WORDS if w in text]
    if sold_out_text:
        why.append(f"текст: {sold_out_text}")
    if buy_text:
        why.append(f"текст: {buy_text}")

    # Пріоритет: JSON-LD (найточніше) > текст "wyprzedane" > meta-тег (eBilet завжди пише "in stock")
    def classify(vals):
        if any(a in ("instock", "in_stock", "limitedavailability", "onlineonly", "presale") for a in vals):
            return "available"
        if any(a in ("soldout", "outofstock", "out_of_stock") for a in vals):
            return "sold_out"
        return None

    status = classify(ld_availability)
    if status is None and sold_out_text:
        status = "sold_out"
    if status is None:
        status = classify(availability) or ("available" if buy_text else "unknown")

    prices = sorted(p for p in prices if p > 0)
    return {"status": status, "min_price": prices[0] if prices else None,
            "prices": prices, "type_prices": sorted(type_prices), "why": why}


def notify(cfg, msg):
    log("СПОВІЩЕННЯ: " + msg.replace("\n", " | "))
    token, chat = cfg.get("telegram_bot_token"), cfg.get("telegram_chat_id")
    if token and chat:
        try:
            data = urllib.parse.urlencode({"chat_id": chat, "text": msg}).encode()
            urllib.request.urlopen(
                f"https://api.telegram.org/bot{token}/sendMessage", data=data, timeout=20).read()
        except Exception as e:  # noqa: BLE001
            log(f"Telegram не спрацював: {e}")
    if cfg.get("desktop_alert"):
        desktop_alert(msg)


def desktop_alert(msg):
    title = "Білети Bedoes"
    short = msg.replace('"', "'").replace("\n", " ")[:200]
    try:
        if sys.platform == "darwin":
            os.system(f'osascript -e \'display notification "{short}" with title "{title}" sound name "Glass"\'')
        elif sys.platform.startswith("win"):
            import winsound
            for _ in range(3):
                winsound.Beep(1200, 400)
        else:
            os.system(f'notify-send "{title}" "{short}" 2>/dev/null')
            print("\a", end="", flush=True)
    except Exception:  # noqa: BLE001
        print("\a", end="", flush=True)


def check(cfg, state):
    url = cfg["event_url"]
    page = fetch(url)
    ttype = cfg.get("ticket_type", "")
    r = parse(page, ttype)
    maxp = float(cfg["max_price_pln"])
    # якщо сторінка показує ціни саме для płyty, дивимось тільки на них
    exact = bool(r["type_prices"])
    cheap = [p for p in (r["type_prices"] if exact else r["prices"]) if p <= maxp]
    note = (f"({ttype})" if exact else
            f"(сторінка не показує окремо {ttype}, перевір у виборі місць)") if ttype else ""
    log(f"статус={r['status']} мін.ціна={r['min_price']} ціни={r['prices'][:8]} "
        f"(до {maxp:g} zł: {cheap}) | {'; '.join(r['why'])}")

    prev = state.get("last", {})
    prev_cheap = set(prev.get("cheap", []))
    good_now = r["status"] != "sold_out" and bool(cheap)
    good_before = prev.get("good", False)

    if good_now and (not good_before or set(cheap) - prev_cheap):
        notify(cfg, f"Є білети до {maxp:g} zł! Від {min(cheap):g} zł {note}.\n{url}")
    elif r["status"] == "available" and prev.get("status") == "sold_out":
        notify(cfg, f"Білети знову в продажу (від {r['min_price']} zł, вище твого ліміту).\n{url}")
    elif r["status"] == "sold_out" and prev.get("status") not in (None, "sold_out"):
        notify(cfg, f"Схоже, білети розпродані. Стежу далі, напишу, коли з'являться.\n{url}")

    state["last"] = {"status": r["status"], "cheap": cheap, "good": good_now,
                     "min_price": r["min_price"], "at": datetime.now().isoformat(timespec="seconds")}
    state["errors"] = 0
    save_json(STATE_PATH, state)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--once", action="store_true")
    ap.add_argument("--test-alert", action="store_true")
    ap.add_argument("--dump", action="store_true", help="зберегти HTML сторінки у page_dump.html")
    args = ap.parse_args()

    if not os.path.exists(CONFIG_PATH):
        save_json(CONFIG_PATH, DEFAULT_CONFIG)
        log(f"Створив {CONFIG_PATH}. Вкажи там свою максимальну ціну і (за бажанням) Telegram.")
    cfg = {**DEFAULT_CONFIG, **load_json(CONFIG_PATH, {})}
    # на сервері (GitHub Actions тощо) токен береться зі змінних середовища
    cfg["telegram_bot_token"] = os.environ.get("TELEGRAM_BOT_TOKEN") or cfg["telegram_bot_token"]
    cfg["telegram_chat_id"] = os.environ.get("TELEGRAM_CHAT_ID") or cfg["telegram_chat_id"]
    if os.environ.get("CI"):
        cfg["desktop_alert"] = False
    state = load_json(STATE_PATH, {})

    if args.test_alert:
        notify(cfg, "Тестове сповіщення від трекера білетів. Все працює!")
        return
    if args.dump:
        with open(os.path.join(HERE, "page_dump.html"), "w", encoding="utf-8") as f:
            f.write(fetch(cfg["event_url"]))
        log("Збережено page_dump.html")
        return

    log(f"Стежу за {cfg['event_url']} (ліміт {cfg['max_price_pln']} zł, "
        f"кожні ~{cfg['check_every_minutes']} хв). Ctrl+C щоб зупинити.")
    while True:
        try:
            check(cfg, state)
        except Exception as e:  # noqa: BLE001
            state["errors"] = state.get("errors", 0) + 1
            log(f"Помилка перевірки ({state['errors']} поспіль): {e}")
            if state["errors"] == 5:
                notify(cfg, f"Трекер не може відкрити сторінку eBilet вже 5 разів поспіль: {e}")
            save_json(STATE_PATH, state)
        if args.once:
            return
        base = float(cfg["check_every_minutes"]) * 60
        time.sleep(max(120, base + random.uniform(-0.25, 0.25) * base))


if __name__ == "__main__":
    main()
