#!/usr/bin/env python3
"""
fandom2zim - Download a Fandom wiki and package it as a ZIM file for Kiwix.

Instead of spidering links (which loops forever on Fandom), this uses the
MediaWiki API to enumerate every content page, then fetches and cleans each
one. No recursive link following = no infinite loops.

Requirements:
    pip install requests beautifulsoup4 libzim --break-system-packages

Usage:
    python3 fandom2zim.py https://deadspace.fandom.com
    python3 fandom2zim.py https://hollowknight.fandom.com --workers 4
    python3 fandom2zim.py https://deadspace.fandom.com --resume  # pick up where you left off
"""

__version__ = "1.2.1"  # Windows compatibility: encoding + filename sanitization

import argparse
import hashlib
import json
import mimetypes
import os
import re
import sys
import threading
import time
import urllib.parse
from pathlib import Path
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import date

import requests
from bs4 import BeautifulSoup

# ---------------------------------------------------------------------------
# ZIM writing - try libzim, fall back to directory output + zimwriterfs
# ---------------------------------------------------------------------------
try:
    from libzim.writer import Creator, Item, StringProvider, FileProvider, Hint

    HAS_LIBZIM = True
except ImportError:
    HAS_LIBZIM = False


# ========================== Configuration ==================================

# Map common 2-letter ISO 639-1 codes to 3-letter ISO 639-3 for libzim
LANG_MAP = {
    "en": "eng", "es": "spa", "fr": "fra", "de": "deu", "it": "ita",
    "pt": "por", "ru": "rus", "ja": "jpn", "zh": "zho", "ko": "kor",
    "nl": "nld", "pl": "pol", "sv": "swe", "ar": "ara", "hi": "hin",
    "tr": "tur", "th": "tha", "vi": "vie", "uk": "ukr", "cs": "ces",
    "fi": "fin", "da": "dan", "no": "nor", "hu": "hun", "ro": "ron",
    "id": "ind", "ms": "msa", "he": "heb", "el": "ell", "bg": "bul",
    "ca": "cat", "hr": "hrv", "sk": "slk", "sl": "slv", "sr": "srp",
}

# Fandom page elements to strip (ads, nav, tracking, edit buttons, etc.)
STRIP_SELECTORS = [
    ".global-navigation",
    ".fandom-community-header",
    ".wiki-page-header .page-header__contribution",
    ".page__right-rail",
    ".notifications-placeholder",
    ".fandom-sticky-header",
    "#WikiaBar",
    ".wds-global-footer",
    ".page-side-tool",
    ".mcf-wrapper",
    ".top-ads-container",
    ".bottom-ads-container",
    ".ad-slot-placeholder",
    ".gpt-ad",
    "[id^='google_ads']",
    ".fandom-toolbar",
    ".wiki-notifications",
    ".ve-init-mw-desktopArticleTarget-uneditableContent",
    "noscript",
    "script",
    ".mw-editsection",
    ".reference-edit",
    ".skin-fandomdesktop-search",
    ".unified-search__form",
    "#mixed-content-footer",
    ".mcf-wrapper",
    ".page-footer",
    ".top-ads-container",
]

MINIMAL_CSS = """
:root {
    --bg: #1a1a2e;
    --fg: #e0e0e0;
    --accent: #4fc3f7;
    --border: #333;
    --card-bg: #16213e;
    --code-bg: #0f3460;
}
* { box-sizing: border-box; }
body {
    font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif;
    background: var(--bg); color: var(--fg);
    max-width: 960px; margin: 0 auto; padding: 1rem 2rem;
    line-height: 1.6;
}
a { color: var(--accent); text-decoration: none; }
a:hover { text-decoration: underline; }
h1, h2, h3, h4 { color: #fff; border-bottom: 1px solid var(--border); padding-bottom: .3em; }
img { max-width: 100%; height: auto; border-radius: 4px; }
table { border-collapse: collapse; width: 100%; margin: 1em 0; }
th, td { border: 1px solid var(--border); padding: .5em; text-align: left; }
th { background: var(--card-bg); }
pre, code { background: var(--code-bg); padding: .2em .4em; border-radius: 3px; font-size: .9em; }
pre { padding: 1em; overflow-x: auto; }
.infobox, .portable-infobox {
    background: var(--card-bg); border: 1px solid var(--border);
    border-radius: 8px; padding: 1em; margin: 0 0 1em 1em;
    float: right; max-width: 320px;
}
.infobox img, .portable-infobox img { width: 100%; }
.toc { background: var(--card-bg); border: 1px solid var(--border); border-radius: 8px; padding: 1em; margin: 1em 0; }
.gallery { display: flex; flex-wrap: wrap; gap: .5em; }
.gallery img { max-height: 200px; object-fit: cover; }
.navbox { background: var(--card-bg); border: 1px solid var(--border); border-radius: 4px; margin: 1em 0; padding: .5em; font-size: .85em; }
blockquote { border-left: 3px solid var(--accent); margin: 1em 0; padding: .5em 1em; background: var(--card-bg); }
"""


