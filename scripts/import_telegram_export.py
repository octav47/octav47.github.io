#!/usr/bin/env python3
"""Turn a Telegram Desktop chat export (messages.html + photos/) into Jekyll posts.

    python scripts/import_telegram_export.py _tg_export

Export the channel in Telegram Desktop: channel -> ... -> Export chat history,
format HTML, tick Photos. Re-running on a newer export adds new posts and
rewrites changed ones; nothing else in _posts/ is touched.

Each exported message becomes _posts/YYYY-MM-DD-tg-<id>.html (an album of photos
posted together becomes one post). Photos are copied to assets/tg/.

Options:
  --post-link-base URL   if given, every post links to its original as URL/<id>,
                         e.g. https://t.me/c/1234567890 for a private channel or
                         https://t.me/mychannel for a public one
  --clean                remove previously imported posts that are not in this export
"""

import argparse
import html
import json
import re
import shutil
import sys
from datetime import datetime
from html.parser import HTMLParser
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
POSTS_DIR = ROOT / "_posts"
MEDIA_DIR = ROOT / "assets" / "tg"
MEDIA_URL = "/assets/tg"
TITLE_MAX = 80

VOID = {"br", "img", "meta", "link", "input", "hr"}
POST_FILE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}-tg-(\d+)\.(html|md)$")


# ---------- a tiny DOM ----------

class Node:
    __slots__ = ("tag", "attrs", "children", "parent")

    def __init__(self, tag, attrs=None, parent=None):
        self.tag = tag
        self.attrs = dict(attrs or {})
        self.children = []
        self.parent = parent

    @property
    def classes(self):
        return self.attrs.get("class", "").split()

    def has_class(self, *names):
        return all(n in self.classes for n in names)

    def find_all(self, *classes, tag=None):
        out = []
        for child in self.children:
            if isinstance(child, Node):
                if (tag is None or child.tag == tag) and child.has_class(*classes):
                    out.append(child)
                out.extend(child.find_all(*classes, tag=tag))
        return out

    def find(self, *classes, tag=None):
        found = self.find_all(*classes, tag=tag)
        return found[0] if found else None

    def text(self):
        parts = []
        for child in self.children:
            if isinstance(child, Node):
                parts.append("\n" if child.tag == "br" else child.text())
            else:
                parts.append(child)
        return "".join(parts)


class TreeBuilder(HTMLParser):
    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.root = Node("root")
        self.cur = self.root

    def handle_starttag(self, tag, attrs):
        node = Node(tag, attrs, self.cur)
        self.cur.children.append(node)
        if tag not in VOID:
            self.cur = node

    def handle_startendtag(self, tag, attrs):
        self.cur.children.append(Node(tag, attrs, self.cur))

    def handle_endtag(self, tag):
        node = self.cur
        while node is not self.root and node.tag != tag:
            node = node.parent
        if node is not self.root:
            self.cur = node.parent

    def handle_data(self, data):
        self.cur.children.append(data)


def parse_html(text):
    builder = TreeBuilder()
    builder.feed(text)
    return builder.root


# ---------- message text -> site HTML ----------

class Renderer:
    """Serialises a Telegram <div class="text"> into paragraphs of clean HTML."""

    def __init__(self, link_for_message):
        self.link_for_message = link_for_message
        self.blocks = []          # pre / blockquote pulled out as block elements

    def _token(self, html_block):
        self.blocks.append(html_block)
        return f"\n\n\x00{len(self.blocks) - 1}\x00\n\n"

    def inline(self, node, in_pre=False):
        out = []
        for child in node.children:
            if not isinstance(child, Node):
                out.append(html.escape(child, quote=False))
                continue
            tag = child.tag
            if tag == "br":
                out.append("\n")
            elif tag == "a":
                href = child.attrs.get("href", "")
                onclick = child.attrs.get("onclick", "")
                inner = self.inline(child, in_pre)
                if "ShowHashtag" in onclick or not href:
                    out.append(inner)
                elif href.startswith("#go_to_message"):
                    out.append(f'<a href="{self.link_for_message(href[len("#go_to_message"):])}">{inner}</a>')
                else:
                    out.append(f'<a href="{html.escape(href)}" target="_blank" rel="noopener">{inner}</a>')
            elif tag == "pre":
                out.append(self._token("<pre>" + self.inline(child, True).strip("\n") + "</pre>"))
            elif tag == "blockquote":
                body = self.paragraphs(self.inline(child))
                out.append(self._token("<blockquote>" + body + "</blockquote>"))
            elif tag == "span" and child.has_class("spoiler"):
                out.append('<span class="spoiler">' + self.inline(child, in_pre) + "</span>")
            elif tag in ("strong", "b", "em", "i", "u", "s", "del", "code"):
                t = {"b": "strong", "i": "em", "del": "s"}.get(tag, tag)
                inner = self.inline(child, in_pre)
                if tag == "code":
                    inner = inner.strip("\n")
                out.append(f"<{t}>{inner}</{t}>")
            else:
                out.append(self.inline(child, in_pre))
        return "".join(out)

    @staticmethod
    def paragraphs(flat):
        flat = re.sub(r"[ \t]*\n[ \t]*", "\n", flat)      # drop the export's indentation
        paras = []
        for para in re.split(r"\n\s*\n", flat.strip()):
            para = para.strip()
            if para:
                paras.append("<p>" + para.replace("\n", "<br>\n") + "</p>")
        return "\n".join(paras)

    def finish(self, body):
        def restore(m):
            return self.blocks[int(m.group(1))]
        body = re.sub(r"<p>\x00(\d+)\x00</p>", restore, body)
        return re.sub(r"\x00(\d+)\x00", restore, body)

    def render_text(self, text_node):
        if text_node.has_class("rich_message"):
            parts = []
            for block in text_node.children:
                if not isinstance(block, Node):
                    continue
                inner = self.inline(block).strip()
                if not inner:
                    continue
                if block.has_class("rich_heading"):
                    parts.append(f"<h2>{inner}</h2>")
                else:
                    parts.append(self.paragraphs(inner))
            return self.finish("\n".join(parts))
        return self.finish(self.paragraphs(self.inline(text_node)))


