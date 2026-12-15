#!/usr/bin/env python3
"""
SiteZip API — Any URL → ZIP, NO LIMIT, bypass headers, streaming.
Works from website, APK, bot, cloned page, anywhere.
Supports ?url=, ?zip=, ?key=...&zip=..., double params, POST JSON.
"""

import os
import re
import time
from urllib.parse import urljoin, urlparse, unquote

from flask import Flask, request, jsonify, Response, stream_with_context
from flask_cors import CORS
import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry
from bs4 import BeautifulSoup
import zipstream

app = Flask(__name__)

# ---------- CORS: सब जगह से ----------
CORS(app, resources={r"/*": {"origins": "*"}},
     allow_headers=["*"], methods=["GET", "POST", "OPTIONS"])

# ---------- Config: NO LIMIT ----------
TIMEOUT = 60          # per request 60 सेकंड
MAX_ASSETS = 50000    # व्यावहारिक रूप से unlimited
CACHE_TTL = 600
SOURCE_CACHE = {}

# ---------- Bypass Headers (Cloudflare / anti-bot को धोखा) ----------
def build_headers(referer_url: str = None):
    h = {
        "User-Agent": (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
            "AppleWebKit/537.36 (KHTML, like Gecko) "
            "Chrome/124.0.0.0 Safari/537.36"
        ),
        "Accept": (
            "text/html,application/xhtml+xml,application/xml;q=0.9,"
            "image/avif,image/webp,image/apng,*/*;q=0.8,"
            "application/signed-exchange;v=b3;q=0.7"
        ),
        "Accept-Language": "en-US,en;q=0.9,hi;q=0.8",
        "Accept-Encoding": "gzip, deflate, br",
        "Cache-Control": "no-cache",
        "Pragma": "no-cache",
        "DNT": "1",
        "Upgrade-Insecure-Requests": "1",
        "Sec-Fetch-Dest": "document",
        "Sec-Fetch-Mode": "navigate",
        "Sec-Fetch-Site": "none",
        "Sec-Fetch-User": "?1",
        "sec-ch-ua": '"Chromium";v="124", "Google Chrome";v="124", "Not-A.Brand";v="99"',
        "sec-ch-ua-mobile": "?0",
        "sec-ch-ua-platform": '"Windows"',
        "Connection": "keep-alive",
    }
    if referer_url:
        p = urlparse(referer_url)
        h["Referer"] = f"{p.scheme}://{p.netloc}/"
        h["Origin"] = f"{p.scheme}://{p.netloc}"
    return h


session = requests.Session()
adapter = HTTPAdapter(
    pool_connections=100,
    pool_maxsize=100,
    max_retries=Retry(total=3, backoff_factor=0.4,
                      status_forcelist=[500, 502, 503, 504]),
)
session.mount("http://", adapter)
session.mount("https://", adapter)
session.headers.update(build_headers())


# ---------- Helpers ----------
def is_valid_url(url: str) -> bool:
    try:
        p = urlparse(url)
        return p.scheme in ("http", "https") and bool(p.netloc)
    except Exception:
        return False


def sanitize_filename(name: str) -> str:
    name = name.split("?")[0].split("#")[0]
    name = unquote(name)
    name = re.sub(r"[^A-Za-z0-9._/-]", "_", name)
    return name.strip("/") or "file"


def is_skippable(val: str) -> bool:
    if not val:
        return True
    v = val.strip().lower()
    return v.startswith(("data:", "javascript:", "#", "mailto:", "tel:", "blob:", "about:"))


def fetch_html(url: str):
    try:
        r = session.get(url, headers=build_headers(url), timeout=TIMEOUT, allow_redirects=True)
        r.raise_for_status()
        if r.encoding and r.encoding.lower() != "iso-8859-1":
            return r.text, None
        return r.content.decode("utf-8", errors="ignore"), None
    except requests.RequestException as e:
        return None, str(e)


