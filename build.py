#!/usr/bin/env python3
"""Build the portfolio site into dist/.

Reads site.json and the photos/<category>/ folders, makes web-sized copies
of every photo (metadata and GPS stripped, colour converted to sRGB), and
fills in the page template from src/.

    python build.py            build into dist/
    python build.py --serve    build, then preview at http://localhost:8000
"""

import hashlib
import html
import io
import json
import os
import re
import shutil
import sys
from concurrent.futures import ProcessPoolExecutor
from datetime import date
from pathlib import Path
from urllib.parse import quote

from PIL import ImageDraw, ExifTags, Image, ImageCms, ImageFilter, ImageOps

ROOT = Path(__file__).resolve().parent
SRC = ROOT / "src"
PHOTOS = ROOT / "photos"
DIST = ROOT / "dist"
CACHE = ROOT / ".cache"

# Dark / light switch in the header (theme.js shows the right icon and label).
THEME_TOGGLE = (
    '<button class="theme-toggle" type="button" aria-label="Switch between dark and light mode">'
    '<svg class="i-sun" viewBox="0 0 24 24" aria-hidden="true" focusable="false">'
    '<circle cx="12" cy="12" r="4.2"/><path d="M12 2.5v2.2M12 19.3v2.2M2.5 12h2.2M19.3 12h2.2'
    'M5.3 5.3l1.6 1.6M17.1 17.1l1.6 1.6M5.3 18.7l1.6-1.6M17.1 6.9l1.6-1.6"/></svg>'
    '<svg class="i-moon" viewBox="0 0 24 24" aria-hidden="true" focusable="false">'
    '<path d="M20 14.6A8.2 8.2 0 0 1 9.4 4a8.2 8.2 0 1 0 10.6 10.6z"/></svg>'
    '</button>'
)

# Image settings. Changing any of these re-processes every photo.
GRID_BOX = (2400, 900)   # gallery thumbnails: fit inside this box (sharp at the bigger rows)
FULL_EDGE = 2400         # full-screen viewer: longest edge
GRID_QUALITY = 78
FULL_QUALITY = 84
SETTINGS_KEY = f"v4-{GRID_BOX}-{FULL_EDGE}-{GRID_QUALITY}-{FULL_QUALITY}"

PHOTO_EXTS = {".jpg", ".jpeg", ".png", ".webp", ".tif", ".tiff"}
UNSUPPORTED_EXTS = {".arw", ".cr2", ".cr3", ".nef", ".dng", ".raf", ".orf",
                    ".rw2", ".heic", ".heif"}
LARGE_FILE_MB = 6

IN_ACTIONS = os.environ.get("GITHUB_ACTIONS") == "true"
SRGB = ImageCms.ImageCmsProfile(ImageCms.createProfile("sRGB"))

CAMERA_NAMES = {
    "ILCE-6700": "Sony α6700",
    "ILCE-6400": "Sony α6400",
    "ILCE-6600": "Sony α6600",
    "ILCE-7M3": "Sony α7 III",
    "ILCE-7M4": "Sony α7 IV",
    "ILCE-7CM2": "Sony α7C II",
    "ILME-FX30": "Sony FX30",
    "ILME-FX3": "Sony FX3",
}

CAMERA_FILENAME = re.compile(
    r"^(_?dsc[f_]?|img|dji|pxl|mvimg|gopr|_mg|mg|p\d{3}|screenshot|photo)[\s_-]*\d+",
    re.IGNORECASE,
)


# ---------------------------------------------------------------- messages

def warn(message, path=None):
    if IN_ACTIONS:
        where = f" file={path.relative_to(ROOT)}" if path else ""
        print(f"::warning{where}::{message}")
    else:
        prefix = f"{path.relative_to(ROOT)}: " if path else ""
        print(f"  warning: {prefix}{message}")


# ---------------------------------------------------------------- helpers

def natural_key(name):
    return [int(part) if part.isdigit() else part.lower()
            for part in re.split(r"(\d+)", name)]


def strip_order_prefix(stem):
    return re.sub(r"^\d+[\s._-]+", "", stem)


def slugify(text):
    slug = re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")
    return slug or "photo"


def title_from_filename(stem):
    """A caption from a descriptive filename, or None for camera names."""
    name = strip_order_prefix(stem)
    if CAMERA_FILENAME.match(name) or len(re.findall(r"[A-Za-z]", name)) < 3:
        return None
    words = re.sub(r"[_-]+", " ", name).strip()
    words = re.sub(r"\s+", " ", words)
    return words[:1].upper() + words[1:]


def as_float(value):
    try:
        number = float(value)
    except (TypeError, ValueError, ZeroDivisionError):
        return None
    return number if number > 0 else None


def camera_settings(img):
    """Readable shooting settings from EXIF, plus whether GPS data exists."""
    exif = img.getexif()
    sub = exif.get_ifd(ExifTags.IFD.Exif)
    has_gps = bool(exif.get_ifd(ExifTags.IFD.GPSInfo))

    make = str(exif.get(0x010F) or "").strip().strip("\x00")
    model = str(exif.get(0x0110) or "").strip().strip("\x00")
    focal = as_float(sub.get(0x920A))
    fnum = as_float(sub.get(0x829D))
    shutter = as_float(sub.get(0x829A))
    iso = sub.get(0x8827)
    if isinstance(iso, (tuple, list)):
        iso = iso[0] if iso else None

    # Each detail is (label, value); the viewer shows the label small and the value big.
    parts = []
    if model:
        if model in CAMERA_NAMES:
            camera = CAMERA_NAMES[model]
        elif model.startswith(("ILCE-", "ILME-")) and make.upper() == "SONY":
            camera = "Sony " + model.split("-", 1)[1]
        elif make and not model.lower().startswith(make.lower().split()[0]):
            camera = f"{make.title()} {model}"
        else:
            camera = model
        parts.append(("camera", camera))
    lens = lens_name(sub.get(0xA434))
    if lens:
        parts.append(("lens", lens))
    if focal:
        parts.append(("focal length", f"{round(focal)} mm"))
    if fnum:
        parts.append(("aperture", f"f/{round(fnum, 1):g}"))
    if shutter:
        if shutter >= 0.3:
            parts.append(("shutter", f"{round(shutter, 1):g} s"))
        else:
            parts.append(("shutter", f"1/{round(1 / shutter)} s"))
    if iso:
        parts.append(("ISO", str(iso)))
    return parts, has_gps


def lens_name(raw):
    """'E 17-70mm F2.8 B070' -> '17–70mm f/2.8'. Falls back to the raw name."""
    name = str(raw or "").strip().strip("\x00").strip()
    if not name:
        return None
    m = re.search(r"(\d+(?:\.\d+)?)(?:\s*-\s*(\d+(?:\.\d+)?))?\s*mm", name, re.I)
    if not m:
        return name[:40]
    lo, hi = m.group(1), m.group(2)
    text = lo + (f"\u2013{hi}" if hi and hi != lo else "") + "mm"
    a = re.search(r"F\s?/?\s?(\d+(?:\.\d+)?)(?:\s*-\s*(\d+(?:\.\d+)?))?", name[m.end():], re.I)
    if a:
        flo, fhi = a.group(1), a.group(2)
        text += f" f/{flo}" + (f"\u2013{fhi}" if fhi and fhi != flo else "")
    return text