def plain_first_line(text_node):
    for line in text_node.text().splitlines():
        line = re.sub(r"\s+", " ", line).strip()
        if line and not re.fullmatch(r"(#\S+\s*)+", line):   # skip hashtag-only lines
            return line
    return ""


def make_title(first_line, date):
    first = first_line.strip(" :—-–")
    if not first:
        return "Пост от " + date.strftime("%d.%m.%Y")
    if len(first) <= TITLE_MAX:
        return first
    cut = first[:TITLE_MAX].rsplit(" ", 1)[0]
    return cut.rstrip(" ,.;:!?—-–") + "…"


# ---------- messages ----------

DATE_RE = re.compile(r"(\d{2})\.(\d{2})\.(\d{4}) (\d{2}):(\d{2}):(\d{2}) UTC([+-]\d{2}):(\d{2})")


def parse_date(title):
    m = DATE_RE.match(title or "")
    if not m:
        return None
    d, mo, y, h, mi, s, oh, om = m.groups()
    return datetime.strptime(f"{y}-{mo}-{d} {h}:{mi}:{s} {oh}{om}", "%Y-%m-%d %H:%M:%S %z")


class Message:
    def __init__(self, node):
        self.node = node
        self.id = int(node.attrs["id"][len("message"):])
        self.joined = node.has_class("joined")
        self.date = parse_date((node.find("date", "details") or Node("x")).attrs.get("title"))
        body = node.find("body")
        self.forwarded = body.find("forwarded", "body", tag="div") if body else None
        content = self.forwarded or body
        self.forwarded_from = None
        if self.forwarded:
            fn = self.forwarded.find("from_name")
            if fn:
                self.forwarded_from = re.sub(r"\s+", " ", "".join(
                    c for c in fn.children if isinstance(c, str))).strip()
        reply = node.find("reply_to")
        self.reply_to = None
        if reply:
            a = reply.find_all(tag="a")
            if a and a[0].attrs.get("href", "").startswith("#go_to_message"):
                self.reply_to = int(a[0].attrs["href"][len("#go_to_message"):])
        self.text_node = next((t for t in content.find_all("text", tag="div")
                               if t.parent is content), None)
        self.photos = [a.attrs["href"] for a in content.find_all("photo_wrap", tag="a")]
        self.photos += [a.attrs["href"] for a in content.find_all("media_photo", tag="a")
                        if a.attrs.get("href")]
        self.has_video = bool(content.find("media_video"))
        self.has_other_media = bool(content.find("media_file") or content.find("media_audio_file")
                                    or content.find("media_voice_message"))
        self.poll = content.find("media_poll")

    @property
    def is_empty(self):
        return not (self.text_node and self.text_node.text().strip()) and not self.photos \
            and not self.has_video and not self.poll and not self.has_other_media


def read_messages(root):
    out = []
    for node in root.find_all("message", "default", tag="div"):
        if not node.attrs.get("id", "").startswith("message"):
            continue
        msg = Message(node)
        if msg.date and not msg.is_empty:
            out.append(msg)
    return out


def group_albums(messages):
    """Photos posted together arrive as 'joined' messages with the same timestamp."""
    groups = []
    for msg in messages:
        prev = groups[-1][-1] if groups else None
        if (prev and msg.joined and msg.photos and prev.photos and msg.date == prev.date
                and not (msg.text_node and prev.text_node)):
            groups[-1].append(msg)
        else:
            groups.append([msg])
    return groups


def render_poll(poll):
    q = poll.find("question")
    question = html.escape(q.text().strip()) if q else ""
    answers = []
    for a in poll.find_all("answer"):
        label = "".join(c for c in a.children if isinstance(c, str)).strip().lstrip("- ").strip()
        details = a.find("details")
        votes = details.text().strip() if details else ""
        answers.append(f"<li>{html.escape(label)} <span class=\"tg-votes\">{html.escape(votes)}</span></li>")
    return (f'<div class="tg-poll"><p class="tg-poll-question">Опрос: {question}</p>'
            f'<ul>{"".join(answers)}</ul></div>')