# ========================== MediaWiki API ==================================

class RateLimiter:
    """Thread-safe token-bucket rate limiter."""

    def __init__(self, rate: float, burst: int = 1):
        self._lock = threading.Lock()
        self._delay = rate  # min seconds between requests
        self._tokens = burst
        self._max = burst
        self._last = time.monotonic()

    def acquire(self):
        with self._lock:
            now = time.monotonic()
            elapsed = now - self._last
            self._tokens = min(self._max, self._tokens + elapsed / self._delay)
            if self._tokens < 1.0:
                wait = (1.0 - self._tokens) * self._delay
                time.sleep(wait)
                self._tokens = 0.0
                self._last = time.monotonic()
            else:
                self._tokens -= 1.0
                self._last = now


class WikiClient:
    """Talks to a Fandom wiki's MediaWiki API.

    Each thread gets its own requests.Session (connection pool) via
    thread-local storage, but all threads share one RateLimiter so the
    aggregate request rate stays polite.
    """

    def __init__(self, base_url: str, rate_limit: float = 0.25, workers: int = 1):
        self.base_url = base_url.rstrip("/")
        self.api_url = f"{self.base_url}/api.php"
        self.user_agent = (
            "fandom2zim/1.0 (Kiwix offline archiver; +https://github.com/fandom2zim)"
        )
        # Allow burst up to worker count so threads aren't all waiting on each other,
        # but cap sustained rate at ~(workers * 2)/sec to stay reasonable.
        self._limiter = RateLimiter(rate_limit / workers, burst=workers)
        self._local = threading.local()

    @property
    def session(self) -> requests.Session:
        """Per-thread requests session (each gets its own connection pool)."""
        s = getattr(self._local, "session", None)
        if s is None:
            s = requests.Session()
            s.headers["User-Agent"] = self.user_agent
            self._local.session = s
        return s

    def get(self, url: str, **kwargs) -> requests.Response:
        self._limiter.acquire()
        for attempt in range(3):
            try:
                r = self.session.get(url, timeout=30, **kwargs)
                r.raise_for_status()
                return r
            except (requests.RequestException, requests.HTTPError) as e:
                if attempt == 2:
                    raise
                wait = 2 ** (attempt + 1)
                time.sleep(wait)

    def api(self, **params) -> dict:
        params.setdefault("format", "json")
        r = self.get(self.api_url, params=params)
        return r.json()

    def get_site_info(self) -> dict:
        data = self.api(action="query", meta="siteinfo", siprop="general")
        return data["query"]["general"]

    def get_all_pages(self, namespace: int = 0) -> list[str]:
        """Enumerate ALL pages in a namespace via the API. No spidering."""
        pages = []
        params = {
            "action": "query",
            "list": "allpages",
            "aplimit": "500",
            "apnamespace": str(namespace),
        }
        while True:
            data = self.api(**params)
            batch = data["query"]["allpages"]
            pages.extend(p["title"] for p in batch)
            if "continue" in data:
                params["apcontinue"] = data["continue"]["apcontinue"]
                print(f"  ... enumerated {len(pages)} pages so far", end="\r")
            else:
                break
        print(f"  ✓ Found {len(pages)} pages in namespace {namespace}        ")
        return pages

    def get_page_html(self, title: str) -> str | None:
        """Fetch the rendered HTML of a single page via the parse API."""
        try:
            data = self.api(action="parse", page=title, prop="text")
            return data["parse"]["text"]["*"]
        except (KeyError, requests.HTTPError):
            return None

    def get_all_images(self) -> list[dict]:
        """Enumerate all images/files on the wiki."""
        images = []
        params = {
            "action": "query",
            "list": "allimages",
            "ailimit": "500",
            "aiprop": "url|mime|size",
        }
        while True:
            data = self.api(**params)
            batch = data["query"]["allimages"]
            images.extend(batch)
            if "continue" in data:
                params["aicontinue"] = data["continue"]["aicontinue"]
            else:
                break
        return images


# ========================== HTML Cleaning ==================================

