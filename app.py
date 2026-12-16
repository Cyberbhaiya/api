#!/usr/bin/env python3
"""
Video Downloader API — Vercel deployment.
Uses yt-dlp under the hood. Info + direct stream + proxy download.
"""

import os
import re
import time
import json
from typing import Optional, Dict, Tuple

from flask import Flask, request, jsonify, Response, stream_with_context
from flask_cors import CORS
import requests
import yt_dlp

app = Flask(__name__)
CORS(app)

CACHE_TTL = int(os.getenv("CACHE_TTL", "600"))
CACHE: Dict[str, Tuple[float, dict]] = {}

ALLOWED_HOSTS = (
    "pornhub.com",
    "www.pornhub.com",
    "m.pornhub.com",
    "de.pornhub.com",
    "fr.pornhub.com",
    "jp.pornhub.com",
    "it.pornhub.com",
    "es.pornhub.com",
    "nl.pornhub.com",
    "pt.pornhub.com",
    "pl.pornhub.com",
    "ru.pornhub.com",
    "pornhub.org",
    "pornhubpremium.com",
)

URL_RE = re.compile(r"^https?://", re.I)

UA = (
    "Mozilla/5.0 (Linux; Android 14; Pixel 8) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/131.0.0.0 Mobile Safari/537.36"
)


def _cache_get(url: str):
    item = CACHE.get(url)
    if item and (time.time() - item[0]) < CACHE_TTL:
        return item[1]
    return None


def _cache_set(url: str, data: dict):
    CACHE[url] = (time.time(), data)


def _is_allowed(url: str) -> bool:
    if not url or not URL_RE.match(url):
        return False
    m = re.match(r"^https?://([^/]+)", url, re.I)
    if not m:
        return False
    host = m.group(1).lower()
    return any(host == h or host.endswith("." + h) for h in ALLOWED_HOSTS)


def _ydl_opts(extra: Optional[dict] = None) -> dict:
    opts = {
        "quiet": True,
        "no_warnings": True,
        "skip_download": True,
        "noplaylist": True,
        "socket_timeout": 20,
        "http_headers": {
            "User-Agent": UA,
            "Accept-Language": "en-US,en;q=0.9",
        },
        "extractor_args": {
            "pornhub": {"skip": ["trailer"]},
        },
    }
    if extra:
        opts.update(extra)
    return opts


def extract_info(url: str, flatten: bool = False) -> Tuple[Optional[dict], Optional[str]]:
    cached = _cache_get(url)
    if cached and not flatten:
        return cached, None

    opts = _ydl_opts({"extract_flat": False} if not flatten else {"extract_flat": True})
    try:
        with yt_dlp.YoutubeDL(opts) as ydl:
            info = ydl.extract_info(url, download=False)
    except yt_dlp.utils.DownloadError as e:
        return None, f"extract_failed: {str(e)[:200]}"
    except Exception as e:
        return None, f"unexpected_error: {type(e).__name__}"

    if not info:
        return None, "no_info"

    _cache_set(url, info)
    return info, None


def normalize_formats(info: dict) -> list:
    out = []
    for f in info.get("formats") or []:
        if not f.get("url"):
            continue
        out.append({
            "format_id": f.get("format_id"),
            "ext": f.get("ext"),
            "quality": f.get("format_note") or f.get("resolution") or f.get("height"),
            "height": f.get("height"),
            "width": f.get("width"),
            "fps": f.get("fps"),
            "vcodec": f.get("vcodec"),
            "acodec": f.get("acodec"),
            "filesize": f.get("filesize") or f.get("filesize_approx"),
            "tbr": f.get("tbr"),
            "protocol": f.get("protocol"),
            "url": f.get("url"),
        })
    # sort by height desc (None last)
    out.sort(key=lambda x: (x.get("height") or 0), reverse=True)
    return out


def summarize(info: dict, include_formats: bool = True) -> dict:
    data = {
        "id": info.get("id"),
        "title": info.get("title"),
        "uploader": info.get("uploader") or info.get("channel"),
        "uploader_url": info.get("uploader_url"),
        "duration": info.get("duration"),
        "duration_string": info.get("duration_string"),
        "view_count": info.get("view_count"),
        "like_count": info.get("like_count"),
        "dislike_count": info.get("dislike_count"),
        "comment_count": info.get("comment_count"),
        "upload_date": info.get("upload_date"),
        "thumbnail": info.get("thumbnail"),
        "thumbnail_url": info.get("thumbnail"),
        "webpage_url": info.get("webpage_url"),
        "ext": info.get("ext"),
        "categories": info.get("categories") or [],
        "tags": info.get("tags") or [],
        "description": (info.get("description") or "")[:500],
        "formats": normalize_formats(info) if include_formats else [],
    }
    # pick best streams
    formats = data["formats"]
    if formats:
        data["best_stream"] = formats[0]["url"]
        hls = [f for f in formats if (f.get("protocol") or "").startswith("m3u8")]
        data["hls_stream"] = hls[0]["url"] if hls else None
        mp4 = [f for f in formats if f.get("ext") == "mp4"]
        data["mp4_stream"] = mp4[0]["url"] if mp4 else None
    return data