def copy_photo(export_dir, rel, post_id, index):
    src = export_dir / rel
    if not src.exists():
        return None
    MEDIA_DIR.mkdir(parents=True, exist_ok=True)
    target = MEDIA_DIR / f"tg-{post_id}-{index}{src.suffix.lower()}"
    if not target.exists() or target.stat().st_size != src.stat().st_size:
        shutil.copyfile(src, target)
    return f"{MEDIA_URL}/{target.name}"


def build_post(export_dir, group, link_base, link_for_message):
    first = group[0]
    text_msg = next((m for m in group if m.text_node and m.text_node.text().strip()), None)
    date = first.date
    renderer = Renderer(link_for_message)

    body = []
    if first.reply_to:
        body.append(f'<p class="tg-reply">В ответ на <a href="{link_for_message(first.reply_to)}">этот пост</a></p>')
    if first.forwarded_from:
        body.append(f'<p class="tg-forwarded">Переслано от {html.escape(first.forwarded_from)}</p>')

    photos = []
    n = 0
    for msg in group:
        for rel in msg.photos:
            n += 1
            url = copy_photo(export_dir, rel, first.id, n)
            if url:
                photos.append(url)
    if photos:
        imgs = "\n".join(f'  <a href="{u}"><img src="{u}" alt="" loading="lazy"></a>' for u in photos)
        body.append(f'<div class="tg-photos">\n{imgs}\n</div>')

    first_line = ""
    if text_msg:
        rendered = renderer.render_text(text_msg.text_node)
        if rendered:
            body.append(rendered)
        first_line = plain_first_line(text_msg.text_node)

    for msg in group:
        if msg.poll:
            body.append(render_poll(msg.poll))
    if any(m.has_video for m in group):
        note = "В оригинале к посту приложено видео"
        if link_base:
            note += f', <a href="{link_base}/{first.id}" target="_blank" rel="noopener">смотреть в Telegram</a>'
        body.append(f'<p class="tg-media-note">{note}.</p>')

    front = {
        "layout": "post",
        "title": make_title(first_line, date),
        "date": date.strftime("%Y-%m-%d %H:%M:%S %z"),
        "permalink": f"/tg/{first.id}/",
        "telegram_id": first.id,
    }
    if link_base:
        front["telegram"] = f"{link_base}/{first.id}"

    lines = ["---"]
    for key, value in front.items():
        lines.append(f"{key}: {json.dumps(value, ensure_ascii=False) if isinstance(value, str) else value}")
    lines += ["---", "{% raw %}", "\n\n".join(body), "{% endraw %}", ""]
    return first.id, f"{date.strftime('%Y-%m-%d')}-tg-{first.id}.html", "\n".join(lines)


def existing_posts():
    found = {}
    for path in POSTS_DIR.glob("*-tg-*"):
        m = POST_FILE_RE.match(path.name)
        if m:
            found[int(m.group(1))] = path
    return found


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("export_dir", type=Path, help="folder with messages.html and photos/")
    parser.add_argument("--post-link-base", default="", help="base URL for links to original posts")
    parser.add_argument("--clean", action="store_true", help="delete imported posts missing from this export")
    args = parser.parse_args()

    export_dir = args.export_dir.resolve()
    link_base = args.post_link_base.rstrip("/")
    files = sorted(export_dir.glob("messages*.html"),
                   key=lambda p: int(re.sub(r"\D", "", p.stem) or 0))
    if not files:
        sys.exit(f"no messages.html in {export_dir}")

    messages = []
    for path in files:
        messages.extend(read_messages(parse_html(path.read_text(encoding="utf-8"))))
    messages.sort(key=lambda m: m.id)
    groups = group_albums(messages)

    # message id -> post id (album parts point at the album's first message)
    post_of = {m.id: g[0].id for g in groups for m in g}

    def link_for_message(mid):
        return f"/tg/{post_of.get(int(mid), int(mid))}/"

    existing = existing_posts()
    written = updated = skipped = 0
    seen = set()
    POSTS_DIR.mkdir(exist_ok=True)
    for group in groups:
        post_id, filename, content = build_post(export_dir, group, link_base, link_for_message)
        seen.add(post_id)
        path = POSTS_DIR / filename
        old = existing.get(post_id)
        if old and old != path:
            old.unlink()
        if path.exists() and path.read_text(encoding="utf-8") == content:
            skipped += 1
            continue
        path.write_text(content, encoding="utf-8")
        updated += bool(old)
        written += not old

    removed = 0
    if args.clean:
        for post_id, path in existing.items():
            if post_id not in seen:
                path.unlink()
                removed += 1

    print(f"{len(messages)} messages -> {len(groups)} posts: "
          f"{written} new, {updated} updated, {skipped} unchanged, {removed} removed")


if __name__ == "__main__":
    main()