def stream_asset(url: str, chunk_size=1024 * 256):
    """Generator: asset को chunk-by-chunk yield करता है (कोई limit नहीं)."""
    try:
        r = session.get(url, headers=build_headers(url), timeout=TIMEOUT, stream=True)
        r.raise_for_status()
        for chunk in r.iter_content(chunk_size=chunk_size):
            if chunk:
                yield chunk
    except requests.RequestException:
        return


def download_asset_full(url: str):
    """CSS के लिए पूरा content चाहिए (rewrite करने हेतु)."""
    try:
        r = session.get(url, headers=build_headers(url), timeout=TIMEOUT)
        r.raise_for_status()
        return r.content, None
    except requests.RequestException as e:
        return None, str(e)


def get_asset_path(url: str, base_domain: str, used_paths: set) -> str:
    p = urlparse(url)
    path = sanitize_filename(p.path.lstrip("/")) or "index"
    if p.netloc and p.netloc != base_domain:
        path = f"external/{sanitize_filename(p.netloc)}/{path}"
    if p.query:
        base, ext = os.path.splitext(path)
        qhash = str(abs(hash(p.query)) % 100000)
        path = f"{base}_{qhash}{ext}"
    if path in used_paths:
        base, ext = os.path.splitext(path)
        i = 1
        while f"{base}_{i}{ext}" in used_paths:
            i += 1
        path = f"{base}_{i}{ext}"
    used_paths.add(path)
    return path


def extract_css_urls(css: str):
    urls = re.findall(r'url\(\s*[\'"]?([^\'")]+)[\'"]?\s*\)', css)
    return [u.strip().strip('\'"') for u in urls
            if u.strip() and not u.strip().startswith(("data:", "#"))]


def rewrite_css(css: str, css_url: str, asset_map: dict) -> str:
    css_local = asset_map.get(css_url, "css/file.css")
    css_dir = os.path.dirname(css_local)

    def repl(match):
        raw = match.group(1).strip().strip('\'"')
        if raw.startswith(("data:", "#")):
            return match.group(0)
        full = urljoin(css_url, raw)
        local = asset_map.get(full)
        if local:
            rel = os.path.relpath(local, css_dir) if css_dir else local
            return f"url({rel.replace(chr(92), '/')})"
        return match.group(0)

    return re.sub(r'url\(\s*[\'"]?([^\'")]+)[\'"]?\s*\)', repl, css)


def extract_target_url():
    """सभी तरह के URL params handle करता है"""
    for key in ("url", "zip", "target", "site", "link", "u"):
        val = request.args.get(key)
        if val and is_valid_url(val.strip()):
            return val.strip()
    for k, v in request.args.items():
        if is_valid_url((v or "").strip()):
            return v.strip()
    raw = request.query_string.decode("utf-8", errors="ignore").strip()
    raw = unquote(raw)
    if is_valid_url(raw):
        return raw
    for prefix in ("?url=", "url=", "?zip=", "zip=", "?target=", "target="):
        while raw.startswith(prefix):
            raw = raw[len(prefix):]
        if is_valid_url(raw):
            return raw
    m = re.search(r"https?://[^\s&]+", unquote(raw))
    if m:
        return m.group(0)
    return ""


