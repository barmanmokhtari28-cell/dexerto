"""Forward new posts from an X account to a Telegram channel, 100% free.

No X API is used. Posts are read from (in order):
  1. your own feeds in EXTRA_FEEDS (optional, any RSS URL)
  2. public Nitter RSS feeds
  3. X's public "syndication" timeline
The first source that answers wins.

Each post is enriched (text, media, timestamp, optional translation) via the
free FxTwitter API, translated to Persian (fallback: free Google Translate),
and sent using Telegram Bot API 10.x Rich Messages (`sendRichMessage`):
  - Persian headline (<h2>) & body on top (RTL)
  - Embedded photo/video or <tg-collage> grid
  - Original English text on bottom (<details> block)
  - <footer> with localized <tg-time> + hashtags
  - Native <tg-button-row> with Dexerto source button + your channel button

Falls back automatically to text-only Rich Message or classic `sendMessage`
with an fxtwitter.com preview card and inline buttons if needed.
"""
import html
import json
import os
import re
import sys
import time
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone
from pathlib import Path

import requests

USERNAME = os.environ.get("X_USERNAME") or "Dexerto"
TG_TOKEN = os.environ["TELEGRAM_BOT_TOKEN"]
TG_CHAT = os.environ["TELEGRAM_CHAT_ID"]

# On the very first run (no saved state yet), how far back to look.
FIRST_RUN_HOURS = int(os.environ.get("FIRST_RUN_HOURS") or "24")

# Translation target language (default: Persian "fa"). Set empty to disable.
TRANSLATE_TO = (os.environ.get("TRANSLATE_TO") or "fa").strip()

# Rich Messages (Bot API 10.x). Set USE_RICH_MESSAGES=0 for classic sendMessage.
USE_RICH_MESSAGES = (os.environ.get("USE_RICH_MESSAGES") or "1") != "0"
# Embed photos/videos directly in Rich Messages via api.fxtwitter.com.
EMBED_MEDIA = (os.environ.get("EMBED_MEDIA") or "1") != "0"
# 1 = collapsible <details>, 0 = expanded <details open> by default.
COLLAPSE_ORIGINAL = (os.environ.get("COLLAPSE_ORIGINAL") or "1") != "0"

# Link preview card (used for classic sendMessage fallback).
LINK_PREVIEW = (os.environ.get("TG_LINK_PREVIEW") or "1") != "0"
PREVIEW_DOMAIN = os.environ.get("PREVIEW_DOMAIN") or "fxtwitter.com"

# Source button text & hashtags.
LINK_TEXT = os.environ.get("LINK_TEXT") or "Dexerto 🪻"
HASHTAGS = os.environ.get("HASHTAGS") or "#سرگرمی"

# Optional channel button overrides.
# If TELEGRAM_CHAT_ID starts with "@", both auto-fill from it.
# Required only if TELEGRAM_CHAT_ID is numeric (e.g. -1001234567890).
CHANNEL_URL = (os.environ.get("CHANNEL_URL") or "").strip()
CHANNEL_TEXT = (os.environ.get("CHANNEL_TEXT") or "").strip()

UA = os.environ.get("USER_AGENT") or (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/124.0 Safari/537.36"
)
# FxTwitter blocks generic browser User-Agents with 403; use a custom bot UA.
FX_UA = os.environ.get("FX_USER_AGENT") or "XToTelegramRichBot/1.0"

DEFAULT_INSTANCES = (
    "https://nitter.mizuki.st,"
    "https://nitter.mie.foundation,"
    "https://nitter.pp.ua,"
    "https://nitter.netbub.com,"
    "https://shitter.thepixora.com,"
    "https://nitter.kareem.one"
)
NITTER_INSTANCES = [
    s.strip().rstrip("/")
    for s in (os.environ.get("NITTER_INSTANCES") or DEFAULT_INSTANCES).split(",")
    if s.strip()
]
EXTRA_FEEDS = [u.strip() for u in (os.environ.get("EXTRA_FEEDS") or "").split(",") if u.strip()]