def clean_html(raw_html: str, title: str, wiki_name: str, base_url: str) -> str:
    """Strip Fandom cruft, rewrite links, wrap in a clean page shell."""
    soup = BeautifulSoup(raw_html, "html.parser")

    # Remove unwanted elements
    for selector in STRIP_SELECTORS:
        for el in soup.select(selector):
            el.decompose()

    # Rewrite internal wiki links to relative ZIM paths
    for a_tag in soup.find_all("a", href=True):
        href = a_tag["href"]
        if href.startswith("/wiki/"):
            page_name = href[6:]  # strip /wiki/
            # Decode and re-encode consistently
            page_name = urllib.parse.unquote(page_name)
            a_tag["href"] = page_to_path(page_name)
        elif href.startswith(base_url + "/wiki/"):
            page_name = href[len(base_url) + 6:]
            page_name = urllib.parse.unquote(page_name)
            a_tag["href"] = page_to_path(page_name)

    # Rewrite image sources to local paths
    for img in soup.find_all("img"):
        # Try src first, fall back to data-src if src is a placeholder
        local = None
        for attr in ["src", "data-src"]:
            url = img.get(attr, "")
            if url:
                local = image_url_to_path(url)
                if local:
                    break
        if local:
            img["src"] = local
            # Remove lazy-load attributes
            for attr in ["data-src", "data-srcset", "srcset"]:
                if attr in img.attrs:
                    del img.attrs[attr]

    # Remove empty divs and spans that Fandom leaves behind
    for tag in soup.find_all(["div", "span"]):
        if not tag.get_text(strip=True) and not tag.find(["img", "video", "table"]):
            tag.decompose()

    article_html = str(soup)

    return f"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<title>{title} — {wiki_name}</title>
<style>{MINIMAL_CSS}</style>
</head>
<body>
<nav><a href="index.html">← {wiki_name}</a></nav>
<h1>{title}</h1>
{article_html}
</body>
</html>"""


def page_to_path(title: str) -> str:
    """Convert a wiki page title to a ZIM-safe relative path.

    Subpage slashes (e.g. 'Chapter 1/Walkthrough') are replaced so the
    output stays flat — no subdirectories to create.
    """
    safe = title.replace(" ", "_")
    # Flatten subpage separators and filesystem-unsafe chars
    safe = re.sub(r'[<>:"|?*/\\]', "_", safe)
    return f"{safe}.html"


def page_to_zim_path(title: str) -> str:
    """Full ZIM path for a page."""
    return page_to_path(title)


def _sanitize_filename(name: str) -> str:
    """Remove characters that are illegal in Windows filenames."""
    return re.sub(r'[<>:"|?*\\]', "_", name)


def image_url_to_path(url: str) -> str | None:
    """Convert a Fandom CDN image URL to a local path."""
    # Fandom images: https://static.wikia.nocookie.net/deadspace/images/...
    # or /images/... relative
    parsed = urllib.parse.urlparse(url)
    path = parsed.path

    # Extract filename from various Fandom image URL patterns
    # Pattern: /images/X/XX/Filename.ext or similar
    match = re.search(r"/images/[a-f0-9]/[a-f0-9]{2}/([^/]+)", path)
    if match:
        filename = urllib.parse.unquote(match.group(1))
        # Strip revision parameters
        filename = filename.split("/revision")[0]
        return f"images/{_sanitize_filename(filename)}"

    # Try just getting the last path segment for other patterns
    if any(ext in path.lower() for ext in [".png", ".jpg", ".jpeg", ".gif", ".svg", ".webp"]):
        filename = path.split("/")[-1].split("?")[0]
        filename = urllib.parse.unquote(filename)
        if filename:
            return f"images/{_sanitize_filename(filename)}"

    return None


def image_url_to_original(url: str) -> str:
    """Get the original (non-thumbnail) image URL."""
    # Remove /revision/latest/scale-to-width-down/XXX patterns
    url = re.sub(r"/revision/latest/scale-to-width-down/\d+", "/revision/latest", url)
    # Remove /scale-to-width-down/XXX
    url = re.sub(r"/scale-to-width-down/\d+", "", url)
    # Remove thumbnail cb parameters but keep the base
    url = re.sub(r"\?cb=\d+$", "", url)
    return url


# ========================== Image Downloading ==============================

def collect_image_urls(html: str, base_url: str) -> set[str]:
    """Extract all image URLs from article HTML."""
    urls = set()
    soup = BeautifulSoup(html, "html.parser")
    for img in soup.find_all("img"):
        for attr in ["src", "data-src"]:
            url = img.get(attr, "")
            if not url:
                continue
            if url.startswith("//"):
                url = "https:" + url
            elif url.startswith("/"):
                url = base_url + url
            if "static.wikia.nocookie.net" in url or "/images/" in url:
                urls.add(url)
    return urls


def download_image(client: WikiClient, url: str, output_dir: Path) -> bool:
    """Download a single image to the output directory."""
    local_path_str = image_url_to_path(url)
    if not local_path_str:
        return False

    dest = output_dir / local_path_str
    if dest.exists():
        return True

    dest.parent.mkdir(parents=True, exist_ok=True)

    try:
        orig_url = image_url_to_original(url)
        r = client.get(orig_url)
        dest.write_bytes(r.content)
        return True
    except Exception as e:
        print(f"  ⚠ Failed to download image: {url} ({e})")
        return False


# ========================== Progress / Resume ==============================

class ProgressTracker:
    """Thread-safe tracker for which pages have been downloaded (resume support)."""

    def __init__(self, state_file: Path):
        self.state_file = state_file
        self._lock = threading.Lock()
        self.completed: set[str] = set()
        if state_file.exists():
            self.completed = set(
                state_file.read_text(encoding="utf-8").splitlines()
            )

    def mark_done(self, title: str):
        with self._lock:
            self.completed.add(title)
            with open(self.state_file, "a", encoding="utf-8") as f:
                f.write(title + "\n")

    def is_done(self, title: str) -> bool:
        return title in self.completed


# ========================== Main Page Generator ============================

def generate_index_page(pages: list[str], wiki_name: str) -> str:
    """Generate a main index page listing all articles."""
    # Group by first letter
    groups: dict[str, list[str]] = {}
    for title in sorted(pages, key=str.casefold):
        letter = title[0].upper() if title else "#"
        if not letter.isalpha():
            letter = "#"
        groups.setdefault(letter, []).append(title)

    toc = " · ".join(
        f'<a href="#{letter}">{letter}</a>' for letter in sorted(groups.keys())
    )

    sections = []
    for letter in sorted(groups.keys()):
        items = "\n".join(
            f'<li><a href="{page_to_path(t)}">{t}</a></li>'
            for t in groups[letter]
        )
        sections.append(f'<h2 id="{letter}">{letter}</h2>\n<ul>{items}</ul>')

    return f"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<title>{wiki_name} — Offline Archive</title>
<style>{MINIMAL_CSS}</style>
</head>
<body>
<h1>{wiki_name}</h1>
<p>Offline archive — {len(pages)} articles. Generated {date.today().isoformat()}.</p>
<nav class="toc">{toc}</nav>
{"".join(sections)}
</body>
</html>"""


