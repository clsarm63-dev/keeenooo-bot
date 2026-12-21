import asyncio
import hashlib
import itertools
import json
import logging
import os
import re
import sqlite3
from collections import Counter
from datetime import datetime, timezone

import requests
from bs4 import BeautifulSoup
from telegram import Update
from telegram.ext import Application, CommandHandler, ContextTypes

BOT_TOKEN = os.environ["BOT_TOKEN"].strip()9171996520:AAEo6tmDLV2ufA-CLE8WPF9ZP-Sb-SmzPx8
CHAT_ID = os.environ.get("CHAT_ID", "").strip()5946640227
SOURCE_URL = os.environ.get("SOURCE_URL", "https://bayloto.kg/rezultaty/keno").strip()
POLL_INTERVAL = int(os.environ.get("POLL_INTERVAL", "900"))
DB_PATH = os.environ.get("DB_PATH", "keno_draws.db").strip()

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")


def init_db() -> sqlite3.Connection:
    conn = sqlite3.connect(DB_PATH, check_same_thread=False)
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS draws (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            draw_key TEXT UNIQUE NOT NULL,
            numbers_json TEXT NOT NULL,
            raw_text TEXT NOT NULL,
            found_at TEXT NOT NULL
        )
        """
    )
    conn.commit()
    return conn


def extract_keno_numbers(text: str) -> list[int]:
    nums = [int(m) for m in re.findall(r"\b\d{1,2}\b", text) if 1 <= int(m) <= 80]
    seen, uniq = set(), []
    for n in nums:
        if n not in seen:
            seen.add(n)
            uniq.append(n)
    return uniq


def collect_json_lists(obj: object, out: list[list[int]]) -> None:
    if isinstance(obj, dict):
        for v in obj.values():
            collect_json_lists(v, out)
    elif isinstance(obj, list):
        if len(obj) >= 10 and all(isinstance(x, (int, str)) and str(x).isdigit() for x in obj):
            nums = [int(x) for x in obj if 1 <= int(x) <= 80]
            if len(nums) >= 10:
                out.append(nums[:20])
        for v in obj:
            collect_json_lists(v, out)


def scrape_draws(url: str) -> list[tuple[str, list[int], str]]:
    headers = {
        "User-Agent": "Mozilla/5.0 (Linux; Android 13) AppleWebKit/537.36 Chrome/124.0 Mobile Safari/537.36",
        "Accept": "text/html,application/json;q=0.9,*/*;q=0.8",
    }
    resp = requests.get(url, headers=headers, timeout=25)
    resp.raise_for_status()

    rows: list[tuple[str, list[int], str]] = []
    soup = BeautifulSoup(resp.text, "html.parser")

    for tr in soup.select("table tr, .result, .draw, [class*='keno'] tr, [class*='result']"):
        txt = tr.get_text(" ", strip=True)
        nums = extract_keno_numbers(txt)
        if len(nums) >= 10:
            draw_nums = nums[:20]
            key = hashlib.sha256(",".join(map(str, draw_nums)).encode()).hexdigest()
            rows.append((key, draw_nums, txt[:300]))

    if not rows:
        for block in re.findall(r"\{[^{}]{20,2000}\}", resp.text):
            if any(k in block.lower() for k in ("keno", "num", "ball")):
                try:
                    parsed = json.loads(block)
                    lists: list[list[int]] = []
                    collect_json_lists(parsed, lists)
                    for nums in lists[:30]:
                        key = hashlib.sha256(",".join(map(str, nums)).encode()).hexdigest()
                        rows.append((key, nums, " ".join(f"{n:02d}" for n in nums)))
                except Exception:
                    continue

    return rows


def save_new_draws(conn: sqlite3.Connection, rows: list[tuple[str, list[int], str]]) -> list[list[int]]:
    now = datetime.now(timezone.utc).isoformat()
    inserted = []
    for key, nums, raw in rows:
        cur = conn.execute(
            "INSERT OR IGNORE INTO draws (draw_key, numbers_json, raw_text, found_at) VALUES (?, ?, ?, ?)",
            (key, json.dumps(nums), raw, now),
        )
        if cur.rowcount > 0:
            inserted.append(nums)
    conn.commit()
    return inserted


def build_forecast(conn: sqlite3.Connection) -> tuple[list[int], list[tuple[int, int, int]], int]:
    rows = conn.execute("SELECT numbers_json FROM draws ORDER BY id DESC LIMIT 500").fetchall()
    draws = [json.loads(r[0]) for r in rows if r[0]]
    total = len(draws)
    if total == 0:
        return [], [], 0

    freq: Counter[int] = Counter()
    trios: Counter[tuple[int, int, int]] = Counter()
    for d in draws:
        uniq = sorted({n for n in d if 1 <= n <= 80})
        freq.update(uniq)
        if len(uniq) >= 3:
            for comb in itertools.combinations(uniq[:10], 3):
                trios[comb] += 1

    top10 = [n for n, _ in freq.most_common(10)]
    best_trio = (
        [trios.most_common(1)[0][0]]
        if trios
        else ([(top10[0], top10[1], top10[2])] if len(top10) >= 3 else [])
    )
    return top10, best_trio, total


def format_forecast(top10: list[int], trios: list[tuple[int, int, int]], total: int) -> str:
    if total == 0:
        return "Bazadagi tirajlar hali 0 ta. Avval /sync bosing."
    trio_str = ", ".join(f"{a:02d}-{b:02d}-{c:02d}" for a, b, c in trios)
    top10_str = " ".join(f"{n:02d}" for n in top10)
    return (
        f"📊 Statistik tahlil ({total} ta tiraj)\n"
        f"🔥 Kuchli uchlik: {trio_str}\n"
        f"🎯 10 ta raqam: {top10_str}"
    )


async def start_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if update.message:
        await update.message.reply_text("🤖 Bot tayyor: /tirajlar /count /sync /forecast /last")


async def count_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not update.message:
        return
    conn: sqlite3.Connection = context.bot_data["db"]
    total = conn.execute("SELECT COUNT(*) FROM draws").fetchone()[0]
    await update.message.reply_text(f"📦 Bazadagi tirajlar soni: {total} ta")


async def tirajlar_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not update.message:
        return
    conn: sqlite3.Connection = context.bot_data["db"]
    total = conn.execute("SELECT COUNT(*) FROM draws").fetchone()[0]
    if total == 0:
        await update.message.reply_text("📦 Bazada hali tiraj yo'q (0 ta). Avval /sync bosing.")
        return
    last_row = conn.execute("SELECT found_at FROM draws ORDER BY id DESC LIMIT 1").fetchone()
    rows = conn.execute("SELECT numbers_json FROM draws ORDER BY id DESC LIMIT 500").fetchall()
    freq: Counter[int] = Counter()
    for (j,) in rows:
        freq.update({n for n in json.loads(j) if 1 <= n <= 80})
    top3 = ", ".join(f"{n:02d} ({c} marta)" for n, c in freq.most_common(3))
    last_time = last_row[0][:19].replace("T", " ") if last_row else "noma'lum"
    await update.message.reply_text(
        f"📦 Jami tirajlar: {total} ta\n🕒 Oxirgi (UTC): {last_time}\n🔥 Top 3: {top3}"
    )


async def last_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not update.message:
        return
    conn: sqlite3.Connection = context.bot_data["db"]
    rows = conn.execute("SELECT numbers_json FROM draws ORDER BY id DESC LIMIT 3").fetchall()
    if not rows:
        await update.message.reply_text("Hali tiraj yo'q. /sync bosing.")
        return
    lines = [f"{i}) " + " ".join(f"{n:02d}" for n in json.loads(j)) for i, (j,) in enumerate(rows, 1)]
    await update.message.reply_text("🕒 Oxirgi tirajlar:\n" + "\n".join(lines))


async def forecast_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not update.message:
        return
    conn: sqlite3.Connection = context.bot_data["db"]
    top10, trios, total = build_forecast(conn)
    await update.message.reply_text(format_forecast(top10, trios, total))


async def sync_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not update.message:
        return
    conn: sqlite3.Connection = context.bot_data["db"]
    try:
        rows = await asyncio.to_thread(scrape_draws, SOURCE_URL)
        new_items = save_new_draws(conn, rows)
        total = conn.execute("SELECT COUNT(*) FROM draws").fetchone()[0]
        await update.message.reply_text(f"✅ Topildi: {len(rows)}, yangi: {len(new_items)}, jami: {total} ta")
    except Exception as exc:
        await update.message.reply_text(f"⚠️ Xatolik: {exc}")


async def poll_worker(app: Application) -> None:
    conn: sqlite3.Connection = app.bot_data["db"]
    await asyncio.sleep(5)
    while True:
        try:
            rows = await asyncio.to_thread(scrape_draws, SOURCE_URL)
            new_items = save_new_draws(conn, rows)
            if CHAT_ID and new_items:
                top10, trios, total = build_forecast(conn)
                await app.bot.send_message(
                    chat_id=CHAT_ID,
                    text="🆕 Yangi tiraj!\n\n" + format_forecast(top10, trios, total),
                )
        except Exception as exc:
            logging.exception("Poll error: %s", exc)
        await asyncio.sleep(POLL_INTERVAL)


async def post_init(app: Application) -> None:
    app.create_task(poll_worker(app))


def main() -> None:
    conn = init_db()
    app = Application.builder().token(BOT_TOKEN).post_init(post_init).build()
    app.bot_data["db"] = conn

    app.add_handler(CommandHandler("start", start_cmd))
    app.add_handler(CommandHandler("count", count_cmd))
    app.add_handler(CommandHandler("tirajlar", tirajlar_cmd))
    app.add_handler(CommandHandler("last", last_cmd))
    app.add_handler(CommandHandler("forecast", forecast_cmd))
    app.add_handler(CommandHandler("sync", sync_cmd))

    app.run_polling(drop_pending_updates=True)


if __name__ == "__main__":
    main()

    