@app.route("/", methods=["GET"])
def home():
    return jsonify({
        "service": "Video Downloader API",
        "status": "ok",
        "endpoints": [
            "GET /api/info?url=<video_url>",
            "GET /api/formats?url=<video_url>",
            "GET /api/download?url=<video_url>&format_id=<id>",
            "GET /api/stream?url=<video_url>&format_id=<id>",
            "POST /api/info  {url: ...}",
        ],
        "note": "Direct streams are returned; proxy download available via /api/download",
    })


@app.route("/api/info", methods=["GET", "POST"])
def api_info():
    if request.method == "POST":
        body = request.get_json(silent=True) or {}
        url = (body.get("url") or "").strip()
    else:
        url = (request.args.get("url") or "").strip()

    if not url:
        return jsonify({"success": False, "error": "missing_url"}), 400
    if not _is_allowed(url):
        return jsonify({"success": False, "error": "unsupported_host"}), 400

    info, err = extract_info(url)
    if err:
        return jsonify({"success": False, "error": err}), 502

    return jsonify({"success": True, "data": summarize(info)})


@app.route("/api/formats", methods=["GET"])
def api_formats():
    url = (request.args.get("url") or "").strip()
    if not url:
        return jsonify({"success": False, "error": "missing_url"}), 400
    if not _is_allowed(url):
        return jsonify({"success": False, "error": "unsupported_host"}), 400

    info, err = extract_info(url)
    if err:
        return jsonify({"success": False, "error": err}), 502

    return jsonify({
        "success": True,
        "title": info.get("title"),
        "duration": info.get("duration"),
        "formats": normalize_formats(info),
    })


def _pick_format(info: dict, fmt_id: Optional[str]) -> Optional[dict]:
    formats = info.get("formats") or []
    if not formats:
        return None
    if fmt_id:
        for f in formats:
            if str(f.get("format_id")) == str(fmt_id):
                return f
        return None
    # default: best mp4 / best height
    mp4s = [f for f in formats if f.get("ext") == "mp4" and f.get("url")]
    pool = mp4s or [f for f in formats if f.get("url")]
    pool.sort(key=lambda x: (x.get("height") or 0), reverse=True)
    return pool[0] if pool else None


def _stream_proxy(url: str, filename: str, range_header: Optional[str] = None):
    headers = {"User-Agent": UA}
    if range_header:
        headers["Range"] = range_header

    r = requests.get(url, headers=headers, stream=True, timeout=30)

    def generate():
        for chunk in r.iter_content(chunk_size=65536):
            if chunk:
                yield chunk

    resp_headers = {
        "Content-Type": r.headers.get("Content-Type", "application/octet-stream"),
        "Content-Disposition": f'attachment; filename="{filename}"',
        "Accept-Ranges": "bytes",
    }
    if r.headers.get("Content-Length"):
        resp_headers["Content-Length"] = r.headers["Content-Length"]
    if r.headers.get("Content-Range"):
        resp_headers["Content-Range"] = r.headers["Content-Range"]

    return Response(
        stream_with_context(generate()),
        status=r.status_code if r.status_code in (200, 206) else 502,
        headers=resp_headers,
    )


@app.route("/api/download", methods=["GET"])
def api_download():
    """Proxied download — streams bytes through this server."""
    url = (request.args.get("url") or "").strip()
    fmt_id = (request.args.get("format_id") or "").strip() or None
    if not url:
        return jsonify({"success": False, "error": "missing_url"}), 400
    if not _is_allowed(url):
        return jsonify({"success": False, "error": "unsupported_host"}), 400

    info, err = extract_info(url)
    if err:
        return jsonify({"success": False, "error": err}), 502

    fmt = _pick_format(info, fmt_id)
    if not fmt or not fmt.get("url"):
        return jsonify({"success": False, "error": "no_stream_for_format"}), 404

    safe_title = re.sub(r"[^\w\-]+", "_", (info.get("title") or "video"))[:80]
    ext = fmt.get("ext") or "mp4"
    filename = f"{safe_title}_{fmt.get('format_id') or 'best'}.{ext}"

    return _stream_proxy(fmt["url"], filename, request.headers.get("Range"))


@app.route("/api/stream", methods=["GET"])
def api_stream():
    """JSON with direct playable/downloadable stream URL (no proxy)."""
    url = (request.args.get("url") or "").strip()
    fmt_id = (request.args.get("format_id") or "").strip() or None
    if not url:
        return jsonify({"success": False, "error": "missing_url"}), 400
    if not _is_allowed(url):
        return jsonify({"success": False, "error": "unsupported_host"}), 400

    info, err = extract_info(url)
    if err:
        return jsonify({"success": False, "error": err}), 502

    fmt = _pick_format(info, fmt_id)
    if not fmt or not fmt.get("url"):
        return jsonify({"success": False, "error": "no_stream_for_format"}), 404

    return jsonify({
        "success": True,
        "title": info.get("title"),
        "format_id": fmt.get("format_id"),
        "ext": fmt.get("ext"),
        "quality": fmt.get("format_note") or fmt.get("resolution"),
        "filesize": fmt.get("filesize") or fmt.get("filesize_approx"),
        "url": fmt["url"],
        "proxy_download": f"/api/download?url={requests.utils.quote(url, safe='')}"
                          + (f"&format_id={fmt_id}" if fmt_id else ""),
    })


@app.errorhandler(404)
def nf(_):
    return jsonify({"success": False, "error": "endpoint_not_found"}), 404


@app.errorhandler(500)
def se(_):
    return jsonify({"success": False, "error": "internal_server_error"}), 500


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.getenv("PORT", "5000")), debug=True)