def to_srgb(img):
    """Convert to 8-bit sRGB so colours look right once the profile is gone."""
    icc = img.info.get("icc_profile")
    if img.mode in ("RGBA", "LA", "PA") or (img.mode == "P" and "transparency" in img.info):
        img = img.convert("RGBA")
        backdrop = Image.new("RGBA", img.size, (41, 42, 41, 255))
        img = Image.alpha_composite(backdrop, img)
    if icc:
        try:
            source = ImageCms.ImageCmsProfile(io.BytesIO(icc))
            name = ImageCms.getProfileDescription(source).lower()
            if "srgb" not in name and "iec61966" not in name:
                if img.mode not in ("RGB", "CMYK", "L"):
                    img = img.convert("RGB")
                img = ImageCms.profileToProfile(img, source, SRGB, outputMode="RGB")
        except (ImageCms.PyCMSError, OSError, ValueError):
            pass  # unreadable profile: fall back to treating it as sRGB
    if img.mode != "RGB":
        img = img.convert("RGB")
    return img


def process_photo(job):
    """Runs in a worker process. Returns metadata for one photo."""
    src, digest = job
    meta_path = CACHE / f"{digest}.json"
    grid_path = CACHE / f"{digest}-g.webp"
    full_path = CACHE / f"{digest}-f.webp"
    if meta_path.exists() and grid_path.exists() and full_path.exists():
        return json.loads(meta_path.read_text())

    with Image.open(src) as opened:
        opened.load()
        settings, has_gps = camera_settings(opened)
        img = ImageOps.exif_transpose(opened)
        img.info["icc_profile"] = opened.info.get("icc_profile")
        img = to_srgb(img)

    full = img.copy()
    full.thumbnail((FULL_EDGE, FULL_EDGE), Image.Resampling.LANCZOS)
    full.info = {}
    full.save(full_path, "WEBP", quality=FULL_QUALITY, method=5)

    grid = img.copy()
    grid.thumbnail(GRID_BOX, Image.Resampling.LANCZOS)
    grid = grid.filter(ImageFilter.UnsharpMask(radius=0.8, percent=45, threshold=2))
    grid.info = {}
    grid.save(grid_path, "WEBP", quality=GRID_QUALITY, method=5)

    r, g, b = img.resize((1, 1), Image.Resampling.BOX).getpixel((0, 0))
    meta = {
        "w": full.width, "h": full.height,
        "gw": grid.width, "gh": grid.height,
        "c": f"#{r:02x}{g:02x}{b:02x}",
        "x": settings,
        "gps": has_gps,
    }
    meta_path.write_text(json.dumps(meta))
    return meta


def file_digest(path):
    h = hashlib.sha1(SETTINGS_KEY.encode())
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()[:16]


def youtube_id(value):
    value = str(value).strip()
    match = re.search(r"(?:v=|youtu\.be/|shorts/|embed/|live/)([A-Za-z0-9_-]{11})", value)
    if match:
        return match.group(1)
    return value if re.fullmatch(r"[A-Za-z0-9_-]{11}", value) else None


# ---------------------------------------------------------------- build

def add_files(folder, entry, jobs):
    files = sorted((p for p in folder.iterdir() if p.is_file()), key=lambda p: natural_key(p.name))
    for path in files:
        ext = path.suffix.lower()
        if ext in UNSUPPORTED_EXTS:
            warn(f"{ext} files can't be shown on the web. Export a JPG instead.", path)
            continue
        if ext not in PHOTO_EXTS:
            continue
        size_mb = path.stat().st_size / 1e6
        if size_mb > LARGE_FILE_MB:
            warn(f"{size_mb:.0f} MB is large for the repo. Export at 2560 px "
                 "on the long edge to save space.", path)
        digest = file_digest(path)
        entry["files"].append((path, digest))
        jobs.append((path, digest))


STORY_KEYS = {"title": "title", "place": "place", "where": "place", "location": "place",
              "date": "date", "when": "date", "client": "client", "business": "client",
              "category": "category", "cover": "cover", "photos": "photos",
              "quote": "quote", "said": "quote", "by": "quote_by",
              "link": "link", "website": "link", "instagram": "link",
              "delivered": "delivered", "deliverables": "delivered",
              "layout": "layout"}


def story_link(value):
    """A client's website or @instagram as a safe https link (anything else is dropped)."""
    v = str(value or "").strip()
    if v.startswith("@") and re.fullmatch(r"@[\w.]{1,30}", v):
        return "https://instagram.com/" + v[1:]
    if re.match(r"^https?://[^\s\"'<>]+$", v, re.I):
        return v
    if re.fullmatch(r"[\w.-]+\.[a-z]{2,}(/[^\s\"'<>]*)?", v, re.I):
        return "https://" + v
    return ""


def link_handle(text, link):
    """Turn the client's own @instagram into a link where the story mentions it."""
    m = re.fullmatch(r"https://instagram\.com/([\w.]+)", link or "")
    if not m:
        return text
    a = f'<a class="story-link" href="{esc(link)}" target="_blank" rel="noopener">@{m.group(1)}</a>'
    return re.sub(rf"@{re.escape(m.group(1))}(?!\w)", lambda _: a, text)


def read_story(folder):
    """story.txt: 'key: value' lines (title, place, date, client, category, cover),
    then the story itself. Blank lines separate paragraphs."""
    story = {"paragraphs": []}
    path = folder / "story.txt"
    if not path.exists():
        warn("no story.txt in this roll, so it shows without a story", folder)
        return story
    lines = path.read_text(encoding="utf-8", errors="replace").replace("\r\n", "\n").split("\n")
    i = 0
    while i < len(lines):
        line = lines[i].strip()
        m = re.match(r"^([A-Za-z]+)\s*:\s*(.*)$", line)
        if m and m.group(1).lower() in STORY_KEYS:
            key = STORY_KEYS[m.group(1).lower()]
            value = m.group(2).strip()
            if key == "photos":
                # Photos already in category folders, e.g. "street/01-DSC00496.jpg, landscapes/02-x.jpg"
                story["photos"] = [p.strip().strip("/") for p in value.split(",") if p.strip()]
            else:
                story[key] = value
            i += 1
        elif not line:
            i += 1
        else:
            break
    paragraph = []
    for line in lines[i:] + [""]:
        if line.strip():
            paragraph.append(line.strip())
        elif paragraph:
            story["paragraphs"].append(" ".join(paragraph))
            paragraph = []
    return story


