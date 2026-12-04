#!/usr/bin/env python3
"""Pull posts from a Telegram channel into Jekyll `_posts/`.

Runs in GitHub Actions (see .github/workflows/sync-telegram.yml) and locally.

Environment:
  TG_API_ID, TG_API_HASH  from https://my.telegram.org
  TG_SESSION              Telethon StringSession (make one with scripts/tg_login.py)
  TG_CHANNEL              channel username, e.g. "mychannel" or "@mychannel"

Usage:
  python scripts/sync_telegram.py            # new posts + re-read the last RECENT posts for edits
  python scripts/sync_telegram.py --full     # re-read the whole channel, drop posts deleted in Telegram

Each Telegram post (an album counts as one post) becomes
`_posts/YYYY-MM-DD-tg-<id>.md` with `telegram: https://t.me/<channel>/<id>`
in its front matter. Photos are saved to `assets/tg/<message id>.jpg`.
"""

import argparse
import asyncio
import html as html_lib
import json
import os
import re
import sys
from datetime import timezone
from pathlib import Path

from telethon import TelegramClient
from telethon.sessions import StringSession
from telethon.tl.types import (
    DocumentAttributeAnimated,
    DocumentAttributeAudio,
    DocumentAttributeVideo,
    MessageMediaDocument,
    MessageMediaPhoto,
    MessageMediaPoll,
    MessageMediaWebPage,
    MessageService,
)

ROOT = Path(__file__).resolve().parent.parent
POSTS_DIR = ROOT / "_posts"
MEDIA_DIR = ROOT / "assets" / "tg"
MEDIA_URL = "/assets/tg"

RECENT = 20          # how many latest posts to re-read on every run (picks up edits)
TITLE_MAX = 80

POST_FILE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}-tg-(\d+)\.md$")


def env(name):
    value = os.environ.get(name, "").strip()
    if not value:
        sys.exit(f"{name} is not set")
    return value


def existing_post_ids():
    ids = {}
    for path in POSTS_DIR.glob("*-tg-*.md"):
        m = POST_FILE_RE.match(path.name)
        if m:
            ids[int(m.group(1))] = path
    return ids


# ---------- text ----------

def make_title(raw_text, date):
    first = ""
    for line in (raw_text or "").splitlines():
        line = line.strip()
        if line:
            first = line
            break
    first = re.sub(r"\s+", " ", first).strip(" :—-–")
    if not first:
        return "Пост от " + date.strftime("%d.%m.%Y")
    if len(first) <= TITLE_MAX:
        return first
    cut = first[:TITLE_MAX].rsplit(" ", 1)[0]
    return cut.rstrip(" ,.;:!?—-–") + "…"


def paragraphs(html_text):
    """Turn Telegram's newline-separated HTML into <p>/<br>, leaving <pre> blocks alone."""
    out = []
    for chunk in re.split(r"(<pre>.*?</pre>)", html_text, flags=re.S):
        if not chunk:
            continue
        if chunk.startswith("<pre>"):
            out.append(chunk)
            continue
        for para in re.split(r"\n\s*\n", chunk.strip("\n")):
            para = para.strip("\n")
            if para.strip():
                out.append("<p>" + para.replace("\n", "<br>\n") + "</p>")
    return "\n".join(out)


def media_kind(message):
    media = message.media
    if isinstance(media, MessageMediaPhoto):
        return "photo"
    if isinstance(media, MessageMediaDocument) and media.document:
        for attr in media.document.attributes:
            if isinstance(attr, DocumentAttributeAnimated):
                return "gif"
            if isinstance(attr, DocumentAttributeVideo):
                return "video"
            if isinstance(attr, DocumentAttributeAudio):
                return "audio"
        return "file"
    if isinstance(media, MessageMediaPoll):
        return "poll"
    if isinstance(media, MessageMediaWebPage) or media is None:
        return None
    return "other"


MEDIA_NOTES = {
    "video": "В этом посте есть видео",
    "gif": "В этом посте есть гифка",
    "audio": "В этом посте есть аудио",
    "file": "К этому посту приложен файл",
    "poll": "В этом посте есть опрос",
    "other": "В этом посте есть вложение",
}


# ---------- posts ----------

async def download_photos(client, messages):
    """Download photos for the album/post; returns list of site URLs."""
    urls = []
    for msg in messages:
        if media_kind(msg) != "photo":
            continue
        target = MEDIA_DIR / f"{msg.id}.jpg"
        if not target.exists():
            MEDIA_DIR.mkdir(parents=True, exist_ok=True)
            saved = await client.download_media(msg, file=str(target))
            if not saved:
                continue
            saved = Path(saved)
            if saved != target:          # Telethon may pick another extension
                saved.replace(target)
        urls.append(f"{MEDIA_URL}/{target.name}")
    return urls


