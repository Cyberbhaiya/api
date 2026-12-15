#!/usr/bin/env python3
"""
WebPage Copier API — SaveWeb2ZIP-style
URL do → HTML + सभी assets (CSS/JS/Images/Fonts) डाउनलोड करके ZIP दो।
"""

import os
import re
import time
from io import BytesIO
from urllib.parse import urljoin, urlparse
from zipfile import ZipFile, ZIP_DEFLATED

from flask import Flask, request, jsonify, send_file
from flask_cors import CORS
import requests
from bs4 import BeautifulSoup

app = Flask(__name__)
CORS(app)

# ---------- Config ----------
TIMEOUT = 25
MAX_ASSETS = 300              # ज़्यादा से ज़्यादा कितने assets
MAX_ASSET_SIZE = 8 * 1024 * 1024   # 8 MB per asset
CACHE_TTL = 600
SOURCE_CACHE = {}

HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/120.0.0.0 Safari/537.36"
    ),
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "en-US,en;q=0.9",
}

session = requests.Session()
session.headers.update(HEADERS)


# ---------- Helpers ----------
def is_valid_url(url: str) -> bool:
    try:
        p = urlparse(url)
        return p.scheme in ("http", "https") and bool(p.netloc)
    except Exception:
        return False


def sanitize_filename(name: str) -> str:
    name = name.split("?")[0].split("#")[0]
    name = re.sub(r"[^A-Za-z0-9._-]", "_", name)
    return name or "file"


def get_asset_path(url: str, base_domain: str) -> str:
    """URL को local relative path में बदलो."""
    p = urlparse(url)
    path = p.path.lstrip("/") or "index"
    if p.netloc and p.netloc != base_domain:
        return f"external/{sanitize_filename(p.netloc)}/{path}"
    return path


def is_skippable(val: str) -> bool:
    if not val:
        return True
    v = val.strip().lower()
    return v.startswith(("data:", "javascript:", "#", "mailto:", "tel:", "blob:"))


def fetch_html(url: str):
    try:
        r = session.get(url, timeout=TIMEOUT)
        r.raise_for_status()
        return r.text, None
    except requests.RequestException as e:
        return None, str(e)


def download_asset(url: str):
    try:
        r = session.get(url, timeout=TIMEOUT, stream=True)
        r.raise_for_status()
        cl = r.headers.get("Content-Length")
        if cl and int(cl) > MAX_ASSET_SIZE:
            return None, "too_large"
        content = r.content
        if len(content) > MAX_ASSET_SIZE:
            return None, "too_large"
        return content, None
    except requests.RequestException as e:
        return None, str(e)


def extract_css_urls(css: str):
    urls = re.findall(r'url\(\s*[\'"]?([^\'")]+)[\'"]?\s*\)', css)
    return [u.strip() for u in urls if u.strip() and not u.strip().startswith("data:")]


def rewrite_css(css: str, css_url: str, asset_map: dict) -> str:
    """CSS के अंदर url(...) को local path में बदलो."""
    css_dir = os.path.dirname(asset_map.get(css_url, ""))

    def repl(match):
        raw = match.group(1).strip().strip('\'"')
        if raw.startswith(("data:", "#")):
            return match.group(0)
        full = urljoin(css_url, raw)
        local = asset_map.get(full)
        if local:
            rel = os.path.relpath(local, css_dir) if css_dir else local
            return f"url({rel})"
        return match.group(0)

    return re.sub(r'url\(\s*[\'"]?([^\'")]+)[\'"]?\s*\)', repl, css)