def read_chapters(folder):
    """chapters.json beside a story.txt: alt text for its photos, and how a
    "layout: cinematic" story is laid out (stack, grid and full chapters)."""
    path = folder / "chapters.json"
    if not path.exists():
        return {}
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except ValueError as exc:
        warn(f"chapters.json couldn't be read ({exc}), so it's ignored", path)
        return {}


def collect(config):
    categories, jobs = [], []
    for cat in config["categories"]:
        folder = PHOTOS / cat["folder"]
        entry = {"id": slugify(cat["folder"]), "label": cat.get("label") or cat["folder"].title(),
                 "cover": str(cat.get("cover") or "").strip(), "files": []}
        if folder.is_dir():
            add_files(folder, entry, jobs)
        else:
            warn(f"folder photos/{cat['folder']} doesn't exist, so that category is empty")
        categories.append(entry)
    # Stories: one folder per shoot under photos/stories, each with a story.txt.
    folders = []
    for name in ("stories", "rolls"):
        base = PHOTOS / name
        if base.is_dir():
            folders += [d for d in base.iterdir() if d.is_dir() and not d.name.startswith(".")]
    folders.sort(key=lambda p: natural_key(p.name))
    if folders:
        for folder in folders:
            story = read_story(folder)
            story["chapters"] = read_chapters(folder)
            slug = slugify(strip_order_prefix(folder.name)) or "roll"
            name = re.sub(r"[_-]+", " ", strip_order_prefix(folder.name)).strip()
            story.setdefault("title", name[:1].upper() + name[1:])
            entry = {"id": "story-" + slug, "label": story["title"], "cover": story.get("cover", ""),
                     "files": [], "roll": story, "folder": folder}
            add_files(folder, entry, jobs)
            categories.append(entry)
    return categories, jobs


def work_slug(roll):
    return roll["id"].removeprefix("story-")


def render(template, values):
    return re.sub(r"\{\{\s*(\w+)\s*\}\}", lambda m: values.get(m.group(1), ""), template)


def esc(text):
    return html.escape(str(text), quote=True)


def share_card(mode, photo_path):
    """1200 x 630 link-preview picture."""
    W, H = 1200, 630
    logo = Image.open(SRC / "share-logo.png").convert("RGBA")
    if mode == "logo" or photo_path is None:
        card = Image.new("RGB", (W, H), (41, 42, 41))
        lw = 820
        mark = logo.resize((lw, round(lw * logo.height / logo.width)), Image.Resampling.LANCZOS)
        x, y = (W - lw) // 2, (H - mark.height) // 2 + 12
        # The optical axis through the logo, as on the site: dash, gap, dot, gap.
        draw = ImageDraw.Draw(card)
        ay = y + round(0.3846 * mark.height)
        pos = 0
        while pos < W:
            for length, on in ((27, True), (9, False), (3, True), (9, False)):
                if on:
                    draw.line([(pos, ay), (min(W, pos + length), ay)], fill=(99, 98, 94), width=2)
                pos += length
        card.paste(mark, (x, y), mark)
        return card
    with Image.open(photo_path) as opened:
        img = to_srgb(ImageOps.exif_transpose(opened))
    card = ImageOps.fit(img, (W, H), Image.Resampling.LANCZOS).convert("RGB")
    card.info = {}
    if mode == "photo+logo":
        # A dark fade along the bottom so the logo reads on any photo.
        fade = Image.new("L", (1, H))
        for yy in range(H):
            t = max(0.0, (yy - H * 0.35) / (H * 0.65))
            fade.putpixel((0, yy), int(205 * t ** 1.4))
        shade = Image.new("RGB", (W, H), (20, 20, 19))
        card = Image.composite(shade, card, fade.resize((W, H)))
        lw = 520
        mark = logo.resize((lw, round(lw * logo.height / logo.width)), Image.Resampling.LANCZOS)
        card.paste(mark, (52, H - mark.height - 28), mark)
    return card