# ========================== ZIM Builder ====================================

if HAS_LIBZIM:

    class HtmlItem(Item):
        def __init__(self, path: str, title: str, content: str, is_front: bool = True):
            super().__init__()
            self._path = path
            self._title = title
            self._content = content
            self._is_front = is_front

        def get_path(self) -> str:
            return self._path

        def get_title(self) -> str:
            return self._title

        def get_mimetype(self) -> str:
            return "text/html"

        def get_contentprovider(self):
            return StringProvider(self._content)

        def get_hints(self) -> dict:
            return {Hint.FRONT_ARTICLE: self._is_front}

    class CssItem(Item):
        def __init__(self, path: str, content: str):
            super().__init__()
            self._path = path
            self._content = content

        def get_path(self) -> str:
            return self._path

        def get_title(self) -> str:
            return ""

        def get_mimetype(self) -> str:
            return "text/css"

        def get_contentprovider(self):
            return StringProvider(self._content)

        def get_hints(self) -> dict:
            return {Hint.FRONT_ARTICLE: False}

    class ImageItem(Item):
        def __init__(self, path: str, filepath: Path):
            super().__init__()
            self._path = path
            self._filepath = filepath
            mime, _ = mimetypes.guess_type(str(filepath))
            self._mime = mime or "application/octet-stream"

        def get_path(self) -> str:
            return self._path

        def get_title(self) -> str:
            return ""

        def get_mimetype(self) -> str:
            return self._mime

        def get_contentprovider(self):
            return FileProvider(str(self._filepath))

        def get_hints(self) -> dict:
            return {Hint.FRONT_ARTICLE: False}


