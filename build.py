#!/usr/bin/env python3
"""
Site generator for rashedhindash.github.io

Standard library only. No pip install, no npm, no build tools.
If Python runs, this runs.

    python build.py           -> build the site into _site/
    python build.py --serve   -> build, open a local preview, rebuild on save
    python build.py --drafts  -> include posts marked `draft: true`

Everything you actually edit lives in  content/  and  static/ .
You should never need to open this file.
"""

from __future__ import annotations

import html
import json
import os
import re
import shutil
import sys
import threading
import time
import webbrowser
from datetime import datetime, timezone
from pathlib import Path
from xml.sax.saxutils import escape as xml_escape

ROOT = Path(__file__).resolve().parent
CONTENT = ROOT / "content"
THEME = ROOT / "theme"
STATIC = ROOT / "static"
OUT = ROOT / "_site"

SITE: dict = {}
BUILD_ID = str(int(time.time()))


# --------------------------------------------------------------------------
# small helpers
# --------------------------------------------------------------------------

def slugify(text: str) -> str:
    text = re.sub(r"[^\w\s-]", "", str(text).lower())
    text = re.sub(r"[\s_-]+", "-", text).strip("-")
    return text or "item"


def url(path: str) -> str:
    """Make a link absolute against the site's base path."""
    if not path:
        return ""
    if re.match(r"^(https?:|mailto:|tel:|#|data:)", path):
        return path
    base = SITE.get("base", "").rstrip("/")
    if not path.startswith("/"):
        path = "/" + path
    return base + path


def esc(text) -> str:
    return html.escape(str(text or ""), quote=True)


def parse_date(value):
    if not value:
        return None
    if isinstance(value, datetime):
        return value
    # A time of day is optional; it only orders two posts from the same day.
    for fmt in ("%Y-%m-%d %H:%M", "%Y-%m-%d", "%Y/%m/%d", "%d-%m-%Y", "%Y-%m", "%Y"):
        try:
            return datetime.strptime(str(value).strip(), fmt)
        except ValueError:
            continue
    return None


def human_date(value) -> str:
    dt = parse_date(value)
    if not dt:
        return str(value or "")
    return dt.strftime("%d %b %Y").lstrip("0")


def short_date(value) -> str:
    dt = parse_date(value)
    if not dt:
        return str(value or "")
    return dt.strftime("%b %Y")


class Raw(str):
    """A string that is already safe HTML and must not be escaped again."""


def slide_images(url_dir) -> list:
    """Every image in a static/ folder, in filename order.

    Lets a deck be re-exported by dropping new files in, no list to maintain.
    """
    path = str(url_dir or "")
    if not path.startswith("/static/"):
        return []
    folder = STATIC / path[len("/static/"):].strip("/")
    if not folder.is_dir():
        return []
    names = sorted(p.name for p in folder.iterdir()
                   if p.suffix.lower() in (".jpg", ".jpeg", ".png", ".webp"))
    return ["%s/%s" % (path.rstrip("/"), n) for n in names]


def local_size(url_path) -> str:
    """Human-readable size of a file in static/, read at build time.

    Means download buttons state the real size without anyone maintaining it
    by hand. Replace the file and the number follows.
    """
    path = str(url_path or "")
    if not path.startswith("/static/"):
        return ""
    target = STATIC / path[len("/static/"):]
    if not target.exists():
        return ""
    size = target.stat().st_size
    if size >= 1048576:
        return "%.1f MB" % (size / 1048576)
    return "%d KB" % max(1, round(size / 1024))


def as_list(value):
    if value is None or value == "":
        return []
    if isinstance(value, list):
        return [v for v in value if str(v).strip()]
    return [v.strip() for v in str(value).split(",") if v.strip()]


# --------------------------------------------------------------------------
# front matter  (the `---` block at the top of every content file)
# --------------------------------------------------------------------------

def _scalar(v: str):
    v = v.strip()
    if len(v) >= 2 and v[0] == v[-1] and v[0] in "\"'":
        return v[1:-1]
    low = v.lower()
    if low in ("true", "yes"):
        return True
    if low in ("false", "no"):
        return False
    return v


def _parse_meta_lines(lines) -> dict:
    meta: dict = {}
    i, n = 0, len(lines)
    while i < n:
        raw = lines[i]
        if not raw.strip() or raw.lstrip().startswith("#"):
            i += 1
            continue
        m = re.match(r"^([A-Za-z0-9_-]+):\s*(.*)$", raw)
        if not m:
            i += 1
            continue
        key, val = m.group(1), m.group(2).strip()

        # multi-line block:   key: |
        if val in ("|", ">"):
            block, i = [], i + 1
            while i < n and (not lines[i].strip() or lines[i].startswith((" ", "\t"))):
                block.append(lines[i].strip() if val == ">" else re.sub(r"^ {1,4}|\t", "", lines[i]))
                i += 1
            meta[key] = ("\n" if val == "|" else " ").join(block).strip()
            continue

        # block list:   key:
        #                 - one
        if val == "":
            items, j = [], i + 1
            while j < n and re.match(r"^\s+-\s+", lines[j]):
                items.append(_scalar(re.sub(r"^\s+-\s+", "", lines[j])))
                j += 1
            if items:
                meta[key], i = items, j
                continue
            meta[key] = ""
            i += 1
            continue

        # inline list:  key: [a, b]
        if val.startswith("[") and val.endswith("]"):
            inner = val[1:-1].strip()
            meta[key] = [_scalar(p) for p in inner.split(",") if p.strip()] if inner else []
        else:
            meta[key] = _scalar(val)
        i += 1
    return meta


def parse_front_matter(text: str):
    text = text.replace("\r\n", "\n").lstrip("﻿")
    if not text.startswith("---"):
        return {}, text
    lines = text.split("\n")
    end = None
    for i in range(1, len(lines)):
        if lines[i].strip() == "---":
            end = i
            break
    if end is None:
        return {}, text
    return _parse_meta_lines(lines[1:end]), "\n".join(lines[end + 1:])


# --------------------------------------------------------------------------
# markdown  (a focused subset: everything you need, nothing you don't)
# --------------------------------------------------------------------------

BLOCK_TAGS = r"(?:div|section|figure|figcaption|iframe|video|audio|table|p|ul|ol|li|img|blockquote|details|summary|h[1-6]|span|a|br|hr|picture|source)"


def _emphasis(t: str) -> str:
    t = re.sub(r"\*\*\*(.+?)\*\*\*", r"<strong><em>\1</em></strong>", t)
    t = re.sub(r"\*\*(.+?)\*\*", r"<strong>\1</strong>", t)
    t = re.sub(r"(?<![\w*])\*(?!\s)(.+?)(?<!\s)\*(?![\w*])", r"<em>\1</em>", t)
    t = re.sub(r"(?<![\w_])_(?!\s)(.+?)(?<!\s)_(?![\w_])", r"<em>\1</em>", t)
    t = re.sub(r"~~(.+?)~~", r"<del>\1</del>", t)
    return t


def inline(text: str) -> str:
    """Inline markdown -> html. Escapes first, so raw html here is shown literally."""
    stash: list = []

    def keep(fragment: str) -> str:
        stash.append(fragment)
        return "\x00%d\x00" % (len(stash) - 1)

    text = html.escape(str(text), quote=False)

    text = re.sub(r"`([^`]+)`", lambda m: keep("<code>%s</code>" % m.group(1)), text)

    text = re.sub(
        r"!\[([^\]]*)\]\(([^)\s]+)(?:\s+\"([^\"]*)\")?\)",
        lambda m: keep(
            '<img src="%s" alt="%s"%s loading="lazy" decoding="async">'
            % (esc(url(m.group(2))), esc(m.group(1)),
               ' title="%s"' % esc(m.group(3)) if m.group(3) else "")
        ),
        text,
    )

    def _link(m):
        label, href = m.group(1), m.group(2)
        external = href.startswith("http")
        attrs = ' target="_blank" rel="noopener noreferrer"' if external else ""
        return keep('<a href="%s"%s>%s</a>' % (esc(url(href)), attrs, _emphasis(label)))

    text = re.sub(r"\[([^\]]+)\]\(([^)\s]+)\)", _link, text)

    text = re.sub(
        r"(?<![\"=\w])(https?://[^\s<)\]]+)",
        lambda m: keep('<a href="%s" target="_blank" rel="noopener noreferrer">%s</a>'
                       % (esc(m.group(1)), m.group(1))),
        text,
    )

    text = _emphasis(text)

    for _ in range(3):  # placeholders can nest (e.g. an image inside a link)
        if "\x00" not in text:
            break
        for i, fragment in enumerate(stash):
            text = text.replace("\x00%d\x00" % i, fragment)
    return text


def _is_block_start(line: str) -> bool:
    s = line.strip()
    return bool(
        not s
        or s.startswith(("```", "> ", "::", "|"))
        or re.match(r"^#{1,6}\s", s)
        or re.match(r"^([-*+]|\d+\.)\s+", s)
        or re.match(r"^(\*\s*){3,}$|^(-\s*){3,}$|^(_\s*){3,}$", s)
        or re.match(r"^<%s\b" % BLOCK_TAGS, s)
    )


