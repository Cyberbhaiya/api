#!/usr/bin/env python3
"""
SiteZip API — Any URL → ZIP, NO LIMIT, pure streaming ZIP (Zip64), bypass headers.
No external zip library needed — works on Vercel, Render, VPS, anywhere.
Supports ?url=, ?zip=, ?key=...&zip=..., double params, POST JSON.
"""

import os
import re
import time
import struct
import zlib
import binascii
from datetime import datetime
from urllib.parse import urljoin, urlparse, unquote

from flask import Flask, request, jsonify, Response, stream_with_context
from flask_cors import CORS
import requests
from requests.adapters import HTTPAdapter
from urllib3.util.retry import Retry
from bs4 import BeautifulSoup

app = Flask(__name__)

CORS(app, resources={r"/*": {"origins": "*"}},
     allow_headers=["*"], methods=["GET", "POST", "OPTIONS"])

# ---------- Config: NO LIMIT ----------
TIMEOUT = 60
MAX_ASSETS = 50000
CACHE_TTL = 600
SOURCE_CACHE = {}

# ---------- Bypass Headers ----------
def build_headers(referer_url: str = None):
    h = {
        "User-Agent": (
            "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
            "AppleWebKit/537.36 (KHTML, like Gecko) "
            "Chrome/124.0.0.0 Safari/537.36"
        ),
        "Accept": (
            "text/html,application/xhtml+xml,application/xml;q=0.9,"
            "image/avif,image/webp,image/apng,*/*;q=0.8"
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


def stream_asset(url: str, chunk_size=256 * 1024):
    try:
        r = session.get(url, headers=build_headers(url), timeout=TIMEOUT, stream=True)
        r.raise_for_status()
        for chunk in r.iter_content(chunk_size=chunk_size):
            if chunk:
                yield chunk
    except requests.RequestException:
        return


def download_asset_full(url: str):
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


# ---------- Pure-Python Streaming ZIP (Zip64, no library) ----------
class StreamingZip:
    """
    खुद का ZIP writer जो chunks को सीधे HTTP response में stream करता है।
    zipstream-ng की ज़रूरत नहीं। 4GB+ (Zip64) भी संभालता है।
    """

    def __init__(self):
        self.offset = 0
        self.central_dir = []
        self.date_time = datetime.now().timetuple()[:6]
        self.count = 0

    @staticmethod
    def _dos_time(dt):
        year, month, day, hour, minute, second = dt
        dos_date = ((year - 1980) << 9) | (month << 5) | day
        dos_time = (hour << 11) | (minute << 5) | (second // 2)
        return dos_date, dos_time

    @staticmethod
    def _crc_from_bytes(data: bytes) -> int:
        return binascii.crc32(data) & 0xFFFFFFFF

    def _local_header(self, filename: str, compressed_size: int, uncompressed_size: int,
                      crc: int, method: int):
        dos_date, dos_time = self._dos_time(self.date_time)
        name_bytes = filename.encode("utf-8")
        # ZIP64 extra field if sizes > 4GB
        need_zip64 = compressed_size > 0xFFFFFFFF or uncompressed_size > 0xFFFFFFFF

        if not need_zip64:
            header = struct.pack(
                "<IHHHHHIIIHH",
                0x04034b50,      # signature
                20,              # version needed
                0,               # flags
                method,          # compression method
                dos_time,
                dos_date,
                crc,
                compressed_size,
                uncompressed_size,
                len(name_bytes),
                0,               # extra length
            )
            extra = b""
        else:
            # Zip64 local header
            extra = struct.pack(
                "<HHQQ",
                0x0001,          # ZIP64 extra field id
                16,              # size
                uncompressed_size,
                compressed_size,
            )
            header = struct.pack(
                "<IHHHHHIIIHH",
                0x04034b50,
                45,              # 4.5 = Zip64
                0,
                method,
                dos_time,
                dos_date,
                0xFFFFFFFF,      # CRC placeholder
                0xFFFFFFFF,
                0xFFFFFFFF,
                len(name_bytes),
                len(extra),
            )
        return header + name_bytes + extra

    def _central_header(self, filename: str, compressed_size: int, uncompressed_size: int,
                        crc: int, method: int, local_offset: int):
        dos_date, dos_time = self._dos_time(self.date_time)
        name_bytes = filename.encode("utf-8")
        need_zip64 = (
            compressed_size > 0xFFFFFFFF or
            uncompressed_size > 0xFFFFFFFF or
            local_offset > 0xFFFFFFFF
        )

        if not need_zip64:
            header = struct.pack(
                "<IHHHHHHIIIHHHHHII",
                0x02014b50,      # signature
                20,              # version made
                20,              # version needed
                0,               # flags
                method,
                dos_time,
                dos_date,
                crc,
                compressed_size,
                uncompressed_size,
                len(name_bytes),
                0,               # extra length
                0,               # comment length
                0,               # disk number
                0,               # internal attrs
                0,               # external attrs
                local_offset,
            )
            extra = b""
        else:
            extra_fields = []
            if uncompressed_size > 0xFFFFFFFF:
                extra_fields.append(uncompressed_size)
            if compressed_size > 0xFFFFFFFF:
                extra_fields.append(compressed_size)
            if local_offset > 0xFFFFFFFF:
                extra_fields.append(local_offset)

            extra = struct.pack("<HH" + "Q" * len(extra_fields), 0x0001, 8 * len(extra_fields), *extra_fields)
            header = struct.pack(
                "<IHHHHHHIIIHHHHHII",
                0x02014b50,
                45,
                45,
                0,
                method,
                dos_time,
                dos_date,
                crc,
                0xFFFFFFFF,
                0xFFFFFFFF,
                len(name_bytes),
                len(extra),
                0,
                0,
                0,
                0,
                0xFFFFFFFF,
            )
        return header + name_bytes + extra

    def add_bytes(self, filename: str, data: bytes, method: int = zlib.ZIP_DEFLATED):
        """पूरा bytes data एक बार में add करो (छोटे file/CSS के लिए)।"""
        crc = self._crc_from_bytes(data)
        uncompressed_size = len(data)

        if method == zlib.ZIP_STORED:
            compressed = data
        else:
            compressor = zlib.compressobj(6, zlib.DEFLATED, -15)
            compressed = compressor.compress(data) + compressor.flush()

        compressed_size = len(compressed)
        local_offset = self.offset
        header = self._local_header(filename, compressed_size, uncompressed_size, crc, method)
        self.offset += len(header) + compressed_size

        self.central_dir.append(self._central_header(
            filename, compressed_size, uncompressed_size, crc, method, local_offset
        ))
        self.count += 1
        return header + compressed

    def add_stream(self, filename: str, stream, method: int = zlib.ZIP_DEFLATED):
        """
        Generator/iterable stream को chunk-by-chunk ZIP में add करो।
        हर yielded chunk पहले local header के साथ, फिर raw chunks।
        """
        # पहले header नहीं दे सकते क्योंकि CRC/size unknown है —
        # इसलिए stream को data descriptor (flag bit 3) के साथ लिखते हैं।
        name_bytes = filename.encode("utf-8")
        dos_date, dos_time = self._dos_time(self.date_time)
        local_offset = self.offset
        flags = 0x0008  # data descriptor

        header = struct.pack(
            "<IHHHHHIIIHH",
            0x04034b50,
            20,
            flags,
            method,
            dos_time,
            dos_date,
            0,
            0,
            0,
            len(name_bytes),
            0,
        )
        yield header + name_bytes
        self.offset += len(header) + len(name_bytes)

        crc = 0
        uncompressed_size = 0
        compressed_size = 0
        compressor = zlib.compressobj(6, zlib.DEFLATED, -15) if method == zlib.ZIP_DEFLATED else None

        for chunk in stream:
            if not chunk:
                continue
            uncompressed_size += len(chunk)
            crc = (crc ^ (zlib.crc32(chunk) & 0xFFFFFFFF)) if False else (binascii.crc32(chunk, crc) & 0xFFFFFFFF)
            if compressor:
                out = compressor.compress(chunk)
            else:
                out = chunk
            if out:
                compressed_size += len(out)
                self.offset += len(out)
                yield out

        # flush compressor
        if compressor:
            out = compressor.flush()
            if out:
                compressed_size += len(out)
                self.offset += len(out)
                yield out

        # data descriptor
        descriptor = struct.pack("<IIII", 0x08074b50, crc, compressed_size, uncompressed_size)
        self.offset += len(descriptor)
        yield descriptor

        # central directory entry
        self.central_dir.append(self._central_header(
            filename, compressed_size, uncompressed_size, crc, method, local_offset
        ))
        self.count += 1

    def finalize(self):
        """Central directory + EOCD (और Zip64 EOCD अगर ज़रूरत हो) yield करो।"""
        cd_start = self.offset
        for cd in self.central_dir:
            self.offset += len(cd)
            yield cd
        cd_size = self.offset - cd_start

        # Zip64 EOCD अगर count > 65535 या offset/size > 4GB
        need_zip64 = self.count > 0xFFFF or cd_size > 0xFFFFFFFF or cd_start > 0xFFFFFFFF

        if need_zip64:
            eocd64_offset = self.offset
            eocd64 = struct.pack(
                "<IQHHIIQQQQ",
                0x06064b50,
                44,                  # size of Zip64 EOCD
                45,                  # version made
                45,                  # version needed
                0,
                0,
                self.count,
                self.count,
                cd_size,
                cd_start,
            )
            self.offset += len(eocd64)
            yield eocd64

            locator = struct.pack(
                "<IIQI",
                0x07064b50,
                0,
                eocd64_offset,
                1,
            )
            self.offset += len(locator)
            yield locator

        eocd = struct.pack(
            "<IHHHHIIH",
            0x06054b50,
            0,
            0,
            min(self.count, 0xFFFF),
            min(self.count, 0xFFFF),
            min(cd_size, 0xFFFFFFFF),
            min(cd_start, 0xFFFFFFFF),
            0,
        )
        yield eocd


# ---------- Main ZIP stream generator ----------
def stream_zip(url: str):
    html, err = fetch_html(url)
    if err:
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
        ("img", "src"), ("img", "data-src"), ("img", "data-original"),
        ("script", "src"), ("link", "href"),
        ("source", "src"), ("video", "src"), ("video", "poster"),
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

    # 2. Setup StreamingZip
    zs = StreamingZip()
    css_entries = []

    # पहले सारे assets की list तैयार करो ताकि HTML rewrite कर सकें
    for asset_url, _kind in unique:
        local_path = get_asset_path(asset_url, base_domain, used_paths)
        asset_map[asset_url] = local_path

    # 3. Rewrite HTML BEFORE adding anything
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

    # 4. index.html पहले add करो (छोटा)
    yield from zs.add_bytes("index.html", str(soup).encode("utf-8"), method=zlib.ZIP_DEFLATED)

    # 5. अब assets एक-एक करके add + stream करो
    #    CSS पहले full download (rewrite हेतु), बाकी stream
    for asset_url, _kind in unique:
        local_path = asset_map[asset_url]

        if local_path.lower().endswith(".css"):
            content, derr = download_asset_full(asset_url)
            if derr or content is None:
                continue
            css_entries.append((asset_url, local_path, content))
            try:
                css_text = content.decode("utf-8", errors="ignore")
                rewritten = rewrite_css(css_text, asset_url, asset_map)
                data = rewritten.encode("utf-8")
            except Exception:
                data = content
            yield from zs.add_bytes(local_path, data, method=zlib.ZIP_DEFLATED)
        else:
            # बड़ी file: stream के रूप में add करो (memory में नहीं)
            # पहले header बिना size के नहीं दे सकते — इसलिए generator से stream
            yield from zs.add_stream(local_path, stream_asset(asset_url), method=zlib.ZIP_DEFLATED)

    # 6. Nested CSS assets (fonts, bg images)
    processed = set()
    for css_url, css_local, raw in css_entries:
        try:
            css_text = raw.decode("utf-8", errors="ignore")
            for n in extract_css_urls(css_text):
                nfull = urljoin(css_url, n)
                if nfull in asset_map or nfull in processed:
                    continue
                processed.add(nfull)
                local_path = get_asset_path(nfull, base_domain, used_paths)
                asset_map[nfull] = local_path
                yield from zs.add_stream(local_path, stream_asset(nfull), method=zlib.ZIP_DEFLATED)
        except Exception:
            continue

    # 7. Finalize ZIP
    yield from zs.finalize()


# ---------- Routes ----------
@app.route("/", methods=["GET"])
def home():
    return jsonify({
        "service": "SiteZip API",
        "tagline": "Any URL → ZIP, NO LIMIT, pure streaming",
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