def build_zip(url: str):
    """Main: HTML + assets डाउनलोड करके ZIP buffer बनाओ."""
    html, err = fetch_html(url)
    if err:
        return None, None, f"fetch_failed: {err}"

    base_domain = urlparse(url).netloc
    soup = BeautifulSoup(html, "html.parser")

    # ---------- 1. सभी asset links collect करो ----------
    asset_entries = []  # (full_url, kind)

    tag_attr_map = [
        ("img", "src"),
        ("script", "src"),
        ("link", "href"),
        ("source", "src"),
        ("video", "src"),
        ("video", "poster"),
        ("audio", "src"),
        ("iframe", "src"),
    ]

    for tag_name, attr in tag_attr_map:
        for tag in soup.find_all(tag_name):
            if attr == "href" and tag_name == "link":
                rel = tag.get("rel", [])
                if isinstance(rel, str):
                    rel = [rel]
                if not any(r in ("stylesheet", "icon", "shortcut",
                                 "apple-touch-icon", "preload") for r in rel):
                    continue
            val = tag.get(attr)
            if not val or is_skippable(val):
                continue
            asset_entries.append((urljoin(url, val.strip()), tag_name))

    # srcset (img/source)
    for tag in soup.find_all(srcset=True):
        for part in tag["srcset"].split(","):
            segs = part.strip().split(" ")
            if segs and segs[0] and not is_skippable(segs[0]):
                asset_entries.append((urljoin(url, segs[0]), "srcset"))

    # Deduplicate + limit
    seen = set()
    unique = []
    for u, k in asset_entries:
        if u not in seen:
            seen.add(u)
            unique.append((u, k))
    unique = unique[:MAX_ASSETS]

    # ---------- 2. Assets डाउनलोड ----------
    asset_map = {}   # full_url -> local_path
    asset_bytes = {} # local_path -> bytes
    failed = []

    for i, (asset_url, _kind) in enumerate(unique):
        local_path = get_asset_path(asset_url, base_domain)
        if local_path in asset_bytes:
            base, ext = os.path.splitext(local_path)
            local_path = f"{base}_{i}{ext}"

        content, derr = download_asset(asset_url)
        if derr or content is None:
            failed.append({"url": asset_url, "error": derr})
            continue
        asset_map[asset_url] = local_path
        asset_bytes[local_path] = content

    # ---------- 3. CSS के अंदर nested assets ----------
    css_entries = [(u, p) for u, p in asset_map.items() if p.lower().endswith(".css")]
    nested = []
    for css_url, css_local in css_entries:
        try:
            css_text = asset_bytes[css_local].decode("utf-8", errors="ignore")
            for n in extract_css_urls(css_text):
                nfull = urljoin(css_url, n)
                if nfull not in asset_map:
                    nested.append((nfull, css_url))
        except Exception:
            continue

    for nfull, parent_css_url in nested[:MAX_ASSETS]:
        if nfull in asset_map:
            continue
        parent_local = asset_map.get(parent_css_url, "")
        parent_dir = os.path.dirname(parent_local)
        fname = sanitize_filename(os.path.basename(urlparse(nfull).path) or "file")
        local_path = f"{parent_dir}/{fname}" if parent_dir else fname
        if local_path in asset_bytes:
            base, ext = os.path.splitext(local_path)
            local_path = f"{base}_n{len(asset_bytes)}{ext}"

        content, derr = download_asset(nfull)
        if derr or content is None:
            continue
        asset_map[nfull] = local_path
        asset_bytes[local_path] = content

    # ---------- 4. HTML rewrite ----------
    for tag in soup.find_all(True):
        for attr in ("src", "href", "poster", "data-src"):
            val = tag.get(attr)
            if not val or is_skippable(val):
                continue
            full = urljoin(url, val.strip())
            if full in asset_map:
                tag[attr] = asset_map[full]

    # srcset rewrite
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

    # ---------- 5. CSS rewrite ----------
    for css_url, css_local in css_entries:
        if css_local not in asset_bytes:
            continue
        try:
            css_text = asset_bytes[css_local].decode("utf-8", errors="ignore")
            rewritten = rewrite_css(css_text, css_url, asset_map)
            asset_bytes[css_local] = rewritten.encode("utf-8")
        except Exception:
            continue

    # ---------- 6. ZIP बनाओ ----------
    zip_buffer = BytesIO()
    with ZipFile(zip_buffer, "w", ZIP_DEFLATED) as zf:
        zf.writestr("index.html", str(soup).encode("utf-8"))
        for path, data in asset_bytes.items():
            zf.writestr(path, data)
    zip_buffer.seek(0)

    meta = {
        "url": url,
        "assets_count": len(asset_bytes),
        "failed_count": len(failed),
        "failed": failed[:10],
    }
    return zip_buffer, meta, None


# ---------- Routes ----------
@app.route("/", methods=["GET"])
def home():
    return jsonify({
        "service": "WebPage Copier API",
        "status": "ok",
        "endpoints": {
            "GET /api/source?url=...": "सिर्फ HTML सोर्स (JSON में)",
            "GET /api/zip?url=...": "पूरा पेज + assets ZIP में डाउनलोड",
            "POST /api/copy": 'Body: {"url": "https://..."} → ZIP',
        },
    })


@app.route("/api/source", methods=["GET"])
def api_source():
    url = request.args.get("url", "").strip()
    if not url:
        return jsonify({"success": False, "error": "missing_url"}), 400
    if not is_valid_url(url):
        return jsonify({"success": False, "error": "invalid_url"}), 400

    cached = SOURCE_CACHE.get(url)
    if cached and (time.time() - cached[0]) < CACHE_TTL:
        return jsonify({"success": True, "url": url, "cached": True, "html": cached[1]})

    html, err = fetch_html(url)
    if err:
        return jsonify({"success": False, "error": "fetch_failed", "detail": err}), 502
    SOURCE_CACHE[url] = (time.time(), html)
    return jsonify({"success": True, "url": url, "cached": False, "html": html})


@app.route("/api/zip", methods=["GET"])
def api_zip():
    url = request.args.get("url", "").strip()
    if not url:
        return jsonify({"success": False, "error": "missing_url"}), 400
    if not is_valid_url(url):
        return jsonify({"success": False, "error": "invalid_url"}), 400

    zip_buffer, _meta, err = build_zip(url)
    if err or zip_buffer is None:
        return jsonify({"success": False, "error": "zip_failed", "detail": err}), 502

    domain = urlparse(url).netloc.replace(":", "_") or "page"
    return send_file(
        zip_buffer,
        mimetype="application/zip",
        as_attachment=True,
        download_name=f"{domain}.zip",
    )


@app.route("/api/copy", methods=["POST"])
def api_copy():
    body = request.get_json(silent=True) or {}
    url = (body.get("url") or "").strip()
    if not url:
        return jsonify({"success": False, "error": "missing_url"}), 400
    if not is_valid_url(url):
        return jsonify({"success": False, "error": "invalid_url"}), 400

    zip_buffer, _meta, err = build_zip(url)
    if err or zip_buffer is None:
        return jsonify({"success": False, "error": "zip_failed", "detail": err}), 502

    domain = urlparse(url).netloc.replace(":", "_") or "page"
    return send_file(
        zip_buffer,
        mimetype="application/zip",
        as_attachment=True,
        download_name=f"{domain}.zip",
    )


@app.errorhandler(404)
def not_found(_):
    return jsonify({"success": False, "error": "endpoint_not_found"}), 404


@app.errorhandler(500)
def server_error(_):
    return jsonify({"success": False, "error": "internal_server_error"}), 500


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.getenv("PORT", 5000)), debug=True)