STATE_FILE = Path(__file__).with_name("state.json")
STATUS_RE = re.compile(r"/status/(\d+)")
PERSIAN_RE = re.compile(r"[\u0600-\u06FF]")
HEADERS = {"User-Agent": UA, "Accept": "application/rss+xml, application/xml, text/html, */*"}
FX_HEADERS = {"User-Agent": FX_UA, "Accept": "application/json"}

# Unicode bidirectional isolate markers so English quotes render cleanly inside RTL messages.
LRI = "\u2066"
PDI = "\u2069"


def log(msg: str) -> None:
    print(msg, flush=True)


# ---------- state ----------
def load_state() -> dict:
    try:
        return json.loads(STATE_FILE.read_text(encoding="utf-8"))
    except (FileNotFoundError, json.JSONDecodeError):
        return {}


def save_state(state: dict) -> None:
    STATE_FILE.write_text(json.dumps(state, indent=2) + "\n", encoding="utf-8")


# ---------- sources ----------
def parse_rss(xml_text: str) -> list[dict]:
    root = ET.fromstring(xml_text)
    posts = []
    for item in root.iter("item"):
        title = html.unescape(item.findtext("title") or "").strip()
        if title.startswith("RT by @") or title.startswith("R to @"):
            continue
        ref = f"{item.findtext('link') or ''} {item.findtext('guid') or ''}"
        m = STATUS_RE.search(ref)
        if m:
            posts.append({"id": m.group(1), "text": title})
    return posts


def fetch_url(url: str) -> str:
    r = requests.get(url, headers=HEADERS, timeout=20)
    r.raise_for_status()
    return r.text


def from_extra_feeds() -> list[dict]:
    for url in EXTRA_FEEDS:
        try:
            return parse_rss(fetch_url(url))
        except Exception as e:  # noqa: BLE001
            log(f"  extra feed failed ({url}): {e}")
    raise RuntimeError("no extra feed worked")


def from_nitter() -> list[dict]:
    for inst in NITTER_INSTANCES:
        try:
            posts = parse_rss(fetch_url(f"{inst}/{USERNAME}/rss"))
            log(f"  nitter ok: {inst} ({len(posts)} items)")
            return posts
        except Exception as e:  # noqa: BLE001
            log(f"  nitter failed ({inst}): {e}")
    raise RuntimeError("no nitter instance worked")


def from_syndication() -> list[dict]:
    url = f"https://syndication.twitter.com/srv/timeline-profile/screen-name/{USERNAME}"
    page = fetch_url(url)
    m = re.search(r'<script id="__NEXT_DATA__"[^>]*>(.*?)</script>', page, re.S)
    if not m:
        raise RuntimeError("syndication: no data in page")
    entries = json.loads(m.group(1))["props"]["pageProps"]["timeline"]["entries"]
    posts = []
    for e in entries:
        if e.get("type") != "tweet":
            continue
        t = e["content"]["tweet"]
        if t.get("retweeted_status") or t.get("in_reply_to_status_id_str"):
            continue
        pid = t.get("id_str")
        if pid:
            text = html.unescape(t.get("full_text") or t.get("text") or "")
            posts.append({"id": pid, "text": text.strip()})
    log(f"  syndication ok ({len(posts)} items)")
    return posts


def fetch_posts() -> list[dict]:
    sources = []
    if EXTRA_FEEDS:
        sources.append(("extra feeds", from_extra_feeds))
    sources.append(("nitter", from_nitter))
    sources.append(("syndication", from_syndication))
    for name, fn in sources:
        log(f"Trying {name}...")
        try:
            return fn()
        except Exception as e:  # noqa: BLE001
            log(f"  {name} failed: {e}")
    sys.exit("All free sources failed this run (nothing sent, state unchanged).")


# ---------- enrichment & translation ----------
def _best_video_url(item: dict) -> str | None:
    formats = [
        f for f in (item.get("formats") or [])
        if f.get("container") == "mp4" and f.get("url")
    ]
    if formats:
        formats.sort(key=lambda f: f.get("bitrate") or 0, reverse=True)
        return formats[0]["url"]
    return item.get("url") or None