def _build_list(items, idx, indent):
    tag = "ol" if items[idx][1] else "ul"
    parts = ["<%s>" % tag]
    while idx < len(items) and items[idx][0] >= indent:
        if items[idx][0] > indent:
            if len(parts) > 1 and parts[-1].endswith("</li>"):
                sub, idx = _build_list(items, idx, items[idx][0])
                parts[-1] = parts[-1][: -len("</li>")] + sub + "</li>"
            else:
                sub, idx = _build_list(items, idx, items[idx][0])
                parts.append("<li>%s</li>" % sub)
            continue
        body = " ".join(items[idx][2]).strip()
        parts.append("<li>%s</li>" % inline(body))
        idx += 1
    parts.append("</%s>" % tag)
    return "".join(parts), idx


def _render_list(buf):
    items = []
    for line in buf:
        m = re.match(r"^(\s*)([-*+]|\d+\.)\s+(.*)$", line)
        if m:
            depth = len(m.group(1).replace("\t", "    "))
            ordered = m.group(2) not in ("-", "*", "+")
            items.append([depth, ordered, [m.group(3)]])
        elif items and line.strip():
            items[-1][2].append(line.strip())
    if not items:
        return ""
    out, _ = _build_list(items, 0, items[0][0])
    return out


REFERENCE_HEADINGS = {"references", "reference", "bibliography", "works cited"}


def render_markdown(text: str) -> str:
    lines = str(text).replace("\r\n", "\n").split("\n")
    out, i, n = [], 0, len(lines)
    # Under a "## References" heading every paragraph is a reference entry,
    # so the source holds plain reference text and no markup.
    in_refs = False

    while i < n:
        line, s = lines[i], lines[i].strip()

        if not s:
            i += 1
            continue

        if s.startswith("```"):
            lang, i, buf = s[3:].strip(), i + 1, []
            while i < n and not lines[i].strip().startswith("```"):
                buf.append(lines[i])
                i += 1
            i += 1
            cls = ' class="lang-%s"' % slugify(lang) if lang else ""
            out.append("<pre><code%s>%s</code></pre>"
                       % (cls, html.escape("\n".join(buf), quote=False)))
            continue

        # HTML comments are notes to yourself - they must never reach the page.
        # Checked after code fences so a fenced example can still show one.
        if s.startswith("<!--"):
            while i < n and "-->" not in lines[i]:
                i += 1
            i += 1
            continue

        if s.startswith("::"):
            out.append(shortcode(s))
            i += 1
            continue

        if re.match(r"^<%s\b" % BLOCK_TAGS, s):
            buf = []
            while i < n and lines[i].strip():
                buf.append(lines[i])
                i += 1
            out.append("\n".join(buf))
            continue

        if re.match(r"^(\*\s*){3,}$|^(-\s*){3,}$|^(_\s*){3,}$", s):
            out.append("<hr>")
            i += 1
            continue

        m = re.match(r"^(#{1,6})\s+(.*)$", s)
        if m:
            level, txt = len(m.group(1)), m.group(2).strip()
            in_refs = level == 2 and txt.lower() in REFERENCE_HEADINGS
            out.append('<h%d id="%s">%s</h%d>' % (level, slugify(txt), inline(txt), level))
            i += 1
            continue

        if s.startswith(">"):
            buf = []
            while i < n and lines[i].strip().startswith(">"):
                buf.append(re.sub(r"^\s*>\s?", "", lines[i]))
                i += 1
            out.append("<blockquote>%s</blockquote>" % render_markdown("\n".join(buf)))
            continue

        if s.startswith("|") and i + 1 < n and re.match(r"^\s*\|[\s:|-]+\|\s*$", lines[i + 1]):
            head = [c.strip() for c in s.strip().strip("|").split("|")]
            i += 2
            rows = []
            while i < n and lines[i].strip().startswith("|"):
                rows.append([c.strip() for c in lines[i].strip().strip("|").split("|")])
                i += 1
            thead = "".join("<th>%s</th>" % inline(c) for c in head)
            tbody = "".join(
                "<tr>%s</tr>" % "".join("<td>%s</td>" % inline(c) for c in r) for r in rows
            )
            out.append('<div class="table-wrap"><table><thead><tr>%s</tr></thead>'
                       "<tbody>%s</tbody></table></div>" % (thead, tbody))
            continue

        if re.match(r"^([-*+]|\d+\.)\s+", s):
            buf = []
            while i < n:
                cur = lines[i]
                if cur.strip():
                    if re.match(r"^\s*([-*+]|\d+\.)\s+", cur) or cur.startswith(("  ", "\t")):
                        buf.append(cur)
                        i += 1
                        continue
                    break
                nxt = i + 1
                if nxt < n and (re.match(r"^\s*([-*+]|\d+\.)\s+", lines[nxt])
                                or lines[nxt].startswith(("  ", "\t"))):
                    i = nxt
                    continue
                break
            out.append(_render_list(buf))
            continue

        buf = []
        while i < n and lines[i].strip() and not (buf and _is_block_start(lines[i])):
            buf.append(lines[i].strip())
            i += 1
        out.append(('<p class="cite">%s</p>' if in_refs else "<p>%s</p>") % inline(" ".join(buf)))

    return "\n".join(p for p in out if p)


# --------------------------------------------------------------------------
# video embeds  (Google Drive first, YouTube + Vimeo + raw files too)
# --------------------------------------------------------------------------

RE_YT = re.compile(r"(?:youtube\.com/(?:watch\?v=|embed/|shorts/|live/)|youtu\.be/|^youtube:|^yt:)([A-Za-z0-9_-]{6,})")
RE_DRIVE = re.compile(r"(?:drive\.google\.com/(?:file/d/|open\?id=|uc\?(?:export=\w+&)?id=)|^drive:|^gdrive:)([A-Za-z0-9_-]{10,})")
# Unlisted Vimeo links carry a privacy hash after the id, which the player
# needs as ?h= or it refuses to load.
RE_VIMEO = re.compile(r"(?:vimeo\.com/(?:video/)?|^vimeo:)(\d+)(?:/([A-Za-z0-9]+))?")


def video_source(spec: str):
    """Return (iframe_src, poster_url, kind) for any video link you paste in."""
    spec = (spec or "").strip()
    if not spec:
        return None

    m = RE_DRIVE.search(spec)
    if m:
        fid = m.group(1)
        return ("https://drive.google.com/file/d/%s/preview" % fid,
                "https://drive.google.com/thumbnail?id=%s&sz=w1600" % fid,
                "drive")

    m = RE_YT.search(spec)
    if m:
        vid = m.group(1)
        return ("https://www.youtube-nocookie.com/embed/%s?autoplay=1&rel=0" % vid,
                "https://i.ytimg.com/vi/%s/maxresdefault.jpg" % vid,
                "youtube")

    m = RE_VIMEO.search(spec)
    if m:
        src = "https://player.vimeo.com/video/%s?autoplay=1" % m.group(1)
        if m.group(2):
            src += "&h=%s" % m.group(2)
        return (src, "", "vimeo")

    if re.search(r"\.(mp4|webm|mov|m4v)(\?.*)?$", spec, re.I):
        return (url(spec), "", "file")

    return None


def video_embed(spec: str, caption: str = "", poster: str = "", hit: str = "") -> str:
    src = video_source(spec)
    if not src:
        return ""
    embed_src, auto_poster, kind = src
    poster = url(poster) if poster else auto_poster
    cap = '<figcaption>%s</figcaption>' % inline(caption) if caption else ""

    if kind == "file":
        media = ('<video controls preload="metadata"%s playsinline>'
                 '<source src="%s"></video>'
                 % (' poster="%s"' % esc(poster) if poster else "", esc(embed_src)))
        return '<figure class="embed embed--file">%s%s</figure>' % (media, cap)

    # YouTube's maxres thumbnail doesn't exist for every video, so fall back to
    # the one that always does. Anywhere else, a missing poster just disappears
    # and leaves the play button on a clean panel.
    if kind == "youtube":
        fallback = (' onerror="this.onerror=null;'
                    "this.src=this.src.replace('maxresdefault','hqdefault')\"")
    else:
        fallback = ' onerror="this.remove()"'

    poster_img = ('<img src="%s" alt="" loading="lazy" decoding="async"%s>'
                  % (esc(poster), fallback)) if poster else ""

    return (
        '<figure class="embed embed--%s">'
        '<div class="embed-frame">'
        '<button class="embed-play" type="button" data-embed="%s"%s aria-label="Play video">'
        '%s<span class="embed-play-btn" aria-hidden="true"><svg viewBox="0 0 24 24" '
        'width="26" height="26"><path d="M8 5.5v13l11-6.5z" fill="currentColor"/></svg></span>'
        "</button></div>%s</figure>"
        % (kind, esc(embed_src),
           hit_attr("video", hit) if hit else "", poster_img, cap)
    )


def shortcode(line: str) -> str:
    body = line.strip()[2:].strip()
    name, _, rest = body.partition(" ")
    rest = rest.strip()

    if name == "video":
        spec, _, caption = rest.partition("|")
        return video_embed(spec.strip(), caption.strip())

    if name == "note":
        return '<aside class="note">%s</aside>' % inline(rest)

    if name == "cite":
        # A reference entry, hanging-indented the way a bibliography is set.
        return '<p class="cite">%s</p>' % inline(rest)

    if name == "image":
        parts = rest.split("|")
        src = parts[0].strip()
        caption = parts[1].strip() if len(parts) > 1 else ""
        cap = "<figcaption>%s</figcaption>" % inline(caption) if caption else ""
        return ('<figure class="figure"><img src="%s" alt="%s" loading="lazy" '
                'decoding="async">%s</figure>' % (esc(url(src)), esc(caption), cap))

    if name == "grid":
        srcs = [s.strip() for s in rest.split("|") if s.strip()]
        cells = "".join('<img src="%s" alt="" loading="lazy" decoding="async">'
                        % esc(url(s)) for s in srcs)
        return '<div class="figure-grid">%s</div>' % cells

    return ""


