#!/usr/bin/env python3
"""Публічний Telegram-канал -> щоденний аудіовипуск + RSS-стрічка подкасту.

Скрипт:
  1. читає публічну веб-версію каналу (https://t.me/s/<канал>);
  2. бере всі нові пости з часу попереднього випуску (уперше — за останню добу);
  3. озвучує їх дослівно українським голосом (edge-tts);
  4. додає MP3 у папку site/ і оновлює feed.xml та index.html.
"""
import asyncio
import json
import os
import re
import sys
from datetime import datetime, timedelta, timezone
from email.utils import format_datetime
from pathlib import Path
from xml.sax.saxutils import escape
from zoneinfo import ZoneInfo

import requests
from bs4 import BeautifulSoup

# ---------- Налаштування (через змінні середовища) ----------
RAW_CHANNEL = os.environ.get("CHANNEL", "").strip()
CHANNEL = re.sub(r"^(https?://)?(www\.)?(t\.me/)?(s/)?@?", "", RAW_CHANNEL).strip("/")
BASE_URL = os.environ.get("BASE_URL", "").rstrip("/")
SITE_DIR = Path(os.environ.get("SITE_DIR", "site"))
VOICE = os.environ.get("VOICE") or "uk-UA-PolinaNeural"  # або uk-UA-OstapNeural
RATE = os.environ.get("RATE") or "+0%"                    # швидкість, напр. "+10%"
TZ = ZoneInfo(os.environ.get("TZ_NAME") or "Europe/Kyiv")
KEEP_EPISODES = int(os.environ.get("KEEP_EPISODES") or 14)
FIRST_RUN_HOURS = int(os.environ.get("LOOKBACK_HOURS") or 24)
MAX_CATCHUP_HOURS = 72   # якщо запуск пропускався, не більше ніж за 3 доби
MAX_PAGES = 40

MONTHS = ["січня", "лютого", "березня", "квітня", "травня", "червня", "липня",
          "серпня", "вересня", "жовтня", "листопада", "грудня"]

EMOJI_RE = re.compile(
    "[\U0001F000-\U0001FAFF\U0001F1E6-\U0001F1FF☀-➿⌀-⏿"
    "⬀-⯿️‍⃣]+"
)
URL_RE = re.compile(r"(https?://\S+|www\.\S+|t\.me/\S+)")
HASHTAG_RE = re.compile(r"(^|\s)#[\w\d_]+")


# ---------- Читання каналу ----------
def clean_text(text: str) -> str:
    text = URL_RE.sub(" ", text)
    text = EMOJI_RE.sub(" ", text)
    text = HASHTAG_RE.sub(" ", text)
    text = re.sub(r"@\w+", " ", text)  # підписи на кшталт @channel не зачитуємо
    lines = []
    for line in text.splitlines():
        line = re.sub(r"[ \t ]+", " ", line).strip(" -–—•·*|>")
        line = line.strip()
        if not re.search(r"\w", line):
            continue
        if not re.search(r"[.!?…:;]$", line):
            line += "."  # крапка дає голосу паузу між рядками
        lines.append(line)
    return "\n".join(lines)


def message_text(msg) -> str:
    for el in msg.select(".tgme_widget_message_text"):
        if el.find_parent(class_="tgme_widget_message_reply"):
            continue  # це цитата з іншого поста, не сам пост
        for br in el.find_all("br"):
            br.replace_with("\n")
        return el.get_text()
    return ""