def enrich_post(post: dict) -> dict:
    """Fetch full text, media URLs, timestamp, and optional translation from FxTwitter."""
    pid = post["id"]
    urls = [f"https://api.fxtwitter.com/2/status/{pid}"]
    if TRANSLATE_TO:
        urls[0] += f"?lang={TRANSLATE_TO}"
        urls.append(f"https://api.fxtwitter.com/{USERNAME}/status/{pid}/{TRANSLATE_TO}")
    else:
        urls.append(f"https://api.fxtwitter.com/{USERNAME}/status/{pid}")

    data = None
    for url in urls:
        try:
            r = requests.get(url, headers=FX_HEADERS, timeout=20)
            if not r.ok:
                continue
            payload = r.json()
            if payload.get("code") == 200 and (payload.get("status") or payload.get("tweet")):
                data = payload.get("status") or payload.get("tweet")
                break
        except Exception as e:  # noqa: BLE001
            log(f"  fxtwitter failed ({url}): {e}")

    enriched = {
        "id": pid,
        "text": post["text"],
        "translation": "",
        "timestamp": int(id_time(pid).timestamp()),
        "media": [],
    }
    if not data:
        return enriched

    if data.get("text"):
        enriched["text"] = html.unescape(data["text"]).strip()
    if data.get("created_timestamp"):
        enriched["timestamp"] = int(data["created_timestamp"])

    tr = data.get("translation") or {}
    if isinstance(tr, dict) and tr.get("text"):
        tr_text = html.unescape(tr["text"]).strip()
        if TRANSLATE_TO != "fa" or PERSIAN_RE.search(tr_text):
            enriched["translation"] = tr_text

    media_obj = data.get("media") or {}
    items = media_obj.get("all") or (
        (media_obj.get("photos") or []) + (media_obj.get("videos") or [])
    )
    media_out = []
    for item in items[:10]:
        kind = (item.get("type") or "").lower()
        if kind in ("video", "gif"):
            vid_url = _best_video_url(item)
            if vid_url:
                media_out.append({"type": "video", "url": vid_url})
        elif kind == "photo" and item.get("url"):
            media_out.append({"type": "photo", "url": item["url"]})
    enriched["media"] = media_out
    return enriched


def translate_free(text: str, target_lang: str) -> str:
    """Free translation via Google Translate's public gtx endpoint."""
    text = text.strip()
    if not text or not target_lang:
        return ""
    try:
        r = requests.get(
            "https://translate.googleapis.com/translate_a/single",
            params={
                "client": "gtx",
                "sl": "auto",
                "tl": target_lang,
                "dt": "t",
                "q": text[:4500],
            },
            headers={"User-Agent": UA},
            timeout=20,
        )
        r.raise_for_status()
        data = r.json()
        translated = "".join(part[0] for part in (data[0] or []) if part and part[0])
        return translated.strip()
    except Exception as e:  # noqa: BLE001
        log(f"  translation failed: {e}")
        return ""


def get_translation(post: dict) -> str:
    if not TRANSLATE_TO:
        return ""
    if post.get("translation"):
        return post["translation"]
    return translate_free(post["text"], TRANSLATE_TO)


# ---------- helpers ----------
def id_time(post_id: str) -> datetime:
    """Post IDs embed their creation time."""
    ms = (int(post_id) >> 22) + 1288834974657
    return datetime.fromtimestamp(ms / 1000, timezone.utc)


def pick_new(posts: list[dict], last_id: str | None) -> list[dict]:
    seen, out = set(), []
    cutoff = datetime.now(timezone.utc) - timedelta(hours=FIRST_RUN_HOURS)
    for p in posts:
        if p["id"] in seen:
            continue
        seen.add(p["id"])
        if last_id:
            if int(p["id"]) <= int(last_id):
                continue
        elif id_time(p["id"]) < cutoff:
            continue
        out.append(p)
    return sorted(out, key=lambda p: int(p["id"]))  # oldest first


def get_channel_button() -> tuple[str, str] | None:
    """Return (label, url) for your channel button, or None if not configured."""
    url = CHANNEL_URL
    if not url and TG_CHAT.startswith("@"):
        url = f"https://t.me/{TG_CHAT.lstrip('@')}"
    if not url:
        return None
    label = CHANNEL_TEXT or (TG_CHAT if TG_CHAT.startswith("@") else "کانال ما")
    return label, url