# --------------------------------------------------------------------------
# content loading
# --------------------------------------------------------------------------

COLLECTIONS = {
    "work": {
        "path": "/work/",
        "title": "Work",
        "blurb": "Animation, direction and design. Selected projects and breakdowns.",
        "layout": "grid",
    },
    "workshops": {
        "path": "/workshops/",
        "title": "Workshops",
        "blurb": "Masterclasses and taught sessions. Each one keeps its slides, "
                 "a write-up of what it covered, and the recording where there is one.",
        "layout": "workshop",
    },
    # Not tutorials: animation made to try something out. Surfaced on the home
    # page; each shot gets a page discussing what it was investigating.
    "personal": {
        "path": "/personal/",
        "title": "Personal Work",
        "blurb": "Test shots and studies. Animation made to investigate "
                 "something rather than to a brief, each one written up.",
        "layout": "video",
    },
    "research": {
        "path": "/research/",
        "title": "Research",
        "blurb": "Non-traditional research outputs, creative works, exhibitions and writing "
                 "with a research contribution.",
        "layout": "list",
    },
    "documentation": {
        "path": "/documentation/",
        "title": "Documentation",
        "blurb": "Documentation of practice: how the work was made, what the "
                 "decisions were, and what it turned out to be about.",
        "layout": "list",
    },
    "tools": {
        "path": "/tools/",
        "title": "Tools",
        "blurb": "Software I build and maintain, with documentation.",
        "layout": "cards",
    },
}


# A "hub" is a section split into categories, each with a banner: an index of
# categories, then a page per category listing its items. Rigs and Tutorials
# both work this way; they differ only in how a single item is drawn.
HUBS = {
    "rigs": {
        "path": "/rigs/",
        "title": "Rigs",
        "blurb": "Free character and prop rigs for 3ds Max, grouped by what "
                 "they're built to teach.",
        "categories": "rig-categories",
        "items": "rigs",
        "card": "rig",
        # Each rig gets its own page: what it teaches, how to practise on it.
        "item_pages": True,
    },
    "tutorials": {
        "path": "/tutorials/",
        "title": "Tutorials",
        "blurb": "Video walkthroughs, recorded in 3ds Max. Press play. Nothing "
                 "loads until you do.",
        "categories": "tutorial-categories",
        "items": "tutorials",
        "card": "tutorial",
        # "auto": a tutorial gets its own page once it has something written
        # about it. Until then the card just plays in place.
        "item_pages": "auto",
    },
}

# collection folder -> hub path, so Entry can work out its own URL
HUB_OF_CATEGORY = {h["categories"]: h["path"] for h in HUBS.values()}
HUB_OF_ITEM = {h["items"]: h["path"] for h in HUBS.values()}
# Which hubs give each item a page of its own rather than an anchor on the
# category page.
HUB_ITEM_PAGES = {h["items"]: h.get("item_pages", False) for h in HUBS.values()}


class Entry:
    def __init__(self, collection, path, meta, body):
        self.collection = collection
        self.source = path
        self.meta = meta
        self.body = body
        self.slug = str(meta.get("slug") or path.stem)
        self.title = str(meta.get("title") or path.stem.replace("-", " ").title())
        self.summary = str(meta.get("summary") or meta.get("description") or "")
        self.date = parse_date(meta.get("date"))
        self.tags = as_list(meta.get("tags"))
        self.cover = meta.get("cover") or ""
        self.draft = bool(meta.get("draft"))
        self.featured = bool(meta.get("featured"))
        if collection == "docs":
            tool = slugify(meta.get("tool") or "misc")
            self.url = "/tools/%s/%s/" % (tool, self.slug)
        elif collection in HUB_OF_CATEGORY:
            self.url = "%s%s/" % (HUB_OF_CATEGORY[collection], self.slug)
        elif collection in HUB_OF_ITEM:
            category = slugify(meta.get("category") or "misc")
            wants = HUB_ITEM_PAGES.get(collection)
            if wants == "auto":
                wants = bool(body.strip())
            if wants:
                self.url = "%s%s/%s/" % (HUB_OF_ITEM[collection], category, self.slug)
            else:
                # No page of its own: the item lives on its category page, so
                # the URL is an anchor into it.
                self.url = "%s%s/#%s" % (HUB_OF_ITEM[collection], category, self.slug)
        elif collection == "pages":
            self.url = "/%s/" % self.slug
        else:
            conf = COLLECTIONS[collection]
            if conf.get("entry_pages", True):
                self.url = "%s%s/" % (conf["path"], self.slug)
            else:
                self.url = "%s#%s" % (conf["path"], self.slug)

    @property
    def html(self):
        return render_markdown(self.body)

    def get(self, key, default=""):
        return self.meta.get(key, default)


def load_collection(name: str, folder: str, include_drafts: bool):
    directory = CONTENT / folder
    entries = []
    if not directory.exists():
        return entries
    for path in sorted(directory.glob("*.md")):
        if path.name.startswith("_"):
            continue
        meta, body = parse_front_matter(path.read_text(encoding="utf-8"))
        entry = Entry(name, path, meta, body)
        if entry.draft and not include_drafts:
            continue
        entries.append(entry)
    entries.sort(
        key=lambda e: (
            e.meta.get("order") is None,
            int(e.meta.get("order") or 0),
            -(e.date.timestamp() if e.date else 0),
            e.title.lower(),
        )
    )
    return entries


# --------------------------------------------------------------------------
# page furniture
# --------------------------------------------------------------------------

def nav_html(current: str) -> str:
    items = []
    for item in SITE.get("nav", []):
        href = item.get("href", "/")
        active = current.startswith(href) and href != "/" or current == href
        items.append('<a class="nav-link%s" href="%s"%s>%s</a>'
                     % (" is-active" if active else "", esc(url(href)),
                        ' aria-current="page"' if active else "", esc(item.get("label", ""))))
    return "".join(items)


def kicker(text: str) -> str:
    return '<span class="kicker">%s</span>' % esc(text) if text else ""


def tag_row(tags) -> str:
    if not tags:
        return ""
    return '<ul class="tags">%s</ul>' % "".join(
        "<li>%s</li>" % esc(t) for t in tags
    )


def count_slot(kind: str, slug: str) -> str:
    """An empty slot the browser fills in from the counts API.

    No figure is ever written into the page. If the API is unset or
    unreachable the slot simply stays hidden, so the layout is unchanged.
    """
    return ('<span class="count" data-count="%s:%s" hidden></span>'
            % (kind, esc(slug)))


def hit_attr(kind: str, slug: str) -> str:
    """Marks a control whose activation should record one hit."""
    return ' data-hit="%s:%s"' % (kind, esc(slug))


def meta_row(pairs) -> str:
    cells = [
        '<div class="meta-cell"><dt>%s</dt><dd>%s</dd></div>'
        % (esc(k), v if isinstance(v, Raw) else inline(str(v)))
        for k, v in pairs if v
    ]
    return '<dl class="meta-grid">%s</dl>' % "".join(cells) if cells else ""


def card_media(entry: Entry, ratio: str = "16 / 9") -> str:
    preview = entry.get("preview")

    image = str(entry.cover or "")
    if image:
        image = url(image)
    else:
        src = video_source(str(entry.get("video") or ""))
        image = src[1] if src else ""

    # The monogram sits underneath the thumbnail. If the thumbnail 404s, an
    # unshared Drive file is the usual reason, the image removes itself and
    # the monogram shows through, rather than a broken-image icon.
    inner = '<span class="card-mark" aria-hidden="true">%s</span>' % esc(
        entry.title[:2].upper())
    if image:
        inner += ('<img src="%s" alt="" loading="lazy" decoding="async" '
                  'onerror="this.remove()">' % esc(image))
    if preview:
        inner += ('<video class="card-preview" muted loop playsinline preload="none">'
                  '<source src="%s"></video>' % esc(url(str(preview))))
    return ('<div class="card-media" style="--ratio:%s">%s</div>' % (ratio, inner))


def work_card(entry: Entry, index: int = 0) -> str:
    year = entry.date.strftime("%Y") if entry.date else str(entry.get("year") or "")
    role = str(entry.get("role") or "")
    return (
        '<a class="card card--work" href="%s" data-reveal style="--i:%d">'
        "%s"
        '<div class="card-body">'
        '<h3 class="card-title">%s</h3>'
        '<p class="card-meta">%s</p>'
        "</div></a>"
        % (esc(url(entry.url)), index, card_media(entry), esc(entry.title),
           esc(" · ".join([p for p in (role, year) if p])))
    )


def list_row(entry: Entry, index: int = 0, label_field: str = "") -> str:
    label = str(entry.get(label_field) or "") if label_field else ""
    when = short_date(entry.date) if entry.date else str(entry.get("year") or "")
    return (
        '<a class="row" href="%s" data-reveal style="--i:%d">'
        '<span class="row-when">%s</span>'
        '<span class="row-main"><span class="row-title">%s</span>%s</span>'
        '<span class="row-label">%s</span>'
        '<span class="row-arrow" aria-hidden="true">&#8599;</span>'
        "</a>"
        % (esc(url(entry.url)), index, esc(when), esc(entry.title),
           '<span class="row-sum">%s</span>' % esc(entry.summary) if entry.summary else "",
           esc(label))
    )