# ---------- Streaming ZIP generator (NO SIZE LIMIT) ----------
def stream_zip(url: str):
    html, err = fetch_html(url)
    if err:
        # fallback: proxy fetch के ज़रिए दोबारा कोशिश
        try:
            proxy = f"https://r.jina.ai/{url}"
            r = session.get(proxy, headers=build_headers(), timeout=TIMEOUT)
            if r.status_code == 200:
                html, err = r.text, None
        except Exception:
            pass
    if err:
        yield f"ERROR: fetch_failed: {err}".encode("utf-8")
        return

    base_domain = urlparse(url).netloc
    soup = BeautifulSoup(html, "html.parser")
    used_paths = set()
    asset_map = {}

    # 1. Collect asset URLs
    asset_entries = []
    tag_attr_map = [
        ("img", "src"), ("img", "data-src"), ("img", "data-original"), ("img", "srcset"),
        ("script", "src"), ("link", "href"),
        ("source", "src"), ("source", "srcset"),
        ("video", "src"), ("video", "poster"),
        ("audio", "src"), ("iframe", "src"), ("embed", "src"),
        ("object", "data"), ("track", "src"), ("input", "src"),
    ]
    for tag_name, attr in tag_attr_map:
        for tag in soup.find_all(tag_name):
            val = tag.get(attr)
            if not val or is_skippable(val):
                continue
            if tag_name == "link":
                rel = tag.get("rel", [])
                if isinstance(rel, str):
                    rel = [rel]
                if not any(r in ("stylesheet", "icon", "shortcut", "apple-touch-icon",
                                 "preload", "manifest", "mask-icon", "modulepreload") for r in rel):
                    continue
            asset_entries.append((urljoin(url, val.strip()), tag_name))

    for tag in soup.find_all(srcset=True):
        for part in tag["srcset"].split(","):
            segs = part.strip().split(" ")
            if segs and segs[0] and not is_skippable(segs[0]):
                asset_entries.append((urljoin(url, segs[0]), "srcset"))

    for tag in soup.find_all(style=True):
        for u in extract_css_urls(tag["style"]):
            asset_entries.append((urljoin(url, u), "inline-style"))

    for style_tag in soup.find_all("style"):
        if style_tag.string:
            for u in extract_css_urls(style_tag.string):
                asset_entries.append((urljoin(url, u), "style-tag"))

    seen, unique = set(), []
    for u, k in asset_entries:
        if u not in seen:
            seen.add(u)
            unique.append((u, k))
    unique = unique[:MAX_ASSETS]

    # 2. ZipStream
    zs = zipstream.ZipStream(compress_type=zipstream.ZIP_DEFLATED)
    css_entries = []

    for asset_url, _kind in unique:
        local_path = get_asset_path(asset_url, base_domain, used_paths)
        asset_map[asset_url] = local_path

        def make_gen(a_url=asset_url, l_path=local_path):
            if l_path.lower().endswith(".css"):
                content, derr = download_asset_full(a_url)
                if derr or content is None:
                    return iter([])
                css_entries.append((a_url, l_path, content))
                return iter([])
            return stream_asset(a_url)

        zs.add(make_gen(), arcname=local_path)

    # 3. Nested CSS assets
    for css_url, css_local, raw in list(css_entries):
        try:
            css_text = raw.decode("utf-8", errors="ignore")
            for n in extract_css_urls(css_text):
                nfull = urljoin(css_url, n)
                if nfull in asset_map:
                    continue
                local_path = get_asset_path(nfull, base_domain, used_paths)
                asset_map[nfull] = local_path

                def make_nested_gen(a_url=nfull):
                    return stream_asset(a_url)

                zs.add(make_nested_gen(), arcname=local_path)
        except Exception:
            continue

    # 4. Rewrite HTML
    for tag in soup.find_all(True):
        for attr in ("src", "href", "poster", "data-src", "data-original", "data", "content"):
            val = tag.get(attr)
            if not val or is_skippable(val):
                continue
            full = urljoin(url, val.strip())
            if full in asset_map:
                tag[attr] = asset_map[full]

    for tag in soup.find_all(srcset=True):
        parts = []
        for part in tag["srcset"].split(","):
            segs = part.strip().split(" ")
            if segs and segs[0]:
                full = urljoin(url, segs[0])
                if full in asset_map:
                    segs[0] = asset_map[full]
            parts.append(" ".join(segs))
        tag["srcset"] = ", ".join(parts)

    for tag in soup.find_all(style=True):
        def repl_style(match):
            raw = match.group(1).strip().strip('\'"')
            if raw.startswith(("data:", "#")):
                return match.group(0)
            full = urljoin(url, raw)
            local = asset_map.get(full)
            if local:
                return f"url({local})"
            return match.group(0)
        tag["style"] = re.sub(r'url\(\s*[\'"]?([^\'")]+)[\'"]?\s*\)', repl_style, tag["style"])

    for style_tag in soup.find_all("style"):
        if style_tag.string:
            def repl_tag(match):
                raw = match.group(1).strip().strip('\'"')
                if raw.startswith(("data:", "#")):
                    return match.group(0)
                full = urljoin(url, raw)
                local = asset_map.get(full)
                if local:
                    return f"url({local})"
                return match.group(0)
            style_tag.string = re.sub(r'url\(\s*[\'"]?([^\'")]+)[\'"]?\s*\)', repl_tag, style_tag.string)

    head = soup.find("head")
    if head and not head.find("meta", charset=True):
        meta = soup.new_tag("meta")
        meta["charset"] = "utf-8"
        head.insert(0, meta)

    # 5. Add rewritten CSS
    for css_url, css_local, raw in css_entries:
        try:
            css_text = raw.decode("utf-8", errors="ignore")
            data = rewrite_css(css_text, css_url, asset_map).encode("utf-8")
        except Exception:
            data = raw
        zs.add(data, arcname=css_local)

    # 6. Add index.html
    zs.add(str(soup).encode("utf-8"), arcname="index.html")

    # 7. Stream
    for chunk in zs:
        yield chunk