def split_headline(text: str) -> tuple[str, str]:
    """Split a post into (headline, rest). Handles both English and Persian punctuation."""
    text = text.strip()
    if "\n" in text:
        head, rest = text.split("\n", 1)
        return head.strip(), rest.strip()
    m = re.match(r"(.{10,220}?[.!?؟])\s+(\S.*)$", text, re.S)
    if m:
        return m.group(1).strip(), m.group(2).strip()
    return text, ""


def _esc_paragraphs(text: str, ltr: bool = False) -> str:
    blocks = []
    for para in re.split(r"\n{2,}", text.strip()):
        lines = [html.escape(line.strip()) for line in para.splitlines() if line.strip()]
        if not lines:
            continue
        inner = "<br/>".join(f"{LRI}{ln}{PDI}" if ltr else ln for ln in lines)
        blocks.append(f"<p>{inner}</p>")
    return "".join(blocks)


def _media_html_and_bindings(media_items: list[dict]) -> tuple[str, list[dict]]:
    if not media_items:
        return "", []
    bindings = []
    tags = []
    for idx, item in enumerate(media_items):
        mid = f"m{idx}"
        if item["type"] == "video":
            tags.append(f'<video src="tg://video?id={mid}"/>')
            bindings.append({"id": mid, "media": {"type": "video", "media": item["url"]}})
        else:
            tags.append(f'<img src="tg://photo?id={mid}"/>')
            bindings.append({"id": mid, "media": {"type": "photo", "media": item["url"]}})
    if len(tags) == 1:
        return f"<figure>{tags[0]}</figure>", bindings
    return f"<tg-collage>{''.join(tags)}</tg-collage>", bindings


# ---------- message builders ----------
def build_rich_message(post: dict, translated: str, include_media: bool = True) -> dict:
    """Build an InputRichMessage payload for Telegram Bot API 10.x sendRichMessage."""
    post_url = f"https://x.com/{USERNAME}/status/{post['id']}"
    ts = int(post.get("timestamp") or id_time(post["id"]).timestamp())
    ts_fallback = datetime.fromtimestamp(ts, timezone.utc).strftime("%Y-%m-%d %H:%M UTC")

    parts = []
    has_translation = bool(translated)

    # Top section: Persian translation (if available), else original text.
    top_text = (translated or post["text"])[:12000]
    head, rest = split_headline(top_text)
    parts.append(f"<h2>{html.escape(head)}</h2>")
    if rest:
        parts.append(_esc_paragraphs(rest, ltr=not has_translation))

    # Inline media (single photo/video or collage grid).
    bindings = []
    if include_media and EMBED_MEDIA and post.get("media"):
        media_html, bindings = _media_html_and_bindings(post["media"])
        parts.append(media_html)

    # Bottom section: original English text inside a clean disclosure block.
    if has_translation:
        parts.append("<hr/>")
        open_attr = "" if COLLAPSE_ORIGINAL else " open"
        orig_html = _esc_paragraphs(post["text"][:12000], ltr=True)
        parts.append(
            f"<details{open_attr}>"
            f"<summary>🇬🇧 متن اصلی (English)</summary>"
            f"{orig_html}"
            f"</details>"
        )

    # Footer with localized native timestamp + hashtags.
    footer_bits = [f'<tg-time unix="{ts}" format="wDt">{html.escape(ts_fallback)}</tg-time>']
    if HASHTAGS:
        footer_bits.append(html.escape(HASHTAGS))
    parts.append(f"<footer>{'  •  '.join(footer_bits)}</footer>")

    # Side-by-side buttons: Dexerto post link + your channel link.
    safe_url = html.escape(post_url, quote=True)
    buttons = [
        f'<tg-button type="url" style="primary" url="{safe_url}">{html.escape(LINK_TEXT)}</tg-button>'
    ]
    ch_btn = get_channel_button()
    if ch_btn:
        ch_label, ch_url = ch_btn
        safe_ch_url = html.escape(ch_url, quote=True)
        buttons.append(
            f'<tg-button type="url" style="success" url="{safe_ch_url}">{html.escape(ch_label)}</tg-button>'
        )
    parts.append(f'<tg-button-row align="center">{"".join(buttons)}</tg-button-row>')

    rich_message = {
        "html": "".join(parts),
        "is_rtl": bool(has_translation and TRANSLATE_TO == "fa"),
    }
    if bindings:
        rich_message["media"] = bindings
    return rich_message