def tutorial_card(entry: Entry, index: int = 0) -> str:
    """Plays in place, unless the tutorial has a write-up to link to."""
    if "#" not in entry.url:
        return study_card(entry, index)

    source = video_source(str(entry.get("video") or ""))
    if not source:
        return ""
    embed_src, auto_poster, _kind = source

    poster = str(entry.get("thumb") or entry.cover or "")
    poster = url(poster) if poster else auto_poster

    bits = [b for b in (str(entry.get("software") or ""),
                        str(entry.get("level") or ""),
                        str(entry.get("duration") or "")) if b]

    return (
        '<article class="tut" id="%s" data-reveal style="--i:%d">'
        '<div class="embed-frame tut-frame">'
        '<button class="embed-play" type="button" data-embed="%s"%s aria-label="Play %s">'
        '%s<span class="embed-play-btn" aria-hidden="true">'
        '<svg viewBox="0 0 24 24" width="24" height="24">'
        '<path d="M8 5.5v13l11-6.5z" fill="currentColor"/></svg></span>'
        "</button></div>"
        '<div class="tut-body"><h3 class="tut-title">%s</h3>%s%s</div>'
        "</article>"
        % (esc(entry.slug), index, esc(embed_src),
           hit_attr("video", entry.slug), esc(entry.title),
           ('<img src="%s" alt="" loading="lazy" decoding="async" '
            'onerror="this.remove()">' % esc(poster)) if poster else "",
           esc(entry.title),
           '<p class="tut-meta">%s</p>' % esc(" · ".join(bits)) if bits else "",
           count_slot("video", entry.slug))
    )


def study_card(entry: Entry, index: int = 0) -> str:
    """A video card that links to its write-up instead of playing in place."""
    source = video_source(str(entry.get("video") or ""))
    poster = str(entry.get("thumb") or entry.cover or "")
    poster = url(poster) if poster else (source[1] if source else "")

    bits = [b for b in (str(entry.get("software") or ""),
                        str(entry.get("duration") or "")) if b]

    return (
        '<a class="tut tut--link" href="%s" data-reveal style="--i:%d">'
        '<div class="embed-frame tut-frame">'
        '%s<span class="embed-play-btn tut-glyph" aria-hidden="true">'
        '<svg viewBox="0 0 24 24" width="24" height="24">'
        '<path d="M8 5.5v13l11-6.5z" fill="currentColor"/></svg></span></div>'
        '<div class="tut-body"><h3 class="tut-title">%s</h3>%s%s%s</div>'
        "</a>"
        % (esc(url(entry.url)), index,
           ('<img src="%s" alt="" loading="lazy" decoding="async" '
            'onerror="this.remove()">' % esc(poster)) if poster else "",
           esc(entry.title),
           '<p class="tut-sum">%s</p>' % esc(entry.summary) if entry.summary else "",
           '<p class="tut-meta">%s</p>' % esc(" · ".join(bits)) if bits else "",
           count_slot("video", entry.slug))
    )


CARD_RENDERERS = {"rig": lambda e, i: rig_card(e, i),
                  "tutorial": lambda e, i: tutorial_card(e, i)}


def group_by_series(items):
    """[(series_name, [items])], ungrouped items first.

    Series are ordered by the lowest `series_order` any of their items declares,
    falling back to the order they first appear.
    """
    loose, series, rank, seen = [], {}, {}, []
    for item in items:
        name = str(item.get("series") or "").strip()
        if not name:
            loose.append(item)
            continue
        if name not in series:
            series[name] = []
            seen.append(name)
            rank[name] = 9999
        series[name].append(item)
        try:
            rank[name] = min(rank[name], int(item.get("series_order")))
        except (TypeError, ValueError):
            pass

    groups = []
    if loose:
        groups.append(("", loose))
    for name in sorted(seen, key=lambda n: (rank[n], seen.index(n))):
        groups.append((name, series[name]))
    return groups


def tool_card(entry: Entry, index: int = 0) -> str:
    status = str(entry.get("status") or "")
    version = str(entry.get("version") or "")
    return (
        '<a class="card card--tool" href="%s" data-reveal style="--i:%d">'
        '<div class="tool-head"><h3 class="card-title">%s</h3>%s</div>'
        '<p class="tool-sum">%s</p>'
        '<p class="card-meta">%s</p>'
        "</a>"
        % (esc(url(entry.url)), index, esc(entry.title),
           '<span class="pill">%s</span>' % esc(status) if status else "",
           esc(entry.summary),
           esc(" · ".join([b for b in (str(entry.get("language") or ""), version) if b])))
    )


# --------------------------------------------------------------------------
# templates
# --------------------------------------------------------------------------

def shell(*, title, body, description="", path="/", og_image="", show_footer=True) -> str:
    template = (THEME / "base.html").read_text(encoding="utf-8")
    site_name = SITE.get("name", "")
    full_title = title if title == site_name else "%s · %s" % (title, site_name)
    site_url = SITE.get("url", "").rstrip("/")
    og = og_image or SITE.get("og_image", "")
    if og and not og.startswith("http"):
        og = site_url + url(og)

    replacements = {
        "{{title}}": esc(full_title),
        "{{description}}": esc(description or SITE.get("description", "")),
        "{{canonical}}": esc(site_url + url(path)),
        "{{og_image}}": esc(og),
        "{{site_name}}": esc(site_name),
        "{{base}}": SITE.get("base", "").rstrip("/"),
        "{{ver}}": BUILD_ID,
        "{{nav}}": nav_html(path),
        "{{body}}": body,
        "{{year}}": str(datetime.now().year),
        "{{footer}}": footer_html() if show_footer else "",
        "{{accent}}": SITE.get("accent", "#ff5c35"),
    }
    for key, value in replacements.items():
        template = template.replace(key, value)
    return template


def footer_html() -> str:
    links = "".join(
        '<a href="%s"%s>%s</a>'
        % (esc(url(l.get("href", "#"))),
           ' target="_blank" rel="noopener noreferrer"' if str(l.get("href", "")).startswith("http") else "",
           esc(l.get("label", "")))
        for l in SITE.get("links", [])
    )
    email = SITE.get("email", "")
    return (
        '<div class="foot-in">'
        '<div class="foot-cta"><p class="foot-lead">%s</p>%s</div>'
        '<div class="foot-links">%s</div>'
        "</div>"
        % (esc(SITE.get("footer_line", "Open to collaboration, teaching and commissions.")),
           '<a class="foot-mail" href="mailto:%s">%s</a>' % (esc(email), esc(email)) if email else "",
           links)
    )


def page_header(title, blurb="", eyebrow="") -> str:
    return (
        '<header class="page-head">'
        "%s"
        '<h1 class="page-title" data-split>%s</h1>'
        "%s"
        "</header>"
        % (kicker(eyebrow), esc(title),
           '<p class="page-blurb">%s</p>' % inline(blurb) if blurb else "")
    )


# --------------------------------------------------------------------------
# page builders
# --------------------------------------------------------------------------