# ---------- Routes ----------
@app.route("/", methods=["GET"])
def home():
    return jsonify({
        "service": "SiteZip API",
        "tagline": "Any URL → ZIP, NO LIMIT, bypass, streaming",
        "status": "ok",
        "limits": "none",
        "endpoints": {
            "GET /api/zip?url=...": "Full page + assets as ZIP (streamed, no limit)",
            "GET /api/zip?zip=...": "Same, 'zip' param supported",
            "GET /api/site-zip?key=...&zip=...": "Render alias",
            "GET /api/source?url=...": "HTML source only",
            "POST /api/copy": 'Body: {"url":"https://..."} → ZIP',
        },
    })


@app.route("/api/source", methods=["GET"])
def api_source():
    url = extract_target_url()
    if not url or not is_valid_url(url):
        return jsonify({"success": False, "error": "invalid_url"}), 400
    cached = SOURCE_CACHE.get(url)
    if cached and (time.time() - cached[0]) < CACHE_TTL:
        return jsonify({"success": True, "url": url, "cached": True, "html": cached[1]})
    html, err = fetch_html(url)
    if err:
        return jsonify({"success": False, "error": "fetch_failed", "detail": err}), 502
    SOURCE_CACHE[url] = (time.time(), html)
    return jsonify({"success": True, "url": url, "cached": False, "html": html})


def _serve_zip(url: str):
    if not url or not is_valid_url(url):
        return jsonify({"success": False, "error": "invalid_url", "got": url}), 400
    domain = urlparse(url).netloc.replace(":", "_") or "page"
    headers = {
        "Content-Disposition": f'attachment; filename="{domain}.zip"',
        "Content-Type": "application/octet-stream",
        "X-Accel-Buffering": "no",
        "Cache-Control": "no-cache",
        "Transfer-Encoding": "chunked",
    }
    return Response(
        stream_with_context(stream_zip(url)),
        headers=headers,
        mimetype="application/octet-stream",
    )


@app.route("/api/zip", methods=["GET"])
def api_zip():
    return _serve_zip(extract_target_url())


@app.route("/api/site-zip", methods=["GET"])
def api_site_zip():
    return _serve_zip(extract_target_url())


@app.route("/api/copy", methods=["POST"])
def api_copy():
    body = request.get_json(silent=True) or {}
    url = (body.get("url") or body.get("zip") or body.get("target") or "").strip()
    return _serve_zip(url)


# ---------- CORS headers ----------
@app.after_request
def add_cors_headers(resp):
    resp.headers["Access-Control-Allow-Origin"] = "*"
    resp.headers["Access-Control-Allow-Methods"] = "GET, POST, OPTIONS"
    resp.headers["Access-Control-Allow-Headers"] = "*"
    resp.headers["Access-Control-Expose-Headers"] = "Content-Disposition"
    return resp


@app.errorhandler(404)
def not_found(_):
    return jsonify({"success": False, "error": "endpoint_not_found"}), 404


@app.errorhandler(500)
def server_error(_):
    return jsonify({"success": False, "error": "internal_server_error"}), 500


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.getenv("PORT", 5000)), debug=True)