def build_classic_message(post: dict, translated: str) -> tuple[str, dict, dict]:
    """Fallback classic sendMessage (HTML) payload with inline keyboard buttons."""
    post_url = f"https://x.com/{USERNAME}/status/{post['id']}"
    preview_url = f"https://{PREVIEW_DOMAIN}/{USERNAME}/status/{post['id']}"

    parts = []
    if translated:
        fa_head, fa_rest = split_headline(translated[:1800])
        parts.append(f"<b>{html.escape(fa_head)}</b>")
        if fa_rest:
            parts.append(html.escape(fa_rest))
        orig_block = html.escape(post["text"][:1500])
        parts.append(f"<blockquote expandable>{LRI}{orig_block}{PDI}</blockquote>")
    else:
        head, rest = split_headline(post["text"][:3000])
        parts.append(f"<b>{html.escape(head)}</b>")
        if rest:
            parts.append(f"<blockquote>{html.escape(rest)}</blockquote>")

    if HASHTAGS:
        parts.append(html.escape(HASHTAGS))

    text = "\n\n".join(parts)[:4090]
    if LINK_PREVIEW:
        options = {"url": preview_url, "prefer_large_media": True}
    else:
        options = {"is_disabled": True}

    row = [{"text": LINK_TEXT, "url": post_url}]
    ch_btn = get_channel_button()
    if ch_btn:
        ch_label, ch_url = ch_btn
        row.append({"text": ch_label, "url": ch_url})
    reply_markup = {"inline_keyboard": [row]}

    return text, options, reply_markup


# ---------- telegram sending ----------
def _tg_post(method: str, payload: dict) -> requests.Response:
    url = f"https://api.telegram.org/bot{TG_TOKEN}/{method}"
    for _ in range(5):
        r = requests.post(url, json=payload, timeout=45)
        if r.status_code == 429:
            wait = r.json().get("parameters", {}).get("retry_after", 5) + 1
            time.sleep(wait)
            continue
        return r
    sys.exit(f"Telegram ({method}): too many rate-limit retries")


def send_telegram(post: dict, translated: str) -> None:
    if USE_RICH_MESSAGES:
        # 1) Try rich message with embedded media.
        if EMBED_MEDIA and post.get("media"):
            r = _tg_post(
                "sendRichMessage",
                {"chat_id": TG_CHAT, "rich_message": build_rich_message(post, translated, include_media=True)},
            )
            if r.ok:
                return
            log(f"  sendRichMessage with media failed ({r.status_code}): {r.text}")

        # 2) Try rich message without embedded media.
        r = _tg_post(
            "sendRichMessage",
            {"chat_id": TG_CHAT, "rich_message": build_rich_message(post, translated, include_media=False)},
        )
        if r.ok:
            return
        log(f"  sendRichMessage failed ({r.status_code}): {r.text}; falling back to sendMessage")

    # 3) Classic HTML fallback with inline keyboard buttons.
    text, preview_options, reply_markup = build_classic_message(post, translated)
    r = _tg_post(
        "sendMessage",
        {
            "chat_id": TG_CHAT,
            "text": text,
            "parse_mode": "HTML",
            "link_preview_options": preview_options,
            "reply_markup": reply_markup,
        },
    )
    if not r.ok:
        sys.exit(f"Telegram error {r.status_code}: {r.text}")


def main() -> None:
    state = load_state()
    fetched = fetch_posts()
    if fetched:
        newest = max(fetched, key=lambda p: int(p["id"]))
        log(f"Newest post in feed: {id_time(newest['id']):%Y-%m-%d %H:%M} UTC")
    posts = pick_new(fetched, state.get("last_id"))
    log(f"{len(posts)} new post(s) from @{USERNAME}")
    for p in posts:
        enriched = enrich_post(p)
        translated = get_translation(enriched)
        send_telegram(enriched, translated)
        state["last_id"] = p["id"]
        save_state(state)  # saved after every send, so it never re-sends
        time.sleep(3)


if __name__ == "__main__":
    main()