def build_home(data, hubs) -> str:
    name = SITE.get("name", "")
    words = "".join(
        '<span class="w"><span class="w-in" style="--i:%d">%s</span></span> ' % (i, esc(w))
        for i, w in enumerate(name.split())
    )

    hero = (
        '<section class="hero">'
        '<div class="hero-in">'
        '<p class="hero-kicker" style="--i:0">%s</p>'
        '<h1 class="hero-title">%s</h1>'
        '<p class="hero-lead" style="--i:4">%s</p>'
        '<div class="hero-actions" style="--i:5">'
        '<a class="btn btn--solid" href="%s">See the work</a>'
        '<a class="btn" href="%s">About me</a>'
        "</div></div>"
        '<div class="hero-glow" aria-hidden="true"></div>'
        "</section>"
        % (esc(SITE.get("role", "")), words, inline(SITE.get("tagline", "")),
           esc(url("/work/")), esc(url("/about/")))
    )

    sections = []

    featured = [e for e in data["work"] if e.featured] or data["work"][:4]
    if featured:
        sections.append(
            '<section class="band">'
            '<div class="band-head"><h2 class="band-title" data-reveal>Selected work</h2>'
            '<a class="band-more" href="%s" data-reveal>All work &#8599;</a></div>'
            '<div class="grid grid--work">%s</div></section>'
            % (esc(url("/work/")),
               "".join(work_card(e, i) for i, e in enumerate(featured[:4])))
        )

    personal = data.get("personal", [])
    if personal:
        sections.append(
            '<section class="band">'
            '<div class="band-head"><h2 class="band-title" data-reveal>Personal work</h2>'
            '%s</div>'
            '<div class="tut-grid">%s</div></section>'
            % ('<a class="band-more" href="%s" data-reveal>All tests &#8599;</a>'
               % esc(url("/personal/")) if len(personal) > 3 else "",
               "".join(study_card(e, i) for i, e in enumerate(personal[:3])))
        )

    tutorials = hubs.get("tutorials", {}).get("items", [])
    if tutorials:
        sections.append(
            '<section class="band">'
            '<div class="band-head"><h2 class="band-title" data-reveal>Tutorials</h2>'
            '<a class="band-more" href="%s" data-reveal>All tutorials &#8599;</a></div>'
            '<div class="tut-grid">%s</div></section>'
            % (esc(url("/tutorials/")),
               "".join(tutorial_card(e, i) for i, e in enumerate(tutorials[:3])))
        )

    rigs = hubs.get("rigs", {}).get("items", [])
    if rigs:
        sections.append(
            '<section class="band">'
            '<div class="band-head"><h2 class="band-title" data-reveal>Rigs</h2>'
            '<a class="band-more" href="%s" data-reveal>All rigs &#8599;</a></div>'
            '<div class="rig-grid">%s</div></section>'
            % (esc(url("/rigs/")),
               "".join(rig_card(e, i) for i, e in enumerate(rigs[:3])))
        )

    mixed = []
    for entry in data["research"][:3]:
        mixed.append((entry, str(entry.get("type") or "Research")))
    for entry in data["documentation"][:3]:
        mixed.append((entry, "Documentation"))
    mixed.sort(key=lambda pair: -(pair[0].date.timestamp() if pair[0].date else 0))
    if mixed:
        sections.append(
            '<section class="band">'
            '<div class="band-head"><h2 class="band-title" data-reveal>Research &amp; documentation</h2>'
            '<a class="band-more" href="%s" data-reveal>All research &#8599;</a></div>'
            '<div class="rows">%s</div></section>'
            % (esc(url("/research/")),
               "".join(
                   '<a class="row" href="%s" data-reveal style="--i:%d">'
                   '<span class="row-when">%s</span>'
                   '<span class="row-main"><span class="row-title">%s</span></span>'
                   '<span class="row-label">%s</span>'
                   '<span class="row-arrow" aria-hidden="true">&#8599;</span></a>'
                   % (esc(url(e.url)), i, esc(short_date(e.date)), esc(e.title), esc(label))
                   for i, (e, label) in enumerate(mixed[:5])
               ))
        )

    if data["tools"]:
        sections.append(
            '<section class="band">'
            '<div class="band-head"><h2 class="band-title" data-reveal>Tools</h2>'
            '<a class="band-more" href="%s" data-reveal>All tools &#8599;</a></div>'
            '<div class="grid grid--tools">%s</div></section>'
            % (esc(url("/tools/")),
               "".join(tool_card(e, i) for i, e in enumerate(data["tools"][:3])))
        )

    return shell(
        title=SITE.get("name", ""),
        description=SITE.get("description", ""),
        path="/",
        body='<main id="main">%s<div class="wrap">%s</div></main>' % (hero, "".join(sections)),
    )


def build_collection_index(name, entries) -> str:
    conf = COLLECTIONS[name]
    layout = conf["layout"]

    if not entries:
        inner = ('<p class="empty">Nothing here yet. Add a file to '
                 '<code>content/%s/</code> and it appears on this page.</p>' % name)
    elif layout == "grid":
        inner = '<div class="grid grid--work">%s</div>' % "".join(
            work_card(e, i) for i, e in enumerate(entries))
    elif layout == "video":
        inner = '<div class="tut-grid">%s</div>' % "".join(
            study_card(e, i) for i, e in enumerate(entries))
    elif layout == "workshop":
        inner = '<div class="grid grid--work">%s</div>' % "".join(
            workshop_card(e, i) for i, e in enumerate(entries))
    elif layout == "cards":
        inner = '<div class="grid grid--tools">%s</div>' % "".join(
            tool_card(e, i) for i, e in enumerate(entries))
    else:
        field = "type" if name == "research" else ""
        inner = '<div class="rows">%s</div>' % "".join(
            list_row(e, i, field) for i, e in enumerate(entries))

    body = ('<main id="main"><div class="wrap">%s%s</div></main>'
            % (page_header(conf["title"], conf["blurb"], name.upper()), inner))
    return shell(title=conf["title"], description=conf["blurb"],
                 path=conf["path"], body=body)


def build_entry(name, entry, siblings, docs_by_tool=None) -> str:
    conf = COLLECTIONS.get(name, {})
    eyebrow = conf.get("title", "")

    bits = []
    if name == "work":
        bits = [("Role", entry.get("role")), ("Client", entry.get("client")),
                ("Year", entry.date.strftime("%Y") if entry.date else entry.get("year")),
                ("Software", ", ".join(as_list(entry.get("software"))))]
    elif name == "research":
        eyebrow = str(entry.get("type") or "Research output")
        bits = [("Output type", entry.get("type")), ("Venue", entry.get("venue")),
                ("Date", human_date(entry.date) if entry.date else entry.get("year")),
                ("Contributors", ", ".join(as_list(entry.get("contributors")))),
                ("DOI / Link", Raw('<a href="%s" target="_blank" rel="noopener noreferrer">%s</a>'
                                   % (esc(entry.get("link")), esc(entry.get("link"))))
                 if entry.get("link") else "")]
    elif name == "tutorials":
        bits = [("Software", entry.get("software")), ("Level", entry.get("level")),
                ("Length", entry.get("duration")),
                ("Files", Raw('<a href="%s" target="_blank" rel="noopener noreferrer">Download</a>'
                              % esc(entry.get("files"))) if entry.get("files") else "")]
    elif name == "tools":
        bits = [("Status", entry.get("status")), ("Version", entry.get("version")),
                ("Built with", entry.get("language")),
                ("Source", Raw('<a href="%s" target="_blank" rel="noopener noreferrer">Repository</a>'
                               % esc(entry.get("repo"))) if entry.get("repo") else ""),
                ("Download", Raw('<a href="%s">Get it</a>' % esc(url(str(entry.get("download")))))
                 if entry.get("download") else "")]
    elif name == "personal":
        bits = [("Focus", entry.get("focus")),
                ("Software", entry.get("software")),
                ("Length", entry.get("duration")),
                ("Rig", entry.get("rig"))]
    elif name == "documentation":
        bits = [("Published", human_date(entry.date) if entry.date else ""),
                ("Reading time", entry.get("reading_time"))]

    hero_video = video_embed(str(entry.get("video") or ""),
                             poster=str(entry.get("cover") or ""),
                             hit=entry.slug)
    if hero_video:
        hero_video += count_slot("video", entry.slug)

    cover_block = ""
    if not hero_video and entry.cover:
        cover_block = ('<figure class="lede-figure" data-reveal>'
                       '<img src="%s" alt="" decoding="async"></figure>'
                       % esc(url(str(entry.cover))))

    research_block = ""
    if name == "research":
        fields = [("Research statement", entry.get("research_statement")),
                  ("Research background", entry.get("background")),
                  ("Contribution", entry.get("contribution")),
                  ("Significance", entry.get("significance")),
                  ("Scope", entry.get("scope"))]
        blocks = "".join(
            '<div class="ntro-item"><h3>%s</h3>%s</div>' % (esc(k), render_markdown(str(v)))
            for k, v in fields if v
        )
        if blocks:
            research_block = ('<section class="ntro" data-reveal>'
                              '<h2 class="ntro-head">Research statement</h2>%s</section>' % blocks)

    docs_block = ""
    if name == "tools" and docs_by_tool:
        docs = docs_by_tool.get(entry.slug, [])
        if docs:
            docs_block = (
                '<section class="doclist" data-reveal><h2 class="doclist-head">Guides</h2>'
                '<div class="rows rows--tight">%s</div></section>'
                % "".join(
                    '<a class="row" href="%s" style="--i:%d">'
                    '<span class="row-main"><span class="row-title">%s</span>%s</span>'
                    '<span class="row-arrow" aria-hidden="true">&#8594;</span></a>'
                    % (esc(url(d.url)), i, esc(d.title),
                       '<span class="row-sum">%s</span>' % esc(d.summary) if d.summary else "")
                    for i, d in enumerate(docs))
            )

    index = next((i for i, e in enumerate(siblings) if e.slug == entry.slug), -1)
    prev_entry = siblings[index - 1] if index > 0 else None
    next_entry = siblings[index + 1] if 0 <= index < len(siblings) - 1 else None
    pager = ""
    if prev_entry or next_entry:
        pager = (
            '<nav class="pager">%s%s</nav>'
            % ('<a class="pager-link pager-prev" href="%s"><span>Previous</span><b>%s</b></a>'
               % (esc(url(prev_entry.url)), esc(prev_entry.title)) if prev_entry else "<span></span>",
               '<a class="pager-link pager-next" href="%s"><span>Next</span><b>%s</b></a>'
               % (esc(url(next_entry.url)), esc(next_entry.title)) if next_entry else "")
        )

    body = (
        '<main id="main"><article class="wrap article">'
        '<header class="art-head">'
        '<a class="back" href="%s">&#8592; %s</a>'
        "%s"
        '<h1 class="art-title" data-split>%s</h1>'
        "%s%s"
        "</header>"
        "%s%s"
        '<div class="prose" data-reveal>%s</div>'
        "%s%s%s"
        "</article></main>"
        % (esc(url(conf.get("path", "/"))), esc(conf.get("title", "Back")),
           kicker(eyebrow), esc(entry.title),
           '<p class="art-sum">%s</p>' % inline(entry.summary) if entry.summary else "",
           meta_row(bits),
           hero_video, cover_block,
           entry.html,
           research_block, docs_block, tag_row(entry.tags) + pager)
    )

    og = str(entry.cover or "")
    if not og:
        src = video_source(str(entry.get("video") or ""))
        og = src[1] if src else ""

    return shell(title=entry.title, description=entry.summary or SITE.get("description", ""),
                 path=entry.url, body=body, og_image=og)


