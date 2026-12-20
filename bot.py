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

BOT_TOKEN = os.environ["9171996520:AAEo6tmDLV2ufA-CLE8WPF9ZP-Sb-SmzPx8"].strip()
CHAT_ID = os.environ.get("CHAT_ID", "5946640227").strip()
SOURCE_URL = os.environ.get("SOURCE_URL", "https://bayloto.kg/rezultaty/keno").strip()
POLL_INTERVAL = int(os.environ.get("POLL_INTERVAL", "900"))
DB_PATH = os.environ.get("DB_PATH", "keno_draws.db").strip()

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(message)s",
)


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
    nums: list[int] = []
    for match in re.findall(r"\b\d{1,2}\b", text):
        value = int(match)
        if 1 <= value <= 80:
            nums.append(value)

    seen: set[int] = set()
    unique_nums: list[int] = []
    for value in nums:
        if value not in seen:
            seen.add(value)
            unique_nums.append(value)
    return unique_nums


def collect_json_lists(obj: object, out: list[list[int]]) -> None:
    if isinstance(obj, dict):
        for val in obj.values():
            collect_json_lists(val, out)
    elif isinstance(obj, list):
        if len(obj) >= 10 and all(
            isinstance(x, (int, str)) and str(x).isdigit() for x in obj
        ):
            nums = [int(x) for x in obj if 1 <= int(x) <= 80]
            if len(nums) >= 10:
                out.append(nums[:20])
        for val in obj:
            collect_json_lists(val, out)


def scrape_draws(url: str) -> list[tuple[str, list[int], str]]:
    headers = {
        "User-Agent": (
            "Mozilla/5.0 (Linux; Android 13) AppleWebKit/537.36 "
            "Chrome/124.0 Mobile Safari/537.36"
        ),
        "Accept": "text/html,application/json;q=0.9,*/*;q=0.8",
        "Accept-Language": "ru-RU,ru;q=0.9,en;q=0.8",
    }
    resp = requests.get(url, headers=headers, timeout=25)
    resp.raise_for_status()

    rows: list[tuple[str, list[int], str]] = []
    content_type = resp.headers.get("Content-Type", "").lower()

    if "application/json" in content_type:
        try:
            data = resp.json()
            lists: list[list[int]] = []
            collect_json_lists(data, lists)
            for nums in lists[:50]:
                draw_key = hashlib.sha256(",".join(map(str, nums)).encode()).hexdigest()
                rows.append((draw_key, nums, " ".join(f"{n:02d}" for n in nums)))
            if rows:
                return rows
        except Exception:
            pass

    soup = BeautifulSoup(resp.text, "html.parser")

    for row in soup.select(
        "table tr, .result, .draw, [class*='keno'] tr, [class*='result']"
    ):
        txt = row.get_text(" ", strip=True)
        nums = extract_keno_numbers(txt)
        if len(nums) >= 10:
            draw_nums = nums[:20]
            draw_key = hashlib.sha256(",".join(map(str, draw_nums)).encode()).hexdigest()
            rows.append((draw_key, draw_nums, txt[:300]))

    if not rows:
        for block in re.findall(r"\{[^{}]{20,2000}\}", resp.text):
            low = block.lower()
            if "keno" in low or "num" in low or "ball" in low:
                try:
                    parsed = json.loads(block)
                    lists = []
                    collect_json_lists(parsed, lists)
                    for nums in lists[:30]:
                        draw_key = hashlib.sha256(
                            ",".join(map(str, nums)).encode()
                        ).hexdigest()
                        rows.append((draw_key, nums, " ".join(f"{n:02d}" for n in nums)))
                except Exception:
                    continue

    if not rows:
        for line in soup.get_text("\n", strip=True).splitlines():
            nums = extract_keno_numbers(line)
            if len(nums) >= 15:
                draw_nums = nums[:20]
                draw_key = hashlib.sha256(",".join(map(str, draw_nums)).encode()).hexdigest()
                rows.append((draw_key, draw_nums, line[:300]))

    return rows


def save_new_draws(
    conn: sqlite3.Connection, rows: list[tuple[str, list[int], str]]
) -> list[list[int]]:
    now = datetime.now(timezone.utc).isoformat()
    inserted: list[list[int]] = []
    for draw_key, nums, raw_text in rows:
        cur = conn.execute(
            """
            INSERT OR IGNORE INTO draws (draw_key, numbers_json, raw_text, found_at)
            VALUES (?, ?, ?, ?)
            """,
            (draw_key, json.dumps(nums), raw_text, now),
        )
        if cur.rowcount > 0:
            inserted.append(nums)
    conn.commit()
    return inserted