async def build_post(client, channel_name, messages):
    """messages: all messages of one album (or a single message), sorted by id."""
    first = messages[0]
    text_msg = next((m for m in messages if m.message), first)

    html_text = text_msg.text or ""           # client.parse_mode == "html"
    raw_text = text_msg.raw_text or ""
    photos = await download_photos(client, messages)
    kinds = {media_kind(m) for m in messages} - {None, "photo"}

    if not raw_text.strip() and not photos:
        return None                           # nothing we can show

    date = first.date.astimezone(timezone.utc)
    link = f"https://t.me/{channel_name}/{first.id}"

    body = []
    if photos:
        imgs = "\n".join(f'  <a href="{u}"><img src="{u}" alt="" loading="lazy"></a>' for u in photos)
        body.append(f'<div class="tg-photos">\n{imgs}\n</div>')
    if html_text.strip():
        body.append(paragraphs(html_text))
    for kind in sorted(kinds):
        note = MEDIA_NOTES.get(kind)
        if note:
            body.append(f'<p class="tg-media-note">{note}, '
                        f'<a href="{link}" target="_blank" rel="noopener">смотреть в Telegram</a>.</p>')

    front = {
        "layout": "post",
        "title": make_title(raw_text, date),
        "date": date.strftime("%Y-%m-%d %H:%M:%S +0000"),
        "permalink": f"/tg/{first.id}/",
        "telegram": link,
        "telegram_id": first.id,
    }
    if first.edit_date:
        front["last_modified_at"] = first.edit_date.astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M:%S +0000")

    lines = ["---"]
    for key, value in front.items():
        if isinstance(value, str):
            value = json.dumps(value, ensure_ascii=False)
        lines.append(f"{key}: {value}")
    lines.append("---")
    lines.append("")
    lines.append("\n\n".join(body))
    lines.append("")

    filename = f"{date.strftime('%Y-%m-%d')}-tg-{first.id}.md"
    return first.id, filename, "\n".join(lines)


def group_messages(messages):
    """Group album parts (same grouped_id) together; returns lists sorted by id."""
    groups = {}
    for msg in messages:
        key = ("g", msg.grouped_id) if msg.grouped_id else ("m", msg.id)
        groups.setdefault(key, []).append(msg)
    result = [sorted(g, key=lambda m: m.id) for g in groups.values()]
    result.sort(key=lambda g: g[0].id)
    return result


async def fetch(client, channel, full, since_id):
    seen = {}
    if full:
        async for msg in client.iter_messages(channel):
            seen[msg.id] = msg
    else:
        if since_id:
            async for msg in client.iter_messages(channel, min_id=since_id):
                seen[msg.id] = msg
        async for msg in client.iter_messages(channel, limit=RECENT):
            seen[msg.id] = msg
    out = []
    for msg in seen.values():
        if isinstance(msg, MessageService) or msg.action:
            continue
        out.append(msg)
    return out


async def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--full", action="store_true", help="re-read the whole channel")
    args = parser.parse_args()

    api_id = int(env("TG_API_ID"))
    api_hash = env("TG_API_HASH")
    session = env("TG_SESSION")
    channel_name = env("TG_CHANNEL").lstrip("@").removeprefix("https://t.me/")

    existing = existing_post_ids()
    since_id = max(existing) if existing else 0

    client = TelegramClient(StringSession(session), api_id, api_hash)
    client.parse_mode = "html"
    async with client:
        channel = await client.get_entity(channel_name)
        messages = await fetch(client, channel, args.full, since_id)
        groups = group_messages(messages)

        written = updated = removed = 0
        fetched_ids = set()
        for group in groups:
            post = await build_post(client, channel_name, group)
            if post is None:
                continue
            post_id, filename, content = post
            fetched_ids.add(post_id)
            path = POSTS_DIR / filename
            old = existing.get(post_id)
            if old and old.name != filename:
                old.unlink()
            if path.exists() and path.read_text(encoding="utf-8") == content:
                continue
            path.write_text(content, encoding="utf-8")
            if old:
                updated += 1
            else:
                written += 1

        if args.full:
            for post_id, path in existing.items():
                if post_id not in fetched_ids:
                    path.unlink()
                    removed += 1

    print(f"telegram sync: {len(groups)} posts read, {written} new, {updated} updated, {removed} removed")


if __name__ == "__main__":
    asyncio.run(main())