DL_ICON = ('<svg viewBox="0 0 24 24" width="15" height="15" aria-hidden="true">'
           '<path d="M12 3v11m0 0 4.2-4.2M12 14l-4.2-4.2M4.5 18.5h15" fill="none" '
           'stroke="currentColor" stroke-width="1.9" stroke-linecap="round" '
           'stroke-linejoin="round"/></svg>')


def rig_download(entry: Entry) -> str:
    """The one download control for a rig, shared by its card and its page.

    A CGTrader listing wins when the rig has one: the file is hosted there and
    every download is credited to the listing. Without one, the file is served
    from this site and `download` saves it in place.

    The badge's format and size are read from the copy kept here. A listing can
    hold a different file from that copy (Hank's CGTrader archive is 132 MB, the
    local one 44 MB), so `size:` in the front matter overrides the measured size
    and the badge describes what the button actually delivers.
    """
    local = str(entry.get("download") or "")
    listing = str(entry.get("cgtrader") or "")

    kind = os.path.splitext(local)[1].lstrip(".").lower() if local else ""
    size = str(entry.get("size") or "") or local_size(local)
    badge = " · ".join([b for b in (kind, size) if b])
    meta = '<span class="dl-meta">%s</span>' % esc(badge) if badge else ""

    if listing:
        return ('<a class="dl" href="%s" target="_blank" rel="noopener"%s>'
                '%s<span>Download on CGTrader</span>%s</a>'
                % (esc(listing), hit_attr("rig", entry.slug), DL_ICON, meta))
    if local:
        return ('<a class="dl" href="%s" download%s>%s<span>Download</span>%s</a>'
                % (esc(url(local)), hit_attr("rig", entry.slug), DL_ICON, meta))
    return '<span class="dl dl--soon">Coming soon</span>'


def rig_card(entry: Entry, index: int = 0) -> str:
    image = str(entry.get("image") or entry.cover or "")
    action = rig_download(entry)

    media =('<img src="%s" alt="%s rig" loading="lazy" decoding="async" '
             'onerror="this.remove()">' % (esc(url(image)), esc(entry.title))
             ) if image else ('<span class="card-mark" aria-hidden="true">%s</span>'
                              % esc(entry.title[:2].upper()))

    software = str(entry.get("software") or "")
    page = esc(url(entry.url))
    linked = not entry.url.startswith("#") and "#" not in entry.url

    # Image and title lead to the write-up; the download stays a separate
    # control so the two actions never fight each other.
    shot = ('<a class="rig-shot" href="%s">%s</a>' % (page, media)) if linked \
        else ('<div class="rig-shot">%s</div>' % media)
    title = ('<a class="rig-title-link" href="%s"><h3 class="rig-title">%s</h3></a>'
             % (page, esc(entry.title))) if linked \
        else ('<h3 class="rig-title">%s</h3>' % esc(entry.title))
    more = ('<a class="rig-more" href="%s">How to use it &#8594;</a>' % page) if linked else ""

    return (
        '<article class="rig" id="%s" data-reveal style="--i:%d">'
        "%s"
        '<div class="rig-body">'
        '<div class="rig-head">%s%s</div>'
        "%s"
        '<div class="rig-foot">%s<div class="rig-foot-row">%s%s</div></div>'
        "</div></article>"
        % (esc(entry.slug), index, shot, title,
           '<span class="pill">%s</span>' % esc(software) if software else "",
           '<p class="rig-sum">%s</p>' % inline(entry.summary) if entry.summary else "",
           action, count_slot("rig", entry.slug), more)
    )


def build_rig_page(entry: Entry, category, siblings) -> str:
    image = str(entry.get("image") or entry.cover or "")

    shot = ('<figure class="rig-hero" data-reveal><img src="%s" alt="%s rig" '
            'decoding="async" fetchpriority="high" onerror="this.remove()">'
            "</figure>" % (esc(url(image)), esc(entry.title))) if image else ""

    get = rig_download(entry)
    if entry.get("download") or entry.get("cgtrader"):
        get += '<div class="rig-get-note">%s</div>' % count_slot("rig", entry.slug)

    bits = [("Teaches", entry.get("teaches")),
            ("Software", entry.get("software")),
            ("Level", entry.get("level")),
            ("Category", Raw('<a href="%s">%s</a>'
                             % (esc(url(category.url)), esc(category.title)))
             if category else "")]

    index = next((i for i, e in enumerate(siblings) if e.slug == entry.slug), -1)
    prev_entry = siblings[index - 1] if index > 0 else None
    next_entry = siblings[index + 1] if 0 <= index < len(siblings) - 1 else None
    pager = ""
    if prev_entry or next_entry:
        pager = ('<nav class="pager">%s%s</nav>'
                 % ('<a class="pager-link pager-prev" href="%s"><span>Previous</span>'
                    '<b>%s</b></a>' % (esc(url(prev_entry.url)), esc(prev_entry.title))
                    if prev_entry else "<span></span>",
                    '<a class="pager-link pager-next" href="%s"><span>Next</span>'
                    '<b>%s</b></a>' % (esc(url(next_entry.url)), esc(next_entry.title))
                    if next_entry else ""))

    body = (
        '<main id="main"><article class="wrap article">'
        '<header class="art-head">'
        '<a class="back" href="%s">&#8592; %s</a>'
        '<h1 class="art-title" data-split>%s</h1>%s%s'
        '<div class="rig-get">%s</div>'
        "</header>"
        "%s"
        '<div class="prose" data-reveal>%s</div>'
        "%s%s"
        "</article></main>"
        % (esc(url(category.url if category else "/rigs/")),
           esc(category.title if category else "Rigs"),
           esc(entry.title),
           '<p class="art-sum">%s</p>' % inline(entry.summary) if entry.summary else "",
           meta_row(bits), get, shot, entry.html,
           tag_row(entry.tags), pager)
    )
    return shell(title=entry.title, description=entry.summary,
                 path=entry.url, body=body, og_image=image)


def build_tutorial_page(entry: Entry, category, siblings) -> str:
    video = video_embed(str(entry.get("video") or ""),
                        poster=str(entry.get("thumb") or entry.cover or ""),
                        hit=entry.slug)

    bits = [("Covers", entry.get("teaches")),
            ("Software", entry.get("software")),
            ("Level", entry.get("level")),
            ("Length", entry.get("duration")),
            ("Series", entry.get("series")),
            ("Category", Raw('<a href="%s">%s</a>'
                             % (esc(url(category.url)), esc(category.title)))
             if category else "")]

    files = str(entry.get("files") or "")
    resources = ('<p class="tut-files"><a href="%s" target="_blank" '
                 'rel="noopener noreferrer">Project files for this tutorial</a></p>'
                 % esc(files)) if files else ""

    index = next((i for i, e in enumerate(siblings) if e.slug == entry.slug), -1)
    prev_entry = siblings[index - 1] if index > 0 else None
    next_entry = siblings[index + 1] if 0 <= index < len(siblings) - 1 else None
    pager = ""
    if prev_entry or next_entry:
        pager = ('<nav class="pager">%s%s</nav>'
                 % ('<a class="pager-link pager-prev" href="%s"><span>Previous</span>'
                    '<b>%s</b></a>' % (esc(url(prev_entry.url)), esc(prev_entry.title))
                    if prev_entry and "#" not in prev_entry.url else "<span></span>",
                    '<a class="pager-link pager-next" href="%s"><span>Next</span>'
                    '<b>%s</b></a>' % (esc(url(next_entry.url)), esc(next_entry.title))
                    if next_entry and "#" not in next_entry.url else ""))

    body = (
        '<main id="main"><article class="wrap article">'
        '<header class="art-head">'
        '<a class="back" href="%s">&#8592; %s</a>'
        '<h1 class="art-title" data-split>%s</h1>%s%s</header>'
        "%s%s"
        '<div class="prose" data-reveal>%s</div>'
        "%s%s"
        "</article></main>"
        % (esc(url(category.url if category else "/tutorials/")),
           esc(category.title if category else "Tutorials"),
           esc(entry.title),
           '<p class="art-sum">%s</p>' % inline(entry.summary) if entry.summary else "",
           meta_row(bits),
           video + count_slot("video", entry.slug), resources,
           entry.html,
           tag_row(entry.tags), pager)
    )
    return shell(title=entry.title, description=entry.summary,
                 path=entry.url, body=body,
                 og_image=str(entry.get("thumb") or entry.cover or ""))


def build_hub_index(hub, categories, items_by_cat) -> str:
    noun = "rig" if hub["card"] == "rig" else "video"
    cards = []
    for i, cat in enumerate(categories):
        count = len(items_by_cat.get(cat.slug, []))
        banner = str(cat.get("banner") or "")
        media = ('<div class="cat-media"><img src="%s" alt="" loading="lazy" '
                 'decoding="async" onerror="this.remove()"></div>'
                 % esc(url(banner))) if banner else '<div class="cat-media"></div>'
        cards.append(
            '<a class="cat-card" href="%s" data-reveal style="--i:%d">%s'
            '<div class="cat-body"><h2 class="cat-title">%s</h2>%s'
            '<p class="cat-count">%s</p></div></a>'
            % (esc(url(cat.url)), i, media, esc(cat.title),
               '<p class="cat-sum">%s</p>' % esc(cat.summary) if cat.summary else "",
               esc("%d %s%s" % (count, noun, "" if count == 1 else "s")))
        )

    inner = ('<div class="cat-grid">%s</div>' % "".join(cards)) if cards else (
        '<p class="empty">No categories yet. Add a file to '
        "<code>content/%s/</code>.</p>" % esc(hub["categories"]))

    body = ('<main id="main"><div class="wrap">%s%s</div></main>'
            % (page_header(hub["title"], hub["blurb"], hub["title"].upper()), inner))
    return shell(title=hub["title"], description=hub["blurb"],
                 path=hub["path"], body=body)