def _get_favicon(build_dir: Path, wiki_name: str) -> bytes:
    """Get a 48x48 PNG favicon for the ZIM. Looks for one saved during download,
    falls back to a generated default."""
    favicon_path = build_dir / "favicon.png"
    if favicon_path.exists():
        data = favicon_path.read_bytes()
        if len(data) > 0:
            return data

    # Generate a simple 48x48 blue book icon
    import struct, zlib
    width, height = 48, 48
    pixels = []
    for y in range(height):
        row = []
        for x in range(width):
            r, g, b, a = 0, 0, 0, 0
            if 10 <= x <= 37 and 8 <= y <= 39:
                r, g, b, a = 79, 195, 247, 255
            if 23 <= x <= 25 and 6 <= y <= 41:
                r, g, b, a = 255, 255, 255, 255
            if 12 <= x <= 21 and y in (14, 18, 22, 26, 30):
                r, g, b, a = 26, 26, 46, 255
            if 27 <= x <= 35 and y in (14, 18, 22, 26, 30):
                r, g, b, a = 26, 26, 46, 255
            row.extend([r, g, b, a])
        pixels.append(bytes(row))

    def _chunk(ctype, data):
        c = ctype + data
        return struct.pack('>I', len(data)) + c + struct.pack('>I', zlib.crc32(c) & 0xffffffff)

    raw = b''
    for row in pixels:
        raw += b'\x00' + row
    return (b'\x89PNG\r\n\x1a\n' +
            _chunk(b'IHDR', struct.pack('>IIBBBBB', width, height, 8, 6, 0, 0, 0)) +
            _chunk(b'IDAT', zlib.compress(raw)) +
            _chunk(b'IEND', b''))


def build_zim_libzim(
    output_path: Path,
    wiki_name: str,
    build_dir: Path,
    images_dir: Path,
    index_html: str,
    language: str = "eng",
    description: str = "",
):
    """Build ZIM directly with libzim."""
    print(f"\n📦 Building ZIM: {output_path}")

    with Creator(str(output_path)).config_indexing(True, language) as creator:
        creator.set_mainpath("index.html")

        # --- ZIM metadata (what Kiwix reads for library display) ---
        creator.add_metadata("Language", language)
        creator.add_metadata("Title", wiki_name)
        creator.add_metadata("Description", description or f"Offline copy of {wiki_name}")
        creator.add_metadata("Creator", wiki_name)
        creator.add_metadata("Publisher", "fandom2zim")
        creator.add_metadata("Date", date.today().isoformat())

        # --- Illustration (icon shown in Kiwix library) ---
        try:
            icon_png = _get_favicon(build_dir, wiki_name)
            creator.add_illustration(icon_png, 48)
            print("  ✓ Added illustration (48×48)")
        except Exception as e:
            print(f"  ⚠ Could not add illustration: {e}")

        # Add CSS
        creator.add_item(CssItem("-/style.css", MINIMAL_CSS))

        # Add index page
        creator.add_item(HtmlItem("index.html", wiki_name, index_html, is_front=True))

        # Add all article pages (HTML files in build_dir, excluding index.html)
        html_files = sorted(
            f for f in build_dir.glob("*.html") if f.name != "index.html"
        )
        for i, f in enumerate(html_files, 1):
            content = f.read_text(encoding="utf-8", errors="replace")
            path = f.name
            title = f.stem.replace("_", " ")
            creator.add_item(HtmlItem(path, title, content, is_front=True))
            if i % 100 == 0:
                print(f"  ... added {i}/{len(html_files)} pages", end="\r")

        print(f"  ✓ Added {len(html_files)} pages                ")

        # Add images (using FileProvider for proper binary handling)
        if images_dir.exists():
            img_files = [f for f in images_dir.iterdir() if f.is_file()]
            for i, f in enumerate(img_files, 1):
                try:
                    creator.add_item(ImageItem(f"images/{f.name}", f))
                except Exception as e:
                    print(f"  ⚠ Skipped image {f.name}: {e}")
                if i % 100 == 0:
                    print(f"  ... added {i}/{len(img_files)} images", end="\r")
            print(f"  ✓ Added {len(img_files)} images                ")

    size_mb = output_path.stat().st_size / (1024 * 1024)
    print(f"  ✓ ZIM complete: {output_path} ({size_mb:.1f} MB)")