def build_forecast(
    conn: sqlite3.Connection,
) -> tuple[list[int], list[tuple[int, int, int]], int]:
    rows = conn.execute(
        "SELECT numbers_json FROM draws ORDER BY id DESC LIMIT 500"
    ).fetchall()
    draws = [json.loads(r[0]) for r in rows if r[0]]
    total_draws = len(draws)
    if total_draws == 0:
        return [], [], 0

    freq: Counter[int] = Counter()
    trio_counter: Counter[tuple[int, int, int]] = Counter()

    for draw in draws:
        uniq = sorted({n for n in draw if 1 <= n <= 80})
        freq.update(uniq)
        if len(uniq) >= 3:
            base = uniq[:10] if len(uniq) > 10 else uniq
            for comb in itertools.combinations(base, 3):
                trio_counter[comb] += 1

    top10 = [n for n, _ in freq.most_common(10)]

    if trio_counter:
        candidates = [comb for comb, _ in trio_counter.most_common(5)]
    elif len(top10) >= 3:
        candidates = [(top10[0], top10[1], top10[2])]
    else:
        candidates = []

    if candidates:
        scored = sorted(
            set(candidates),
            key=lambda trio: freq[trio[0]] + freq[trio[1]] + freq[trio[2]],
            reverse=True,
        )
        best_trios = [scored[0]]
    else:
        best_trios = []

    return top10, best_trios, total_draws


def format_forecast_message(
    top10: list[int], trios: list[tuple[int, int, int]], total_draws: int
) -> str:
    if total_draws == 0:
        return "Bazadagi tirajlar hali 0 ta. Avval /sync bosing."
    trio_str = ", ".join(f"{a:02d}-{b:02d}-{c:02d}" for a, b, c in trios)
    top10_str = " ".join(f"{n:02d}" for n in top10)
    return (
        f"📊 Statistik tahlil ({total_draws} ta tiraj asosida)\n"
        f"⚠️ Eslatma: bu kafolat emas, faqat ehtimoliy/statistik tanlov.\n\n"
        f"🔥 Kuchli uchlik: {trio_str}\n"
        f"🎯 10 ta raqam: {top10_str}"
    )


async def start_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not update.message:
        return
    await update.message.reply_text(
        "🤖 @kvant_tiraj_bot tayyor.\n"
        "Buyruqlar:\n"
        "/tirajlar — jami tirajlar soni va statistika\n"
        "/count — bazadagi tirajlar soni\n"
        "/sync — saytdan yangi tirajlarni yig'ish\n"
        "/forecast — kuchli uchlik va 10 ta raqam\n"
        "/last — oxirgi 3 ta tiraj"
    )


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
    rows = conn.execute(
        "SELECT numbers_json FROM draws ORDER BY id DESC LIMIT 500"
    ).fetchall()

    freq: Counter[int] = Counter()
    for (raw_json,) in rows:
        nums = json.loads(raw_json)
        freq.update({n for n in nums if 1 <= n <= 80})

    top3 = ", ".join(f"{n:02d} ({cnt} marta)" for n, cnt in freq.most_common(3))
    last_time = last_row[0][:19].replace("T", " ") if last_row else "noma'lum"

    await update.message.reply_text(
        f"📦 Bazadagi jami tirajlar: {total} ta\n"
        f"🕒 Oxirgi saqlangan (UTC): {last_time}\n"
        f"🔥 Eng ko'p tushgan 3 ta raqam: {top3}"
    )


async def last_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not update.message:
        return
    conn: sqlite3.Connection = context.bot_data["db"]
    rows = conn.execute(
        "SELECT numbers_json FROM draws ORDER BY id DESC LIMIT 3"
    ).fetchall()
    if not rows:
        await update.message.reply_text("Hali tiraj yo'q. /sync bosing.")
        return
    lines = [
        f"{i}) " + " ".join(f"{n:02d}" for n in json.loads(raw_json))
        for i, (raw_json,) in enumerate(rows, 1)
    ]
    await update.message.reply_text("🕒 Oxirgi tirajlar:\n" + "\n".join(lines))


async def forecast_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not update.message:
        return
    conn: sqlite3.Connection = context.bot_data["db"]
    top10, trios, total = build_forecast(conn)
    await update.message.reply_text(format_forecast_message(top10, trios, total))


async def sync_cmd(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    if not update.message:
        return
    conn: sqlite3.Connection = context.bot_data["db"]
    try:
        rows = await asyncio.to_thread(scrape_draws, SOURCE_URL)
        new_items = save_new_draws(conn, rows)
        total_now = conn.execute("SELECT COUNT(*) FROM draws").fetchone()[0]
        msg = (
            f"✅ Tekshirildi: {len(rows)} ta topildi, {len(new_items)} ta yangi saqlandi.\n"
            f"📦 Bazadagi jami tirajlar: {total_now} ta"
        )
        if new_items:
            top10, trios, total = build_forecast(conn)
            msg += "\n\n" + format_forecast_message(top10, trios, total)
        await update.message.reply_text(msg[:4000])
    except Exception as exc:
        await update.message.reply_text(f"⚠️ Xatolik: {exc}")


async def poll_worker(app: Application) -> None:
    conn: sqlite3.Connection = app.bot_data["db"]
    await asyncio.sleep(5)
    while True:
        try:
            rows = await asyncio.to_thread(scrape_draws, SOURCE_URL)
            new_items = save_new_draws(conn, rows)
            logging.info("Poll ok: found=%d new=%d", len(rows), len(new_items))
            if CHAT_ID and new_items:
                top10, trios, total = build_forecast(conn)
                last_nums = " ".join(f"{n:02d}" for n in new_items[-1])
                text = (
                    f"🆕 Yangi tiraj: {last_nums}\n"
                    f"📦 Bazada jami: {total} ta\n\n"
                    + format_forecast_message(top10, trios, total)
                )
                await app.bot.send_message(chat_id=CHAT_ID, text=text[:4000])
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
    
    