def build_hub_category(hub, category: Entry, items, siblings) -> str:
    banner = str(category.get("banner") or "")
    banner_html = ('<figure class="rig-banner"><img src="%s" alt="%s" '
                   'decoding="async" fetchpriority="high" onerror="this.remove()">'
                   "</figure>" % (esc(url(banner)), esc(category.title))) if banner else ""

    intro = ('<div class="prose rig-intro" data-reveal>%s</div>'
             % category.html) if category.body.strip() else ""

    render = CARD_RENDERERS[hub["card"]]
    grid_class = "rig-grid" if hub["card"] == "rig" else "tut-grid"

    if items:
        blocks, seen = [], 0
        for series_name, group in group_by_series(items):
            if series_name:
                blocks.append('<h2 class="series-head" data-reveal>%s'
                              '<span class="series-count">%d parts</span></h2>'
                              % (esc(series_name), len(group)))
            cards = []
            for item in group:
                cards.append(render(item, seen))
                seen += 1
            blocks.append('<div class="%s">%s</div>' % (grid_class, "".join(cards)))
        grid = "".join(blocks)
    else:
        grid = ('<p class="empty">Nothing in this category yet. Add a file to '
                "<code>content/%s/</code> with <code>category: %s</code>.</p>"
                % (esc(hub["items"]), esc(category.slug)))

    others = "".join(
        '<a class="chip%s" href="%s">%s</a>'
        % (" is-active" if s.slug == category.slug else "", esc(url(s.url)), esc(s.title))
        for s in siblings)
    switcher = '<nav class="chips" aria-label="Rig categories">%s</nav>' % others if len(siblings) > 1 else ""

    body = (
        '<main id="main"><div class="wrap">'
        '<header class="page-head page-head--rig">'
        '<a class="back" href="%s">&#8592; %s</a>'
        '<h1 class="page-title" data-split>%s</h1>%s</header>'
        "%s%s%s%s"
        "</div></main>"
        % (esc(url(hub["path"])), esc(hub["title"]), esc(category.title),
           '<p class="page-blurb">%s</p>' % inline(category.summary) if category.summary else "",
           banner_html, switcher, intro, grid)
    )
    return shell(title=category.title, description=category.summary,
                 path=category.url, body=body, og_image=banner)


RE_DECK = re.compile(r"(?:presentation/d/|^)([A-Za-z0-9_-]{25,})")


def deck_embed(spec: str, poster: str = "") -> str:
    """A Google Slides deck, loaded only when someone asks for it."""
    m = RE_DECK.search(str(spec or "").strip())
    if not m:
        return ""
    src = ("https://docs.google.com/presentation/d/%s/embed"
           "?start=false&loop=false&delayms=60000" % m.group(1))
    return (
        '<figure class="embed embed--deck">'
        '<div class="embed-frame">'
        '<button class="embed-play" type="button" data-embed="%s" aria-label="Open the slides">'
        '%s<span class="embed-play-btn" aria-hidden="true">'
        '<svg viewBox="0 0 24 24" width="24" height="24" fill="none" stroke="currentColor" '
        'stroke-width="1.9" stroke-linecap="round" stroke-linejoin="round">'
        '<rect x="3" y="4" width="18" height="13" rx="1.5"/><path d="M12 17v3M8.5 20h7"/>'
        "</svg></span></button></div>"
        '<figcaption>Open the deck &#8212; arrow keys to move through it</figcaption>'
        "</figure>"
        % (esc(src),
           ('<img src="%s" alt="" loading="lazy" decoding="async" onerror="this.remove()">'
            % esc(url(poster))) if poster else "")
    )


def workshop_card(entry: Entry, index: int = 0) -> str:
    bits = [b for b in (str(entry.get("kind") or ""),
                        str(entry.get("duration") or ""),
                        entry.date.strftime("%Y") if entry.date else "") if b]
    return (
        '<a class="card card--work" href="%s" data-reveal style="--i:%d">'
        "%s"
        '<div class="card-body"><h3 class="card-title">%s</h3>'
        '<p class="card-meta">%s</p></div></a>'
        % (esc(url(entry.url)), index, card_media(entry, "16 / 9"),
           esc(entry.title), esc(" · ".join(bits)))
    )


def build_workshop(entry: Entry, siblings) -> str:
    banner = str(entry.cover or "")
    slides = slide_images(entry.get("slides_path"))
    deck = deck_embed(str(entry.get("deck") or ""), banner)
    # "video: no" means the session was never recorded, so the page has no
    # Recording section at all. Left empty, it says the recording is coming.
    no_recording = entry.get("video") is False
    video = "" if no_recording else str(entry.get("video") or "")

    banner_html = ('<figure class="ws-banner" data-reveal><img src="%s" alt="%s" '
                   'decoding="async" fetchpriority="high" onerror="this.remove()">'
                   "</figure>" % (esc(url(banner)), esc(entry.title))) if banner else ""

    gallery = ""
    if slides:
        gallery = ('<div class="slide-grid">%s</div>' % "".join(
            '<a class="slide" href="%s" target="_blank" rel="noopener noreferrer">'
            '<img src="%s" alt="Slide %d" loading="lazy" decoding="async">'
            '<span class="slide-n">%d</span></a>'
            % (esc(url(s)), esc(url(s)), i + 1, i + 1)
            for i, s in enumerate(slides)))

    slides_section = ""
    if deck or gallery:
        slides_section = (
            '<section class="wsection" data-reveal>'
            '<h2 class="wsection-head">Slides<span class="wsection-note">%s</span></h2>'
            "%s%s</section>"
            % (esc("%d slides" % len(slides)) if slides else "", deck, gallery))

    if video:
        recording = (video_embed(video, poster=banner, hit=entry.slug)
                     + count_slot("video", entry.slug))
    else:
        recording = ('<div class="soon"><p><strong>Not published yet.</strong> The '
                     "recording of this session will appear here once it's ready.</p></div>")

    recording_section = "" if no_recording else (
        '<section class="wsection" data-reveal>'
        '<h2 class="wsection-head">Recording</h2>%s</section>' % recording)

    bits = [("Format", entry.get("format")),
            ("Runtime", entry.get("duration")),
            ("Audience", entry.get("audience")),
            ("Delivered", human_date(entry.date) if entry.date else entry.get("year")),
            ("Series", entry.get("series"))]

    index = next((i for i, e in enumerate(siblings) if e.slug == entry.slug), -1)
    prev_entry = siblings[index - 1] if index > 0 else None
    next_entry = siblings[index + 1] if 0 <= index < len(siblings) - 1 else None
    pager = ""
    if prev_entry or next_entry:
        pager = ('<nav class="pager">%s%s</nav>'
                 % ('<a class="pager-link pager-prev" href="%s"><span>Previous</span>'
                    '<b>%s</b></a>' % (esc(url(prev_entry.url)), esc(prev_entry.title))
                    if prev_entry else "<span></span>",
                    '<a class="pager-link pager-next" href="%s"><span>Next</span>'
                    '<b>%s</b></a>' % (esc(url(next_entry.url)), esc(next_entry.title))
                    if next_entry else ""))

    body = (
        '<main id="main"><article class="wrap article">'
        '<header class="art-head">'
        '<a class="back" href="%s">&#8592; Workshops</a>'
        "%s"
        '<h1 class="art-title" data-split>%s</h1>%s%s</header>'
        "%s%s"
        '<div class="prose" data-reveal>%s</div>'
        "%s%s%s"
        "</article></main>"
        # banner and the recording sit up top; the write-up follows, and the
        # deck sits underneath it for anyone who wants to go through the material
        % (esc(url("/workshops/")),
           kicker(" · ".join([b for b in (str(entry.get("kind") or "Masterclass"),
                                          str(entry.get("series") or "")) if b])),
           esc(entry.title),
           '<p class="art-sum">%s</p>' % inline(entry.summary) if entry.summary else "",
           meta_row(bits),
           banner_html, recording_section,
           entry.html,
           slides_section, tag_row(entry.tags), pager)
    )
    return shell(title=entry.title, description=entry.summary,
                 path=entry.url, body=body, og_image=banner)


def build_doc(entry, tool, siblings) -> str:
    toc_items = re.findall(r"^##\s+(.+)$", entry.body, re.M)
    toc = ""
    if len(toc_items) > 1:
        toc = ('<nav class="toc"><p class="toc-head">On this page</p><ul>%s</ul></nav>'
               % "".join('<li><a href="#%s">%s</a></li>' % (slugify(t), esc(t))
                         for t in toc_items))

    side = ""
    if siblings:
        side = ('<aside class="docnav"><p class="docnav-head">%s guides</p><ul>%s</ul></aside>'
                % (esc(tool.title if tool else "Documentation"),
                   "".join('<li><a href="%s"%s>%s</a></li>'
                           % (esc(url(s.url)),
                              ' class="is-active"' if s.slug == entry.slug else "",
                              esc(s.title))
                           for s in siblings)))

    body = (
        '<main id="main"><div class="wrap doclayout">'
        "%s"
        '<article class="docmain">'
        '<header class="art-head art-head--doc">'
        '<a class="back" href="%s">&#8592; %s</a>'
        '<h1 class="art-title art-title--doc" data-split>%s</h1>%s</header>'
        "%s"
        '<div class="prose" data-reveal>%s</div>'
        "</article></div></main>"
        % (side,
           esc(url(tool.url if tool else "/tools/")),
           esc(tool.title if tool else "Tools"),
           esc(entry.title),
           '<p class="art-sum">%s</p>' % inline(entry.summary) if entry.summary else "",
           toc, entry.html)
    )
    return shell(title=entry.title, description=entry.summary, path=entry.url, body=body)