def build_zim_zimwriterfs(
    output_path: Path,
    wiki_name: str,
    build_dir: Path,
    language: str = "eng",
):
    """Build ZIM using zimwriterfs command-line tool."""
    import subprocess

    print(f"\n📦 Building ZIM with zimwriterfs: {output_path}")
    cmd = [
        "zimwriterfs",
        "--welcome", "index.html",
        "--language", language,
        "--title", wiki_name,
        "--description", f"Offline archive of {wiki_name}",
        "--name", wiki_name.lower().replace(" ", "_"),
        "--publisher", "fandom2zim",
        "--creator", wiki_name,
        str(build_dir),
        str(output_path),
    ]
    print(f"  Running: {' '.join(cmd)}")
    result = subprocess.run(cmd, capture_output=True, text=True)
    if result.returncode != 0:
        print(f"  ✗ zimwriterfs failed:\n{result.stderr}")
        sys.exit(1)
    size_mb = output_path.stat().st_size / (1024 * 1024)
    print(f"  ✓ ZIM complete: {output_path} ({size_mb:.1f} MB)")


# ========================== Main Pipeline ==================================

def parse_fandom_url(url: str) -> tuple[str, str]:
    """Extract base URL and wiki name from a Fandom URL."""
    url = url.rstrip("/")
    # Remove /wiki/... suffix if present
    url = re.sub(r"/wiki/.*$", "", url)
    parsed = urllib.parse.urlparse(url)
    # Wiki name from subdomain: deadspace.fandom.com -> Dead Space Wiki
    subdomain = parsed.hostname.split(".")[0] if parsed.hostname else "wiki"
    return url, subdomain