def fetch_posts(since_id: int, since_time: datetime):
    """Повертає (назва каналу, [(id, час, текст), ...]) від старих до нових."""
    session = requests.Session()
    session.headers["User-Agent"] = "Mozilla/5.0 (news-podcast bot)"
    url = f"https://t.me/s/{CHANNEL}"
    params = {}
    title = CHANNEL
    posts = {}
    for page in range(MAX_PAGES):
        r = session.get(url, params=params, timeout=30)
        r.raise_for_status()
        soup = BeautifulSoup(r.text, "html.parser")
        if page == 0:
            t = soup.select_one(".tgme_channel_info_header_title")
            if t and t.get_text(strip=True):
                title = t.get_text(" ", strip=True)
        msgs = soup.select("div.tgme_widget_message[data-post]")
        if not msgs:
            if page == 0:
                sys.exit(
                    f"На сторінці {url} немає постів. Перевірте, що канал публічний "
                    "і що його можна переглянути в браузері без входу в Telegram."
                )
            break
        oldest_id, reached_old = None, False
        for m in msgs:
            pid = int(m["data-post"].rsplit("/", 1)[-1])
            oldest_id = pid if oldest_id is None else min(oldest_id, pid)
            if "service_message" in (m.get("class") or []):
                continue
            t = m.select_one(".tgme_widget_message_date time[datetime]") or m.select_one("time[datetime]")
            dt = datetime.fromisoformat(t["datetime"]) if t else None
            if pid <= since_id or (dt and dt < since_time):
                reached_old = True
                continue
            text = clean_text(message_text(m))
            if text:
                posts[pid] = (dt, text)
        if reached_old or oldest_id is None or oldest_id <= 1:
            break
        params = {"before": oldest_id}
    ordered = [(pid, dt, txt) for pid, (dt, txt) in sorted(posts.items())]
    return title, ordered


# ---------- Сценарій випуску ----------
def human_date(d: datetime) -> str:
    return f"{d.day} {MONTHS[d.month - 1]}"


def build_script(title: str, posts, now_local: datetime) -> str:
    parts = [f"Новини каналу «{title}». {human_date(now_local)}. "
             f"Нових повідомлень: {len(posts)}."]
    for _, dt, text in posts:
        when = dt.astimezone(TZ).strftime("%H:%M") if dt else ""
        parts.append(f"Повідомлення о {when}.\n{text}" if when else text)
    parts.append("Це всі нові повідомлення. Гарного дня!")
    return "\n\n".join(parts)


async def synthesize(text: str, path: Path):
    import edge_tts  # імпорт тут, щоб читання каналу можна було перевіряти без нього
    last_err = None
    for attempt in range(3):
        try:
            await edge_tts.Communicate(text, VOICE, rate=RATE).save(str(path))
            return
        except Exception as e:  # мережеві збої трапляються, пробуємо ще раз
            last_err = e
            await asyncio.sleep(10 * (attempt + 1))
    raise last_err


# ---------- Стрічка подкасту ----------
def write_feed(meta: dict):
    episodes = meta["episodes"]
    title = meta.get("title") or CHANNEL
    cover = next((n for n in ("cover.jpg", "cover.png") if (SITE_DIR / n).exists()), None)
    items = []
    for ep in episodes:
        items.append(f"""    <item>
      <title>{escape(ep['title'])}</title>
      <description>{escape(ep['description'])}</description>
      <guid isPermaLink="false">{escape(ep['guid'])}</guid>
      <pubDate>{format_datetime(datetime.fromisoformat(ep['pub_date']))}</pubDate>
      <enclosure url="{escape(BASE_URL + '/' + ep['file'])}" length="{ep['size']}" type="audio/mpeg"/>
    </item>""")
    image = (f'    <itunes:image href="{escape(BASE_URL + "/" + cover)}"/>\n'
             f'    <image><url>{escape(BASE_URL + "/" + cover)}</url><title>{escape(title)}</title>'
             f'<link>https://t.me/{CHANNEL}</link></image>\n') if cover else ""
    feed = f"""<?xml version="1.0" encoding="UTF-8"?>
<rss version="2.0" xmlns:itunes="http://www.itunes.com/dtds/podcast-1.0.dtd">
  <channel>
    <title>{escape(title)} — аудіо</title>
    <link>https://t.me/{CHANNEL}</link>
    <description>{escape(f'Щоденне озвучення постів Telegram-каналу {title}.')}</description>
    <language>uk</language>
    <itunes:author>{escape(title)}</itunes:author>
    <itunes:explicit>false</itunes:explicit>
    <itunes:block>Yes</itunes:block>
{image}{chr(10).join(items)}
  </channel>
</rss>
"""
    (SITE_DIR / "feed.xml").write_text(feed, encoding="utf-8")

    rows = "\n".join(
        f'<li><p>{escape(ep["title"])}</p><audio controls preload="none" src="{escape(ep["file"])}"></audio></li>'
        for ep in episodes)
    page = f"""<!DOCTYPE html>
<html lang="uk"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{escape(title)} — аудіо</title>
<style>body{{font-family:system-ui,sans-serif;max-width:640px;margin:2rem auto;padding:0 1rem}}
li{{list-style:none;margin:0 0 1.5rem}} audio{{width:100%}} code{{word-break:break-all}}</style>
</head><body>
<h1>{escape(title)} — аудіо</h1>
<p>Стрічка для застосунку подкастів: <code>{escape(BASE_URL)}/feed.xml</code></p>
<ul>
{rows or '<li>Випусків ще немає.</li>'}
</ul></body></html>
"""
    (SITE_DIR / "index.html").write_text(page, encoding="utf-8")