def build_simple_page(entry) -> str:
    body = (
        '<main id="main"><div class="wrap article article--page">'
        '<header class="art-head">%s<h1 class="art-title" data-split>%s</h1>%s</header>'
        '<div class="prose" data-reveal>%s</div>'
        "</div></main>"
        % (kicker(str(entry.get("eyebrow") or "")), esc(entry.title),
           '<p class="art-sum">%s</p>' % inline(entry.summary) if entry.summary else "",
           entry.html)
    )
    return shell(title=entry.title, description=entry.summary, path=entry.url, body=body)


def build_404() -> str:
    body = ('<main id="main"><div class="wrap notfound">'
            '<p class="kicker">404</p>'
            '<h1 class="page-title">This page moved, or never existed.</h1>'
            '<p class="page-blurb">Try the <a href="%s">work</a>, the '
            '<a href="%s">documentation</a>, or go <a href="%s">home</a>.</p>'
            "</div></main>"
            % (esc(url("/work/")), esc(url("/documentation/")), esc(url("/"))))
    return shell(title="Not found", path="/404.html", body=body)


# --------------------------------------------------------------------------
# feeds
# --------------------------------------------------------------------------

def build_rss(entries) -> str:
    site_url = SITE.get("url", "").rstrip("/")
    items = []
    for entry in entries[:30]:
        pub = entry.date or datetime.now()
        items.append(
            "<item><title>%s</title><link>%s</link><guid isPermaLink=\"true\">%s</guid>"
            "<pubDate>%s</pubDate><description>%s</description></item>"
            % (xml_escape(entry.title), xml_escape(site_url + url(entry.url)),
               xml_escape(site_url + url(entry.url)),
               pub.strftime("%a, %d %b %Y %H:%M:%S +0000"),
               xml_escape(entry.summary or entry.title))
        )
    return (
        '<?xml version="1.0" encoding="UTF-8"?>\n'
        '<rss version="2.0"><channel>'
        "<title>%s</title><link>%s</link><description>%s</description>"
        "<language>en</language><lastBuildDate>%s</lastBuildDate>%s"
        "</channel></rss>"
        % (xml_escape(SITE.get("name", "")), xml_escape(site_url),
           xml_escape(SITE.get("description", "")),
           datetime.now(timezone.utc).strftime("%a, %d %b %Y %H:%M:%S +0000"),
           "".join(items))
    )


def build_sitemap(paths) -> str:
    site_url = SITE.get("url", "").rstrip("/")
    urls = "".join("<url><loc>%s</loc></url>" % xml_escape(site_url + url(p)) for p in paths)
    return ('<?xml version="1.0" encoding="UTF-8"?>\n'
            '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">%s</urlset>' % urls)


# --------------------------------------------------------------------------
# build
# --------------------------------------------------------------------------

def write(path_str: str, content: str):
    target = OUT / path_str.strip("/")
    if path_str.endswith("/") or not target.suffix:
        target = target / "index.html"
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(content, encoding="utf-8")


def build(include_drafts: bool = False) -> int:
    global SITE
    SITE = json.loads((CONTENT / "site.json").read_text(encoding="utf-8"))

    if OUT.exists():
        shutil.rmtree(OUT)
    OUT.mkdir(parents=True)

    data = {name: load_collection(name, name, include_drafts) for name in COLLECTIONS}
    docs = load_collection("docs", "docs", include_drafts)
    pages = load_collection("pages", "pages", include_drafts)

    docs_by_tool: dict = {}
    for doc in docs:
        docs_by_tool.setdefault(slugify(doc.get("tool") or "misc"), []).append(doc)

    paths = ["/"]
    hubs: dict = {}

    for name, entries in data.items():
        write(COLLECTIONS[name]["path"], build_collection_index(name, entries))
        paths.append(COLLECTIONS[name]["path"])
        if not COLLECTIONS[name].get("entry_pages", True):
            continue
        for entry in entries:
            if name == "workshops":
                write(entry.url, build_workshop(entry, entries))
            else:
                write(entry.url, build_entry(name, entry, entries, docs_by_tool))
            paths.append(entry.url)

    for hub_name, hub in HUBS.items():
        categories = load_collection(hub["categories"], hub["categories"], include_drafts)
        items = load_collection(hub["items"], hub["items"], include_drafts)

        by_cat: dict = {}
        for item in items:
            by_cat.setdefault(slugify(item.get("category") or "misc"), []).append(item)

        hubs[hub_name] = {"categories": categories, "items": items, "by_cat": by_cat}

        if not categories:
            continue

        write(hub["path"], build_hub_index(hub, categories, by_cat))
        paths.append(hub["path"])
        for category in categories:
            in_category = by_cat.get(category.slug, [])
            write(category.url,
                  build_hub_category(hub, category, in_category, categories))
            paths.append(category.url)

            if not hub.get("item_pages"):
                continue
            for item in in_category:
                if "#" in item.url:      # nothing written about it yet
                    continue
                page = (build_rig_page if hub["card"] == "rig"
                        else build_tutorial_page)
                write(item.url, page(item, category, in_category))
                paths.append(item.url)

    # Home last: it needs both the collections and the hubs.
    write("/", build_home(data, hubs))

    tools_by_slug = {t.slug: t for t in data["tools"]}
    for tool_slug, tool_docs in docs_by_tool.items():
        for doc in tool_docs:
            write(doc.url, build_doc(doc, tools_by_slug.get(tool_slug), tool_docs))
            paths.append(doc.url)

    for page in pages:
        write(page.url, build_simple_page(page))
        paths.append(page.url)

    write("/404.html", build_404())

    feed_items = sorted(
        [e for e in data["documentation"] + data["research"]
         + hubs.get("tutorials", {}).get("items", []) if e.date],
        key=lambda e: -e.date.timestamp(),
    )
    (OUT / "rss.xml").write_text(build_rss(feed_items), encoding="utf-8")
    (OUT / "sitemap.xml").write_text(build_sitemap(paths), encoding="utf-8")
    (OUT / "robots.txt").write_text(
        "User-agent: *\nAllow: /\nSitemap: %s/sitemap.xml\n" % SITE.get("url", "").rstrip("/"),
        encoding="utf-8",
    )
    (OUT / ".nojekyll").write_text("", encoding="utf-8")

    domain = str(SITE.get("custom_domain") or "").strip()
    if domain:
        (OUT / "CNAME").write_text(domain + "\n", encoding="utf-8")

    assets = OUT / "assets"
    assets.mkdir(parents=True, exist_ok=True)
    for filename in ("style.css", "app.js", "favicon.svg"):
        source = THEME / filename
        if source.exists():
            text = source.read_text(encoding="utf-8")
            text = text.replace("{{accent}}", SITE.get("accent", "#ff5c35"))
            (assets / filename).write_text(text, encoding="utf-8")

    if STATIC.exists():
        shutil.copytree(STATIC, OUT / "static", dirs_exist_ok=True)

    return len(paths)


# --------------------------------------------------------------------------
# local preview
# --------------------------------------------------------------------------

def snapshot():
    stamps = []
    for folder in (CONTENT, THEME, STATIC):
        if not folder.exists():
            continue
        for path in folder.rglob("*"):
            if path.is_file():
                stamps.append((str(path), path.stat().st_mtime))
    return sorted(stamps)


def serve(port: int = 8000):
    import http.server
    import socketserver

    class Handler(http.server.SimpleHTTPRequestHandler):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, directory=str(OUT), **kwargs)

        def end_headers(self):
            self.send_header("Cache-Control", "no-store")
            super().end_headers()

        def log_message(self, *args):
            pass

    socketserver.TCPServer.allow_reuse_address = True
    server = socketserver.TCPServer(("127.0.0.1", port), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    print("\n  Preview running at  http://localhost:%d" % port)
    print("  Editing anything in content/ or theme/ rebuilds automatically.")
    print("  Press Ctrl+C to stop.\n")

    last = snapshot()
    try:
        while True:
            time.sleep(0.6)
            current = snapshot()
            if current != last:
                last = current
                try:
                    count = build()
                    print("  rebuilt  %s  (%d pages)" % (time.strftime("%H:%M:%S"), count))
                except Exception as exc:  # keep the server alive on a bad edit
                    print("  build error: %s" % exc)
    except KeyboardInterrupt:
        print("\n  Preview stopped.")


def main():
    args = sys.argv[1:]
    drafts = "--drafts" in args
    started = time.time()
    count = build(include_drafts=drafts)
    print("Built %d pages into _site/ in %.2fs" % (count, time.time() - started))

    if "--serve" in args:
        port = 8000
        for arg in args:
            if arg.startswith("--port="):
                port = int(arg.split("=", 1)[1])
        if "--open" in args:
            threading.Timer(1.0, lambda: webbrowser.open("http://localhost:%d" % port)).start()
        serve(port)


if __name__ == "__main__":
    main()