def run(args):
    base_url, wiki_slug = parse_fandom_url(args.url)
    print(f"fandom2zim v{__version__}")
    print(f"🌐 Wiki: {base_url}")

    client = WikiClient(base_url, rate_limit=args.delay, workers=args.workers)

    # Get wiki metadata
    print("📋 Fetching site info...")
    site_info = client.get_site_info()
    wiki_name = site_info.get("sitename", wiki_slug.title() + " Wiki")
    language_2 = site_info.get("lang", "en")
    language = LANG_MAP.get(language_2, language_2)
    print(f"  Name: {wiki_name} | Language: {language}")

    # Set up output directories
    build_dir = Path(args.output_dir) / f"{wiki_slug}_build"
    pages_dir = build_dir / "pages"  # intermediate; pages go in build root for zimwriterfs
    images_dir = build_dir / "images"
    pages_dir.mkdir(parents=True, exist_ok=True)
    images_dir.mkdir(parents=True, exist_ok=True)
    (build_dir / "-").mkdir(exist_ok=True)

    # Write CSS
    (build_dir / "-" / "style.css").write_text(MINIMAL_CSS, encoding="utf-8")

    # Try to download the wiki's favicon for ZIM illustration
    favicon_path = build_dir / "favicon.png"
    if not favicon_path.exists():
        try:
            fav_url = f"{base_url}/Special:FilePath/Site-favicon.ico"
            resp = client.session.get(fav_url, timeout=10)
            if resp.status_code == 200 and len(resp.content) > 0:
                favicon_path.write_bytes(resp.content)
                print(f"  ✓ Downloaded wiki favicon")
        except Exception:
            pass  # Will use generated fallback

    # Resume tracker — only skip previously downloaded pages with --resume
    tracker = ProgressTracker(build_dir / ".progress")
    if not args.resume:
        # Clear progress so all pages are re-downloaded and re-cleaned
        tracker.completed.clear()
        progress_file = build_dir / ".progress"
        if progress_file.exists():
            progress_file.unlink()
    else:
        print(f"  Resuming — {len(tracker.completed)} pages already done")

    # Enumerate all content pages
    print("\n📝 Enumerating pages...")
    namespaces = [int(ns) for ns in args.namespaces.split(",")]
    all_pages = []
    for ns in namespaces:
        all_pages.extend(client.get_all_pages(namespace=ns))

    if args.limit:
        all_pages = all_pages[: args.limit]
        print(f"  (Limited to {args.limit} pages for testing)")

    # Download pages (parallel)
    remaining = [p for p in all_pages if not tracker.is_done(p)]
    workers = args.workers
    print(f"\n📥 Downloading {len(remaining)} pages ({len(all_pages) - len(remaining)} cached) with {workers} workers...")

    all_image_urls: set[str] = set()
    image_url_lock = threading.Lock()
    failed = []
    failed_lock = threading.Lock()
    done_count = [0]  # mutable counter for the closure
    count_lock = threading.Lock()

    def _download_page(title: str) -> None:
        """Worker function: fetch one page, clean it, save it."""
        raw_html = client.get_page_html(title)
        if raw_html is None:
            with failed_lock:
                failed.append(title)
            with count_lock:
                done_count[0] += 1
                n = done_count[0]
            print(f"  [{n}/{len(remaining)}] {title} ✗")
            return

        # Collect image URLs before cleaning
        page_images = collect_image_urls(raw_html, base_url)
        with image_url_lock:
            all_image_urls.update(page_images)

        # Clean and save
        clean = clean_html(raw_html, title, wiki_name, base_url)
        out_path = build_dir / page_to_path(title)
        out_path.write_text(clean, encoding="utf-8")

        tracker.mark_done(title)
        with count_lock:
            done_count[0] += 1
            n = done_count[0]
        if n % 25 == 0 or n == len(remaining):
            print(f"  ... {n}/{len(remaining)} pages done", end="\r")

    with ThreadPoolExecutor(max_workers=workers) as pool:
        futures = [pool.submit(_download_page, title) for title in remaining]
        # Wait for all to complete; exceptions are logged per-page
        for f in as_completed(futures):
            try:
                f.result()
            except Exception as e:
                print(f"  ⚠ Unexpected worker error: {e}")

    print(f"  ✓ {done_count[0]} pages downloaded                          ")

    # Diagnostic: verify HTML fix is active on first page
    sample_files = list(build_dir.glob("*.html"))
    if sample_files:
        sample = sample_files[0].read_text(encoding="utf-8", errors="replace")
        if "<style>" in sample:
            print("  ✓ CSS is inlined (fix active)")
        elif "style.css" in sample:
            print("  ⚠ WARNING: CSS still external — you may be running an old script!")
        if 'src="data:image' in sample:
            print("  ⚠ WARNING: Base64 image placeholders found — image rewriting may have failed!")
        elif 'src="images/' in sample:
            print("  ✓ Image paths rewritten to local")

    if failed:
        print(f"\n  ⚠ {len(failed)} pages failed: {', '.join(failed[:10])}")
        if len(failed) > 10:
            print(f"    ... and {len(failed) - 10} more")

    # Also collect images from already-cached pages if resuming
    if args.resume:
        print("\n🔍 Scanning cached pages for images...")
        for f in build_dir.glob("*.html"):
            html = f.read_text(encoding="utf-8", errors="replace")
            all_image_urls.update(collect_image_urls(html, base_url))

    # Download images (parallel)
    if not args.skip_images:
        image_urls = [
            u for u in all_image_urls
            if any(ext in u.lower() for ext in [".png", ".jpg", ".jpeg", ".gif", ".svg", ".webp"])
        ]
        print(f"\n🖼  Downloading {len(image_urls)} images with {workers} workers...")
        img_done = [0]
        img_ok = [0]

        def _download_one_image(url: str) -> None:
            ok = download_image(client, url, build_dir)
            with count_lock:
                img_done[0] += 1
                if ok:
                    img_ok[0] += 1
                if img_done[0] % 50 == 0 or img_done[0] == len(image_urls):
                    print(
                        f"  ... {img_done[0]}/{len(image_urls)} ({img_ok[0]} downloaded)",
                        end="\r",
                    )

        with ThreadPoolExecutor(max_workers=workers) as pool:
            futures = [pool.submit(_download_one_image, url) for url in image_urls]
            for f in as_completed(futures):
                try:
                    f.result()
                except Exception:
                    pass

        print(f"  ✓ Downloaded {img_ok[0]}/{len(image_urls)} images              ")

    # Generate index
    print("\n📄 Generating index page...")
    successful_pages = [p for p in all_pages if p not in failed]
    index_html = generate_index_page(successful_pages, wiki_name)
    (build_dir / "index.html").write_text(index_html, encoding="utf-8")

    # Also copy Main_Page to build root if it exists
    main_page = build_dir / "Main_Page.html"
    if not main_page.exists():
        # Create a redirect from Main_Page to index
        main_page.write_text(
            f'<!DOCTYPE html><html><head><meta http-equiv="refresh" content="0;url=index.html">'
            f"<title>{wiki_name}</title></head><body></body></html>",
            encoding="utf-8",
        )

    # Build ZIM
    output_zim = Path(args.output_dir) / f"{wiki_slug}.zim"

    if HAS_LIBZIM and not args.use_zimwriterfs:
        build_zim_libzim(output_zim, wiki_name, build_dir, images_dir, index_html, language)
    else:
        if not HAS_LIBZIM:
            print("\n⚠ libzim not installed — using zimwriterfs")
        build_zim_zimwriterfs(output_zim, wiki_name, build_dir, language)

    # Cleanup prompt
    if not args.keep_build:
        print(f"\n💡 Build directory kept at: {build_dir}")
        print(f"   Delete with: rm -rf '{build_dir}'")

    print(f"\n✅ Done! ZIM file: {output_zim}")
    print(f"   Drop it into your Kiwix library directory and it should show up.")