def feature_page(r, chapters, where, file_of, values, site_url, following):
    """A cinematic story page: chapters.json laid out with src/feature.html."""
    by_name = {file_of[p["id"]]: p for p in r["photos"]}

    def find(name):
        photo = by_name.get(name)
        if photo is None:
            warn(f"chapters.json: '{name}' isn't in this story's folder", where)
        return photo

    def tile(p, lazy=True, size="g", extra="", sizes=""):
        shot = esc(json.dumps(p.get("x", []), ensure_ascii=False))
        # Big tiles list both files, so large screens load the sharp one.
        pick = f'srcset="../../{esc(p["g"])} {p["gw"]}w, ../../{esc(p["f"])} {p["w"]}w" sizes="{sizes}" ' if sizes and p.get("gw") else ""
        return (f'<a class="ph{extra}" href="../../{esc(p["f"])}" style="--r:{p["w"] / p["h"]:.4f};background-color:{p["c"]}" data-x="{shot}">'
                f'<img src="../../{esc(p[size])}" {pick}width="{p["w"]}" height="{p["h"]}" {"loading=lazy " if lazy else ""}decoding="async" alt="{esc(p["alt"])}"></a>')

    def head(ch):
        if not ch.get("title"):
            return ""
        who = ch.get("credit") or {}
        credit = (f' <a class="story-link" href="{esc(who["url"])}" target="_blank" rel="noopener">{esc(who["name"])}</a>'
                  if who.get("name") and str(who.get("url", "")).startswith("https://") else "")
        note = f'<p class="ft-note">{esc(ch["note"])}{credit}</p>' if ch.get("note") else ""
        # "line" is one bigger sentence in the studio's own words. Never put words in someone's mouth here.
        line = f'<p class="ft-line">{esc(ch["line"])}</p>' if ch.get("line") else ""
        words = f'<div class="ft-words">{note}{line}</div>' if note or line else ""
        return f'<div class="ft-head"><h2 class="ft-h"><span class="sl" aria-hidden="true">/</span>{esc(ch["title"])}</h2>{words}</div>'

    blocks = []
    todo = list(chapters["chapters"])
    is_trio = lambda c: c.get("type") == "trio" and len(c.get("photos", [])) in (3, 4)

    def trio(ch, cls=""):
        found = [p for p in map(find, ch.get("photos", [])) if p]
        tiles = "".join(tile(p, sizes="(min-width: 1100px) 36vw, 100vw" if n == 0 else "(min-width: 1100px) 18vw, 50vw") for n, p in enumerate(found))
        return f'<div class="ft-stack ft-trio{" has-3" if len(found) == 4 else ""}{cls}">{tiles}</div>'

    while todo:
        ch = todo.pop(0)
        kind = ch.get("type", "grid")
        if is_trio(ch):
            intro = f'<div class="ft-lead">{head(ch)}</div>' if ch.get("title") else ""
            # A trio of 3 followed by a trio of 4 sits side by side on wide screens and fills the width.
            if len(ch["photos"]) == 3 and todo and is_trio(todo[0]) and len(todo[0]["photos"]) == 4 and not todo[0].get("title"):
                blocks.append(f'{intro}<div class="ft-pair">{trio(ch)}{trio(todo.pop(0))}</div>')
            else:
                blocks.append(intro + trio(ch, " is-solo" if len(ch["photos"]) == 3 else ""))
            continue
        if kind == "full":
            photo = find(ch.get("photo", ""))
            if photo:
                # "tall" is a vertical photo for phones, so nothing gets cropped to fill the screen.
                tall = find(ch["tall"]) if ch.get("tall") else None
                pics = (tile(photo, size="f", extra=" on-wide") + tile(tall, size="f", extra=" on-tall")) if tall else tile(photo, size="f")
                shape = f' style="--rt:{(tall or photo)["w"] / (tall or photo)["h"]:.4f}"'
                blocks.append(f'<section class="ft-full{" has-title" if ch.get("title") else ""}"{shape}>{pics}{head(ch)}</section>')
            continue
        tiles = "".join(tile(p, sizes="30vw") for p in map(find, ch.get("photos", [])) if p)
        intro = f'<div class="ft-lead">{head(ch)}</div>' if ch.get("title") else ""
        blocks.append(f'{intro}<div class="{"ft-stack" if kind == "stack" else "ft-grid"}">{tiles}</div>')

    hero = chapters.get("hero", {})
    wide = by_name.get(hero.get("wide")) or r["photos"][0]
    tall = by_name.get(hero.get("tall")) or wide
    hero_html = (f'<picture><source media="(max-aspect-ratio: 5/6)" srcset="../../{esc(tall["f"])}">'
                 f'<img src="../../{esc(wide["f"])}" alt="{esc(wide["alt"])}" fetchpriority="high"></picture>')

    meta = []
    for label, value in (("client", r["client"]), ("place", r["place"]), ("date", r["date"]),
                         ("delivered", r["delivered"]), ("shot on", ", ".join(r["shot"]))):
        if not value:
            continue
        text = (f'<a class="story-link" href="{esc(r["link"])}" target="_blank" rel="noopener">{esc(value)}</a>'
                if label == "client" and r["link"] else esc(value))
        meta.append(f'<div class="lb-set"><dt>{label}</dt><dd>{text}</dd></div>')

    # Its own link preview: the cover photo with the logo over it.
    og = ""
    source = next((p for p in where.iterdir() if p.name == hero.get("wide")), None)
    if source and site_url:
        slug = work_slug(r)
        (DIST / "work" / slug).mkdir(parents=True, exist_ok=True)
        card = DIST / "work" / slug / "og.jpg"
        share_card("photo+logo", source).save(card, "JPEG", quality=86, optimize=True, progressive=True)
        mark = hashlib.sha1(card.read_bytes()).hexdigest()[:8]
        og = (f'<meta property="og:image" content="{esc(site_url)}/work/{slug}/og.jpg?v={mark}">\n'
              '<meta property="og:image:width" content="1200">\n<meta property="og:image:height" content="630">\n'
              '<meta name="twitter:card" content="summary_large_image">')

    next_html = ""
    if following:
        next_html = (f'<a class="story-next" href="../../work/{esc(work_slug(following))}/"><span class="story-kicker">'
                     f'<span class="sl" aria-hidden="true">/</span>next story</span><span class="story-name">{esc(following["title"])}</span></a>')
    page = render((SRC / "feature.html").read_text(encoding="utf-8"), {
        **values,
        "og_tags": og,
        "hero_html": hero_html,
        "title_words": " ".join(f'<span class="w">{esc(w)}</span>' for w in r["title"].split()),
        "kicker": esc(chapters.get("kicker") or r["client"]),
        "story_html": "".join(f"<p>{link_handle(esc(p), r['link'])}</p>" for p in r["story"]),
        "chapters_html": "\n".join(blocks),
        "meta_html": "".join(meta),
        "cta": esc(chapters.get("cta") or "Want your business on here next?"),
        "about": quote(r["title"]),
        "next_html": next_html,
    })
    return page.replace('<header class="ft-hero" id="top">',
                        f'<header class="ft-hero" id="top" data-focus="{esc(json.dumps(hero.get("focus", {})))}">')