# ---------- Головна логіка ----------
def main():
    if not CHANNEL:
        sys.exit("Не задано CHANNEL (назву або посилання на Telegram-канал).")
    if not BASE_URL:
        sys.exit("Не задано BASE_URL (адреса сайту GitHub Pages).")
    (SITE_DIR / "episodes").mkdir(parents=True, exist_ok=True)
    meta_path = SITE_DIR / "episodes.json"
    meta = json.loads(meta_path.read_text("utf-8")) if meta_path.exists() else {}
    if meta.get("channel") and meta["channel"].lower() != CHANNEL.lower():
        meta = {}  # канал змінили — починаємо з нуля
    meta.setdefault("episodes", [])
    meta["channel"] = CHANNEL

    now = datetime.now(timezone.utc)
    since_id = int(meta.get("last_post_id", 0))
    hours = MAX_CATCHUP_HOURS if since_id else FIRST_RUN_HOURS
    title, posts = fetch_posts(since_id, now - timedelta(hours=hours))
    meta["title"] = title

    if not posts:
        print("Нових постів немає — новий випуск не створюємо.")
    else:
        now_local = now.astimezone(TZ)
        script = build_script(title, posts, now_local)
        fname = f"episodes/{now_local:%Y-%m-%d_%H%M}.mp3"
        print(f"Постів: {len(posts)}, символів: {len(script)}. Озвучуємо…")
        asyncio.run(synthesize(script, SITE_DIR / fname))
        first_lines = [p[2].splitlines()[0][:140] for p in posts[:8]]
        meta["episodes"].insert(0, {
            "guid": f"{CHANNEL}-{posts[-1][0]}",
            "title": f"Новини {human_date(now_local)} {now_local:%Y} ({len(posts)})",
            "description": "\n".join("• " + l for l in first_lines),
            "file": fname,
            "size": (SITE_DIR / fname).stat().st_size,
            "pub_date": now.isoformat(),
        })
        meta["last_post_id"] = posts[-1][0]

    # Залишаємо лише останні KEEP_EPISODES випусків
    for old in meta["episodes"][KEEP_EPISODES:]:
        (SITE_DIR / old["file"]).unlink(missing_ok=True)
    meta["episodes"] = meta["episodes"][:KEEP_EPISODES]

    for name in ("cover.jpg", "cover.png"):  # обкладинка з репозиторію, якщо є
        if Path(name).exists():
            (SITE_DIR / name).write_bytes(Path(name).read_bytes())

    meta_path.write_text(json.dumps(meta, ensure_ascii=False, indent=2), "utf-8")
    write_feed(meta)
    print("Готово:", f"{BASE_URL}/feed.xml")


if __name__ == "__main__":
    main()