# ========================== Rebuild ========================================

def rebuild(args):
    """Rebuild ZIM from an existing build directory without re-downloading."""
    print(f"fandom2zim v{__version__} (rebuild mode)")

    base_url = args.url.rstrip("/")
    wiki_slug = base_url.split("//")[1].split(".")[0]
    build_dir = Path(args.output_dir) / f"{wiki_slug}_build"
    images_dir = build_dir / "images"

    if not build_dir.exists():
        print(f"❌ Build directory not found: {build_dir}")
        print(f"   Run without --rebuild first to download the wiki.")
        sys.exit(1)

    html_files = list(build_dir.glob("*.html"))
    if not html_files:
        print(f"❌ No HTML files found in {build_dir}")
        sys.exit(1)

    # Try to read wiki name from index.html title
    index_path = build_dir / "index.html"
    wiki_name = wiki_slug.replace("_", " ").title()
    if index_path.exists():
        index_content = index_path.read_text(encoding="utf-8", errors="replace")
        m = re.search(r"<title>(.+?)</title>", index_content)
        if m:
            wiki_name = m.group(1)
    else:
        # Generate a basic index
        pages = [f.stem for f in html_files if f.name != "index.html"]
        index_content = generate_index_page(pages, wiki_name)
        index_path.write_text(index_content, encoding="utf-8")

    index_html = index_path.read_text(encoding="utf-8", errors="replace")

    page_count = len([f for f in html_files if f.name != "index.html"])
    img_count = len(list(images_dir.iterdir())) if images_dir.exists() else 0
    print(f"📂 Build directory: {build_dir}")
    print(f"   {page_count} pages, {img_count} images")

    output_zim = Path(args.output_dir) / f"{wiki_slug}.zim"

    # Detect language from an article page
    language = "eng"
    for f in html_files:
        content = f.read_text(encoding="utf-8", errors="replace")
        m = re.search(r'lang="(\w+)"', content)
        if m:
            lang2 = m.group(1)
            language = LANG_MAP.get(lang2, lang2)
            break

    if HAS_LIBZIM and not args.use_zimwriterfs:
        build_zim_libzim(output_zim, wiki_name, build_dir, images_dir, index_html, language)
    else:
        if not HAS_LIBZIM:
            print("\n⚠ libzim not installed — using zimwriterfs")
        build_zim_zimwriterfs(output_zim, wiki_name, build_dir, language)

    print(f"\n✅ Done! Rebuilt ZIM: {output_zim}")


# ========================== CLI ============================================

def main():
    parser = argparse.ArgumentParser(
        description="Download a Fandom wiki and package it as a ZIM file for Kiwix.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog="""
Examples:
  %(prog)s https://deadspace.fandom.com
  %(prog)s https://hollowknight.fandom.com --workers 4
  %(prog)s https://deadspace.fandom.com --limit 50     # test with 50 pages
  %(prog)s https://deadspace.fandom.com --resume        # continue interrupted run
  %(prog)s https://deadspace.fandom.com --skip-images   # text only, much faster
        """,
    )
    parser.add_argument("url", help="Fandom wiki URL (e.g. https://deadspace.fandom.com)")
    parser.add_argument("-o", "--output-dir", default=".", help="Output directory (default: .)")
    parser.add_argument("-d", "--delay", type=float, default=0.25,
                        help="Delay between API requests in seconds (default: 0.25)")
    parser.add_argument("-n", "--namespaces", default="0",
                        help="Comma-separated namespace IDs to include (default: 0 = articles)")
    parser.add_argument("-l", "--limit", type=int, default=0,
                        help="Limit number of pages (0 = all, useful for testing)")
    parser.add_argument("--skip-images", action="store_true",
                        help="Skip downloading images (much faster)")
    parser.add_argument("--resume", action="store_true",
                        help="Resume a previously interrupted download")
    parser.add_argument("--keep-build", action="store_true",
                        help="Keep the intermediate build directory")
    parser.add_argument("--use-zimwriterfs", action="store_true",
                        help="Use zimwriterfs instead of libzim (must be installed)")
    parser.add_argument("-w", "--workers", type=int, default=4,
                        help="Number of parallel download threads (default: 4)")
    parser.add_argument("--rebuild", action="store_true",
                        help="Rebuild ZIM from existing build directory (no downloading)")

    args = parser.parse_args()

    if args.rebuild:
        rebuild(args)
    else:
        run(args)


if __name__ == "__main__":
    main()