def build():
    config = json.loads((ROOT / "site.json").read_text(encoding="utf-8"))
    CACHE.mkdir(exist_ok=True)

    categories, jobs = collect(config)
    print(f"Processing {len(jobs)} photo(s)...")

    results = {}
    if jobs:
        with ProcessPoolExecutor(max_workers=os.cpu_count() or 2) as pool:
            for (path, digest), outcome in zip(jobs, pool.map(_safe_process, jobs)):
                if isinstance(outcome, str):
                    warn(f"skipped, couldn't read this image ({outcome})", path)
                else:
                    results[digest] = outcome

    if DIST.exists():
        shutil.rmtree(DIST)
    shutil.copytree(SRC, DIST, ignore=shutil.ignore_patterns("index.html", "contact.html", "service.html", "work.html", "feature.html", "share-logo.png", ".*"))

    data_categories, all_photos, used = [], [], set()
    gps_files = []
    for cat in categories:
        out_dir = DIST / "img" / cat["id"]
        out_dir.mkdir(parents=True, exist_ok=True)
        photos, seen, cover = [], set(), None
        for number, (path, digest) in enumerate(cat["files"], start=1):
            meta = results.get(digest)
            if not meta:
                continue
            used.add(digest)
            if meta.get("gps"):
                gps_files.append(path)
            slug = slugify(strip_order_prefix(path.stem))
            while slug in seen:
                slug += "-2"
            seen.add(slug)
            name = f"{slug}-{digest[:8]}"
            shutil.copyfile(CACHE / f"{digest}-g.webp", out_dir / f"{name}-g.webp")
            shutil.copyfile(CACHE / f"{digest}-f.webp", out_dir / f"{name}-f.webp")
            title = title_from_filename(path.stem)
            story_meta = cat.get("roll") or {}
            if story_meta and title and re.search(r"\d{2,}", strip_order_prefix(path.stem)):
                title = None  # e.g. "AlibabaFadeTrends-01-2400" is a file name, not a caption
            if story_meta:
                who = story_meta.get("client") or story_meta.get("title") or cat["label"]
                where = story_meta.get("place", "")
                default_alt = f"{who}{', ' + where if where else ''}, photo {len(photos) + 1} by Chief Ray Studio"
            else:
                default_alt = f"{cat['label']} photo {len(photos) + 1} by Chief Ray Studio"
            photo = {
                "id": f"{cat['id']}-{slug}",
                "g": f"img/{cat['id']}/{name}-g.webp",
                "gw": meta["gw"],
                "f": f"img/{cat['id']}/{name}-f.webp",
                "w": meta["w"], "h": meta["h"],
                "c": meta["c"],
                "alt": (story_meta.get("chapters") or {}).get("alt", {}).get(path.name) or title or default_alt,
            }
            if title:
                photo["t"] = title
            if config.get("show_camera_settings", True) and meta["x"]:
                photo["x"] = meta["x"]
            photos.append(photo)
            all_photos.append((path, photo))
            if cat["cover"] and path.name == cat["cover"]:
                cover = photo
        entry = {"id": cat["id"], "label": cat["label"], "photos": photos}
        if "roll" in cat:
            entry["roll"], entry["folder"] = cat["roll"], cat["folder"]
        if photos:
            # The cover card uses the photo named in site.json, else the first one.
            chosen = cover if cover else photos[0]
            if cat["cover"] and not cover and "roll" not in cat:
                warn(f"cover '{cat['cover']}' wasn't found in photos/{cat['id']}, using the first photo")
            entry["cover"], entry["coverColor"] = chosen["g"], chosen["c"]
        data_categories.append(entry)

    # Rolls: each shoot keeps its own page; its photos also join the category it names.
    rolls = [c for c in data_categories if "roll" in c]
    data_categories = [c for c in data_categories if "roll" not in c]
    by_path = {path.relative_to(PHOTOS).as_posix().lower(): photo for path, photo in all_photos}
    file_of = {photo["id"]: path.name for path, photo in all_photos}
    data_rolls, layouts = [], {}
    for number, roll in enumerate(rolls, start=1):
        story, where = roll["roll"], roll["folder"]
        # A roll can also borrow photos that live in the category folders.
        borrowed = []
        for ref in story.get("photos", []):
            photo = by_path.get(ref.lower())
            if photo is None:
                warn(f"'{ref}' in story.txt wasn't found under photos/", where)
                continue
            photo["r"] = roll["id"]
            borrowed.append(photo)
        if borrowed:
            roll["photos"] = borrowed + roll["photos"]
            chosen = next((p for p in roll["photos"] if story.get("cover") and file_of[p["id"]] == story["cover"]),
                          roll["photos"][0])
            roll["cover"], roll["coverColor"] = chosen["g"], chosen["c"]
        if not roll["photos"]:
            warn("this roll has no photos yet, so it's hidden", where)
            continue
        wanted = story.get("category", "").strip()
        home = ""
        if wanted:
            target = next((c for c in data_categories
                           if c["id"] == slugify(wanted) or c["label"].lower() == wanted.lower()), None)
            if target is None:
                warn(f"category '{wanted}' in story.txt doesn't match a category in site.json", where)
            else:
                home = target["id"]
                own = [p for p in roll["photos"] if p not in borrowed]
                for photo in own:
                    photo["r"] = roll["id"]
                    target["photos"].append(photo)
                # Keep the category in filename order (01-, 02-...) with the roll's photos mixed in.
                target["photos"].sort(key=lambda p: natural_key(file_of[p["id"]]))
                if "cover" not in target:
                    target["cover"], target["coverColor"] = roll["cover"], roll["coverColor"]
        shot = []
        for photo in roll["photos"]:
            camera = next((v for k, v in photo.get("x", []) if k == "camera"), None)
            if camera and camera not in shot:
                shot.append(camera)
        data_rolls.append({
            "id": roll["id"], "n": number, "title": story["title"], "category": home,
            "place": story.get("place", ""), "date": story.get("date", ""),
            "client": story.get("client", ""), "story": story["paragraphs"], "shot": shot,
            "cover": roll["cover"], "coverColor": roll["coverColor"], "photos": roll["photos"],
            "hero": next((p["f"] for p in roll["photos"] if p["g"] == roll["cover"]), roll["photos"][0]["f"]),
            "quote": story.get("quote", "").strip().strip('"\u201c\u201d'),
            "quoteBy": story.get("quote_by", "") or story.get("client", ""),
            "link": story_link(story.get("link", "")),
            "delivered": story.get("delivered", ""),
            # A cinematic story has its own scrolling page; cards link straight to it.
            "page": f"work/{work_slug(roll)}/" if story.get("layout") == "cinematic" and story["chapters"].get("chapters") else "",
        })
        layouts[roll["id"]] = (story["chapters"], where)
    data_rolls.reverse()   # newest roll (highest number) first

    # Remove cache entries for photos that no longer exist.
    for item in CACHE.iterdir():
        if item.name.split("-")[0].split(".")[0] not in used:
            item.unlink()

    if gps_files:
        warn(f"{len(gps_files)} photo(s) in the repo contain GPS location data. The website "
             "copies are cleaned, but anyone can download the originals from a public repo. "
             "Turn on 'Remove location info' when exporting.")
        for path in gps_files:
            warn("contains GPS location data", path)

    videos = []
    for item in config.get("videos", []):
        if isinstance(item, str):
            item = {"url": item}
        vid = youtube_id(item.get("url") or item.get("youtube") or "")
        if not vid:
            warn(f"couldn't find a YouTube video ID in {item!r}")
            continue
        url = str(item.get("url") or "")
        videos.append({"id": vid, "title": item.get("title", ""),
                       "vertical": bool(item.get("vertical")) or "/shorts/" in url})

    # Reels: MP4 files in reels/, played and downloadable on the site.
    reels = []
    for item in config.get("reels", []):
        name = Path(str(item.get("file") or "")).name
        if not name.lower().endswith(".mp4") or not (ROOT / "reels" / name).is_file():
            warn(f"couldn't find reels/{name} (an .mp4 file in the reels folder)")
            continue
        (DIST / "reels").mkdir(exist_ok=True)
        shutil.copyfile(ROOT / "reels" / name, DIST / "reels" / name)
        reel = {"file": "reels/" + name, "title": item.get("title", ""),
                "vertical": bool(item.get("vertical"))}
        poster = Path(str(item.get("poster") or "")).name
        if poster and (ROOT / "reels" / poster).is_file():
            shutil.copyfile(ROOT / "reels" / poster, DIST / "reels" / poster)
            reel["poster"] = "reels/" + poster
        elif poster:
            warn(f"couldn't find reels/{poster} (the poster for {name})")
        reels.append(reel)

    # Share image for link previews.
    share = None
    wanted = str(config.get("share_photo") or "").strip().strip("/")
    for path, _photo in all_photos:
        rel = path.relative_to(PHOTOS).as_posix()
        if wanted and (rel == wanted or path.name == wanted):
            share = path
            break
    if share is None and all_photos:
        if wanted:
            warn(f"share_photo '{wanted}' wasn't found, using the first photo instead")
        share = all_photos[0][0]
    site_url = str(config.get("site_url") or "").strip().rstrip("/")
    # The picture shown when the site is shared (iMessage, Instagram, WhatsApp...).
    # "logo": the logo on charcoal. "photo+logo": a photo with the logo over it.
    # "photo": just the photo.
    mode = str(config.get("share_image") or "logo").strip().lower()
    if mode not in ("logo", "photo", "photo+logo"):
        warn(f"share_image '{mode}' isn't one of logo, photo or photo+logo; using logo")
        mode = "logo"
    card = share_card(mode, share)
    card.save(DIST / "og.jpg", "JPEG", quality=88, optimize=True, progressive=True)
    # A fingerprint in the address makes apps fetch the new picture when it changes.
    og_version = hashlib.sha1((DIST / "og.jpg").read_bytes()).hexdigest()[:8]
    share = True

    def og_tags_for(prefix):
        if not share:
            return ""
        og_url = (f"{site_url}/og.jpg" if site_url else f"{prefix}og.jpg") + f"?v={og_version}"
        return (f'<meta property="og:image" content="{esc(og_url)}">\n'
                '<meta property="og:image:width" content="1200">\n'
                '<meta property="og:image:height" content="630">\n'
                '<meta name="twitter:card" content="summary_large_image">')
    og_tags = og_tags_for("")
    canonical = ""
    if site_url:
        canonical = (f'<link rel="canonical" href="{esc(site_url)}/">\n'
                     f'<meta property="og:url" content="{esc(site_url)}/">')

    # Text sections.
    name = config.get("name", "Portfolio")
    # The logo and header mark are inlined so their slash can take the accent colour.
    logo_svg = (SRC / "logo.svg").read_text(encoding="utf-8").strip()
    mark_svg = (SRC / "mark.svg").read_text(encoding="utf-8").strip()
    about_html = "\n".join(f"<p>{esc(p)}</p>" for p in config.get("about", []) if p)
    services = [s for s in config.get("services", []) if s]
    services_html = ""
    if services:
        items = "".join(f"<li>{esc(s)}</li>" for s in services)
        services_html = f'<h3 class="services-title">What I shoot</h3><ul class="services">{items}</ul>'

    email = str(config.get("email") or "").strip()
    if not email:
        warn("email is empty in site.json, so there's no email link to show")
    links = []
    insta = str(config.get("instagram") or "").strip().lstrip("@")
    if insta:
        insta = insta.rstrip("/").split("/")[-1]
        links.append(f'<li><a href="https://www.instagram.com/{esc(insta)}/" rel="me noopener">'
                     f"Instagram @{esc(insta)}</a></li>")
    phone = str(config.get("phone") or "").strip()
    if phone:
        tel = re.sub(r"[^\d+]", "", phone)
        links.append(f'<li><a href="tel:{esc(tel)}">{esc(phone)}</a></li>')
    links_html = f'<ul class="contact-links">{"".join(links)}</ul>' if links else ""

    form_cfg = config.get("contact_form") or {}
    web3forms_key = str(form_cfg.get("web3forms_key") or "").strip()
    if not web3forms_key:
        warn("contact_form.web3forms_key is empty, so the contact form opens the visitor's "
             "email app instead of sending. Get a free key at web3forms.com.")
    has_contact_page = bool(web3forms_key or email or links)

    # Homepage strip: email, links, and a button to the full contact page.
    contact_parts = []
    if email:
        contact_parts.append(f'<a class="email" href="mailto:{esc(email)}">{esc(email)}</a>')
    if links_html:
        contact_parts.append(links_html)
    if has_contact_page:
        contact_parts.append('<p class="contact-cta"><a class="nav-cta" href="contact/">Send a message</a></p>')

    nav_style = str(config.get("nav_style") or "path").strip().lower()
    if nav_style not in ("path", "covers", "index"):
        warn(f"nav_style '{nav_style}' isn't one of path, covers or index; using path")
        nav_style = "path"

    payload = {
        "categories": data_categories,
        "rolls": data_rolls,
        "videos": videos,
        "reels": reels,
    }
    data_json = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
    data_json = data_json.replace("</", "<\\/")

    version = hashlib.sha1()
    for f in ("styles.css", "app.js", "contact.js", "theme.js", "motion.js", "feature.css", "feature.js", "logo.svg"):
        version.update((SRC / f).read_bytes())

    seo_title = str(config.get("seo_title") or name)
    city = str(config.get("city") or "").strip()
    region = str(config.get("region") or "").strip()
    areas = [a for a in config.get("areas_served", []) if a]
    pages = [pg for pg in config.get("pages", []) if pg.get("slug")]
    business = {
        "@context": "https://schema.org",
        "@type": "ProfessionalService",
        "@id": (site_url or "") + "/#business",
        "name": name,
        "description": config.get("description", ""),
        "url": (site_url or "") + "/",
        "image": (site_url or "") + "/og.jpg",
        "logo": (site_url or "") + "/icon-192.png",
        "founder": {"@type": "Person", "name": "Sam"},
        "knowsAbout": ["Food photography", "Business photography", "Portrait photography",
                       "Real estate photography", "Videography"],
    }
    if email:
        business["email"] = email
    if phone:
        business["telephone"] = phone
    if city:
        business["address"] = {"@type": "PostalAddress", "addressLocality": city,
                               "addressRegion": region, "addressCountry": "CA"}
    if areas:
        business["areaServed"] = [{"@type": "City", "name": a} for a in areas]
    if insta:
        business["sameAs"] = [f"https://www.instagram.com/{insta}/"]
    if pages:
        business["hasOfferCatalog"] = {"@type": "OfferCatalog", "name": "Photo and video services",
            "itemListElement": [{"@type": "Offer", "itemOffered": {"@type": "Service",
                "name": pg.get("nav") or pg["h1"], "url": f"{site_url}/{pg['slug']}/"}} for pg in pages]}

    def jsonld(obj):
        text = json.dumps(obj, ensure_ascii=False, separators=(",", ":")).replace("</", "<\\/")
        return f'<script type="application/ld+json">{text}</script>'

    page = render((SRC / "index.html").read_text(encoding="utf-8"), {
        "title": esc(seo_title),
        "jsonld": jsonld(business),
        "logo_svg": logo_svg.replace('role="img" aria-labelledby="logo-title"', 'aria-hidden="true" focusable="false"'),
        "h1_text": esc(f"{name}: photographer and videographer in {city}, {region}" if city else name),
        "recent_html": "".join(
            f'<a href="work/{esc(work_slug(r))}/"><img src="{esc(r["cover"])}" alt="{esc((r["client"] or r["title"]) + " photo shoot")}" loading="lazy">'
            f'<span>{esc(r["title"])}</span><small>{esc(" · ".join(x for x in (r["client"], r["place"]) if x))}</small></a>'
            for r in data_rolls[:2]),
        "name": esc(name),
        "description": esc(config.get("description", "")),
        "tagline": esc(config.get("tagline", "")),
        "logo_svg": logo_svg,
        "mark_svg": mark_svg,
        "theme_toggle": THEME_TOGGLE,
        "motion": "on" if config.get("motion", True) else "off",
        "about_html": about_html,
        "services_html": services_html,
        "contact_html": "\n".join(contact_parts),
        "contact_hidden": "" if has_contact_page or contact_parts else " hidden",
        "contact_link_hidden": "" if has_contact_page else " hidden",
        "nav_style": nav_style,
        "og_tags": og_tags,
        "canonical": canonical,
        "year": str(date.today().year),
        "version": version.hexdigest()[:8],
        "data_json": data_json,
    })
    (DIST / "index.html").write_text(page, encoding="utf-8")

    # The contact page lives at /contact/ so it has its own link to share.
    if has_contact_page:
        types = [t for t in form_cfg.get("shoot_types", []) if t] or ["Photos", "Video", "Something else"]
        chips = "".join(
            f'<span class="cp-chip"><input type="radio" name="shoot_type" id="t-{i}" value="{esc(t)}">'
            f'<label class="cat" for="t-{i}"><span class="sl" aria-hidden="true">/</span>{esc(t.lower())}</label></span>'
            for i, t in enumerate(types))
        budgets = '<option value="">Choose one</option>' + "".join(
            f'<option>{esc(b)}</option>' for b in form_cfg.get("budgets", []) if b)
        note = str(form_cfg.get("booking_note") or "").strip()
        note_html = (f'<p class="cp-note"><span class="sl" aria-hidden="true">/</span>{esc(note)}</p>'
                     if note else "")
        direct = []
        if email:
            direct.append('<h2 class="cp-direct-title">Prefer email?</h2>'
                          f'<a class="cp-direct-email" href="mailto:{esc(email)}">{esc(email)}</a>')
        elif links:
            direct.append('<h2 class="cp-direct-title">Other ways to reach me</h2>')
        if links_html:
            direct.append(links_html)
        faq = [f for f in config.get("faq", []) if f.get("q") and f.get("a")]
        faq_html = "".join(
            f'<details class="cp-q"><summary><span>{esc(f["q"])}</span>'
            f'<span class="cp-plus" aria-hidden="true"></span></summary>'
            f'<div class="cp-a"><p>{esc(f["a"])}</p></div></details>' for f in faq)
        contact_page = render((SRC / "contact.html").read_text(encoding="utf-8"), {
            "title": esc(name),
            "name": esc(name),
            "tagline": esc(config.get("tagline", "")),
            "mark_svg": mark_svg,
            "theme_toggle": THEME_TOGGLE,
            "og_tags": og_tags_for("../"),
            "canonical": (f'<link rel="canonical" href="{esc(site_url)}/contact/">' if site_url else ""),
            "reply_time": esc(form_cfg.get("reply_time") or "soon"),
            "booking_note_html": note_html,
            "web3forms_key": esc(web3forms_key),
            "email": esc(email),
            "shoot_types_html": chips,
            "budgets_html": budgets,
            "direct_html": "\n".join(direct),
            "faq_html": faq_html,
            "faq_hidden": "" if faq else " hidden",
            "year": str(date.today().year),
            "version": version.hexdigest()[:8],
        })
        (DIST / "contact").mkdir(exist_ok=True)
        (DIST / "contact" / "index.html").write_text(contact_page, encoding="utf-8")

    # Service pages: one crawlable page per service, e.g. /food-photography/.
    area_line = ("Based in " + city + ", " + region + ". Shooting across " + ", ".join(areas[1:4])
                 + " and the rest of the Lower Mainland.") if city and len(areas) > 3 else "Shooting across the Lower Mainland."
    for pg in pages:
        figs = []
        for ref in pg.get("photos", []):
            photo = by_path.get(ref.lower())
            if photo is None:
                warn(f"page {pg['slug']}: '{ref}' wasn't found under photos/")
                continue
            figs.append(f'<figure><a href="../{esc(photo["f"])}"><img src="../{esc(photo["g"])}" '
                        f'width="{photo["w"]}" height="{photo["h"]}" loading="lazy" decoding="async" '
                        f'alt="{esc(photo["alt"])}"></a></figure>')
        photos_html = (f'<div class="sv-photos{" one" if len(figs) == 1 else ""}">{"".join(figs)}</div>'
                       if figs else "")
        story = next((r for r in data_rolls if r["id"] == pg.get("story")), None)
        story_btn = (f'<a class="p-btn ghost" href="../work/{esc(work_slug(story))}/">See the {esc(story["client"] or story["title"])} shoot</a>'
                      if story else "")
        faq = [f for f in pg.get("faq", []) if f.get("q") and f.get("a")]
        faq_html = "".join(
            f'<details class="cp-q"><summary><span>{esc(f["q"])}</span>'
            f'<span class="cp-plus" aria-hidden="true"></span></summary>'
            f'<div class="cp-a"><p>{esc(f["a"])}</p></div></details>' for f in faq)
        url = f"{site_url}/{pg['slug']}/"
        service_ld = {
            "@context": "https://schema.org", "@type": "Service",
            "name": pg.get("nav") or pg["h1"], "serviceType": pg.get("nav") or pg["h1"],
            "description": pg.get("description", ""), "url": url,
            "provider": {"@id": (site_url or "") + "/#business", "@type": "ProfessionalService", "name": name},
        }
        if areas:
            service_ld["areaServed"] = [{"@type": "City", "name": a} for a in areas]
        crumbs = {"@context": "https://schema.org", "@type": "BreadcrumbList", "itemListElement": [
            {"@type": "ListItem", "position": 1, "name": "Home", "item": f"{site_url}/"},
            {"@type": "ListItem", "position": 2, "name": pg.get("nav") or pg["h1"], "item": url}]}
        others = "".join(f'<li><a href="../{esc(o["slug"])}/">{esc(o.get("nav") or o["h1"])}</a></li>'
                         for o in pages if o is not pg)
        html_out = render((SRC / "service.html").read_text(encoding="utf-8"), {
            "page_title": esc(pg.get("title") or pg["h1"]),
            "page_description": esc(pg.get("description", "")),
            "name": esc(name),
            "nav_label": esc(pg.get("nav") or pg["h1"]),
            "h1": esc(pg["h1"]),
            "intro_html": "\n".join(f"<p>{esc(p)}</p>" for p in pg.get("intro", [])),
            "area_line": esc(area_line),
            "photos_html": photos_html,
            "bullets_html": "".join(f"<li>{esc(b)}</li>" for b in pg.get("bullets", [])),
            "story_link": story_btn,
            "faq_html": faq_html,
            "faq_hidden": "" if faq else " hidden",
            "other_links": others,
            "mark_svg": mark_svg,
            "theme_toggle": THEME_TOGGLE,
            "og_tags": og_tags_for("../"),
            "canonical": (f'<link rel="canonical" href="{esc(url)}">\n<meta property="og:url" content="{esc(url)}">'
                          if site_url else ""),
            "jsonld": jsonld(service_ld) + "\n" + jsonld(crumbs),
            "year": str(date.today().year),
            "version": version.hexdigest()[:8],
        })
        (DIST / pg["slug"]).mkdir(exist_ok=True)
        (DIST / pg["slug"] / "index.html").write_text(html_out, encoding="utf-8")

    # Client work: one crawlable page per story, e.g. /work/alibaba-fade-trends/.
    for r in data_rolls:
        slug = work_slug(r)
        url = f"{site_url}/work/{slug}/"
        who = r["client"] or r["title"]
        place = r["place"]
        page_title = f"{who} photo shoot" + (f" {'at' if place.startswith('The ') else 'in'} {place}" if place else "") + f" | {name}"
        desc = (r["story"][0] if r["story"] else f"Photos for {who}.")
        if len(desc) > 155:
            desc = desc[:152].rsplit(" ", 1)[0] + "..."
        figs = "".join(
            f'<figure><a href="../../{esc(p["f"])}"><img src="../../{esc(p["g"])}" width="{p["w"]}" height="{p["h"]}" '
            f'loading="lazy" decoding="async" alt="{esc(p["alt"])}"></a></figure>' for p in r["photos"])
        facts = []
        if r["client"]:
            link = r.get("link")
            facts.append(f'<li>Client: <a href="{esc(link)}" rel="noopener">{esc(r["client"])}</a></li>' if link
                         else f"<li>Client: {esc(r['client'])}</li>")
        if place:
            facts.append(f"<li>Location: {esc(place)}</li>")
        if r.get("date"):
            facts.append(f"<li>Date: {esc(r['date'])}</li>")
        if r.get("delivered"):
            facts.append(f"<li>Delivered: {esc(r['delivered'])}</li>")
        if r.get("shot"):
            facts.append(f"<li>Shot on: {esc(', '.join(r['shot']))}</li>")
        work_ld = {"@context": "https://schema.org", "@type": "CreativeWork", "name": page_title.split(" | ")[0],
                   "url": url, "description": desc, "creator": {"@id": (site_url or "") + "/#business"},
                   "image": [f"{site_url}/{p['f']}" for p in r["photos"][:6]]}
        if r["client"]:
            work_ld["about"] = {"@type": "LocalBusiness", "name": r["client"]}
            if r.get("link"):
                work_ld["about"]["sameAs"] = r["link"]
        if place:
            work_ld["locationCreated"] = {"@type": "Place", "name": place}
        crumbs = {"@context": "https://schema.org", "@type": "BreadcrumbList", "itemListElement": [
            {"@type": "ListItem", "position": 1, "name": "Home", "item": f"{site_url}/"},
            {"@type": "ListItem", "position": 2, "name": r["title"], "item": url}]}
        html_out = render((SRC / "work.html").read_text(encoding="utf-8"), {
            "page_title": esc(page_title), "page_description": esc(desc), "name": esc(name),
            "nav_label": esc(r["title"]), "h1": esc(r["title"]),
            "intro_html": f'<div class="sv-story">{"".join(f"<p>{esc(p)}</p>" for p in r["story"])}</div>',
            "meta_line": esc(" · ".join(x for x in (who, place, r.get("date", "")) if x)),
            "photos_html": f'<div class="sv-photos{" one" if len(r["photos"]) == 1 else ""}">{figs}</div>',
            "bullets_html": "".join(facts),
            "story_link": f'<a class="p-btn ghost" href="../../#/{esc(r["id"])}">Open in the gallery</a>',
            "other_links": "".join(f'<li><a href="../../{esc(o["slug"])}/">{esc(o.get("nav") or o["h1"])}</a></li>' for o in pages),
            "mark_svg": mark_svg, "theme_toggle": THEME_TOGGLE, "og_tags": og_tags_for("../../"),
            "canonical": (f'<link rel="canonical" href="{esc(url)}">\n<meta property="og:url" content="{esc(url)}">' if site_url else ""),
            "jsonld": jsonld(work_ld) + "\n" + jsonld(crumbs),
            "year": str(date.today().year), "version": version.hexdigest()[:8],
        })
        (DIST / "work" / slug).mkdir(parents=True, exist_ok=True)
        if r["page"]:
            chapters, where = layouts[r["id"]]
            html_out = feature_page(r, chapters, where, file_of, {
                "page_title": esc(page_title), "page_description": esc(desc), "name": esc(name),
                "motion": "on" if config.get("motion", True) else "off",
                "mark_svg": mark_svg, "theme_toggle": THEME_TOGGLE,
                "canonical": (f'<link rel="canonical" href="{esc(url)}">\n<meta property="og:url" content="{esc(url)}">' if site_url else ""),
                "jsonld": jsonld(work_ld) + "\n" + jsonld(crumbs),
                "year": str(date.today().year), "version": version.hexdigest()[:8],
            }, site_url, next((o for o in data_rolls if o is not r), None))
        (DIST / "work" / slug / "index.html").write_text(html_out, encoding="utf-8")

    # Sitemap and robots.txt so Google finds every page.
    if site_url:
        today = date.today().isoformat()
        def page_imgs(refs):
            return [f"{site_url}/{p['f']}" for p in refs]
        home_imgs = page_imgs([p for c in data_categories for p in c["photos"]])
        entries = [(f"{site_url}/", home_imgs)]
        for pg in pages:
            refs = [by_path[r.lower()] for r in pg.get("photos", []) if r.lower() in by_path]
            entries.append((f"{site_url}/{pg['slug']}/", page_imgs(refs)))
        for r in data_rolls:
            entries.append((f"{site_url}/work/{work_slug(r)}/", page_imgs(r["photos"])))
        if has_contact_page:
            entries.append((f"{site_url}/contact/", []))
        (DIST / "sitemap.xml").write_text(
            '<?xml version="1.0" encoding="UTF-8"?>\n'
            '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9" '
            'xmlns:image="http://www.google.com/schemas/sitemap-image/1.1">\n'
            + "".join(f"  <url><loc>{esc(u)}</loc><lastmod>{today}</lastmod>"
                      + "".join(f"<image:image><image:loc>{esc(i)}</image:loc></image:image>" for i in imgs)
                      + "</url>\n" for u, imgs in entries)
            + "</urlset>\n", encoding="utf-8")
        (DIST / "robots.txt").write_text(f"User-agent: *\nAllow: /\n\nSitemap: {site_url}/sitemap.xml\n",
                                         encoding="utf-8")
    else:
        warn("site_url is empty in site.json, so no sitemap.xml or robots.txt was made")

    counts = ", ".join(f"{c['label']} {len(c['photos'])}" for c in data_categories)
    print(f"Built dist/ with {sum(len(c['photos']) for c in data_categories)} photo(s): {counts}"
          + (f", {len(data_rolls)} stor{'y' if len(data_rolls) == 1 else 'ies'}" if data_rolls else "")
          + (f", {len(videos)} video(s)" if videos else ""))
    if not any(c["photos"] for c in data_categories):
        warn("no photos found yet. Add some to the photos/ folders.")


def _safe_process(job):
    try:
        return process_photo(job)
    except Exception as exc:  # report the file and keep building the rest
        return f"{type(exc).__name__}: {exc}"


def serve():
    import functools
    import http.server
    handler = functools.partial(http.server.SimpleHTTPRequestHandler, directory=str(DIST))
    with http.server.ThreadingHTTPServer(("127.0.0.1", 8000), handler) as server:
        print("Preview at http://localhost:8000  (Ctrl+C to stop)")
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass


if __name__ == "__main__":
    build()
    if "--serve" in sys.argv:
        serve()
