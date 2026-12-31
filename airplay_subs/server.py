"""HTTP server, AirPlay player UI, and CLI entry point."""

from __future__ import annotations

import argparse
import atexit
import html
import json
import os
import re
import signal
import sys
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

from . import __version__
from .hls import (
    ProxyConfig,
    Session,
    SessionStore,
    SubTrack,
    b64u_decode,
    build_master_playlist,
    build_subtitle_playlist,
    ensure_subtitle_text,
    fetch_upstream,
    open_upstream,
    probe_media_playlist_metadata,
    rewrite_media_playlist,
)
from .security import SecurityError, get_lan_ip, is_local_client, validate_upstream_url
from .subtitles import normalize_to_vtt

DEFAULT_HOST = "0.0.0.0"
DEFAULT_PORT = 8788
MAX_POST_BYTES = 10 * 1024 * 1024


def render_player_html(sess: Session, lan_ip: str, port: int) -> str:
    master_url = f"http://{lan_ip}:{port}/p/{sess.sid}/master.m3u8"
    title_esc = html.escape(sess.title)
    sub_badges = "".join(
        f'<span class="pill">{html.escape(tr.label)} ({html.escape(tr.lang)})</span>'
        for tr in sess.subtitles
    ) or '<span class="pill warn">No subtitles yet — upload an .srt/.vtt below</span>'

    stream_picker = ""
    if len(sess.candidate_streams) > 1:
        opts = "".join(
            f'<option value="{html.escape(c["url"])}"'
            f'{" selected" if c["url"] == sess.stream_url else ""}>'
            f'{html.escape(c["label"])}</option>'
            for c in sess.candidate_streams
        )
        stream_picker = (
            '<div class="row">'
            '<strong style="font-size:13px">Detected Stream:</strong>'
            f'<select id="streamSel" onchange="switchStream(this.value)">{opts}</select>'
            "</div>"
        )

    return f"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>{title_esc} — AirPlay + Subs</title>
<style>
  :root {{ --bg:#0b0e14; --card:#151a24; --border:#273043; --fg:#f1f5f9; --muted:#94a3b8; --accent:#38bdf8; --btn:#1e293b; }}
  * {{ box-sizing:border-box; }}
  body {{ margin:0; padding:18px; background:var(--bg); color:var(--fg); font-family:-apple-system,BlinkMacSystemFont,"SF Pro Text",system-ui,sans-serif; }}
  .wrap {{ max-width:980px; margin:0 auto; display:flex; flex-direction:column; gap:14px; }}
  .top {{ display:flex; justify-content:space-between; align-items:center; flex-wrap:wrap; gap:10px; }}
  h1 {{ margin:0; font-size:18px; font-weight:700; }}
  .btn {{ background:var(--btn); color:var(--fg); border:1px solid var(--border); border-radius:10px; padding:9px 14px; font-size:13px; font-weight:600; cursor:pointer; }}
  .btn:hover {{ background:#293548; }}
  .btn.primary {{ background:#0284c7; border-color:#0ea5e9; color:#fff; }}
  .btn.primary:hover {{ background:#0369a1; }}
  video {{ width:100%; max-height:66vh; background:#000; border-radius:14px; border:1px solid var(--border); }}
  .card {{ background:var(--card); border:1px solid var(--border); border-radius:14px; padding:14px; display:flex; flex-direction:column; gap:10px; }}
  .row {{ display:flex; flex-wrap:wrap; align-items:center; gap:8px; }}
  select {{ background:#0b0e14; color:var(--fg); border:1px solid var(--border); border-radius:8px; padding:7px 10px; font-size:13px; max-width:100%; }}
  .pill {{ background:#1e293b; border:1px solid var(--border); border-radius:999px; padding:4px 10px; font-size:12px; color:var(--accent); }}
  .pill.warn {{ color:#fbbf24; }}
  .meta {{ font-size:12px; color:var(--muted); font-family:ui-monospace,SFMono-Regular,Menlo,monospace; word-break:break-all; }}
  input[type=file] {{ font-size:12px; color:var(--muted); }}
</style>
</head>
<body>
<div class="wrap">
  <div class="top">
    <h1>📺 {title_esc}</h1>
    <div class="row">
      <button class="btn primary" id="airplayBtn">AirPlay to TV</button>
      <a class="btn" href="/" style="text-decoration:none">Manual Cast</a>
    </div>
  </div>

  <video id="v" controls autoplay playsinline x-webkit-airplay="allow" src="{html.escape(master_url)}"></video>

  <div class="card">
    {stream_picker}
    <div class="row">
      <strong style="font-size:13px">Injected HLS Subtitles:</strong>
      {sub_badges}
    </div>
    <div class="row">
      <strong style="font-size:13px">Subtitle Sync Offset:</strong>
      <button class="btn" onclick="shiftSub(-2.0)">−2.0s</button>
      <button class="btn" onclick="shiftSub(-0.5)">−0.5s</button>
      <span class="pill" id="offsetVal">{sess.offset_sec:+.1f}s</span>
      <button class="btn" onclick="shiftSub(0.5)">+0.5s</button>
      <button class="btn" onclick="shiftSub(2.0)">+2.0s</button>
      <button class="btn" onclick="resetOffset()">Reset</button>
    </div>
    <div class="row">
      <strong style="font-size:13px">Add / Replace .srt or .vtt:</strong>
      <input type="file" id="subFile" accept=".vtt,.srt,text/vtt,text/plain" onchange="uploadSub(this)" />
    </div>
    <div class="meta" id="statusLine">Master HLS URL (sent to TV): {html.escape(master_url)}</div>
  </div>
</div>
<script>
const sid = {json.dumps(sess.sid)};
const ctlToken = {json.dumps(sess.ctl_token)};
const masterUrl = {json.dumps(master_url)};
let currentOffset = {json.dumps(sess.offset_sec)};
const v = document.getElementById('v');
const apBtn = document.getElementById('airplayBtn');
const statusLine = document.getElementById('statusLine');

if (window.WebKitPlaybackTargetAvailabilityEvent) {{
  v.addEventListener('webkitplaybacktargetavailabilitychanged', ev => {{
    if (ev.availability === 'available') apBtn.textContent = 'AirPlay to TV (Ready)';
  }});
  v.addEventListener('webkitcurrentplaybacktargetiswirelesschanged', () => {{
    statusLine.textContent = v.webkitCurrentPlaybackTargetIsWireless
      ? 'AirPlaying natively to TV with embedded HLS WebVTT subtitles.'
      : ('Master HLS URL: ' + masterUrl);
  }});
}}

apBtn.addEventListener('click', () => {{
  if (typeof v.webkitShowPlaybackTargetPicker === 'function') {{
    v.webkitShowPlaybackTargetPicker();
  }} else {{
    statusLine.textContent = 'Open this page in Safari to use AirPlay: ' + location.href;
  }}
}});

async function postControl(endpoint, body) {{
  const r = await fetch('/api/sessions/' + sid + '/' + endpoint, {{
    method: 'POST',
    headers: {{'Content-Type': 'application/json', 'X-Session-Token': ctlToken}},
    body: JSON.stringify(body)
  }});
  return r.json();
}}

async function shiftSub(delta) {{
  await setOffset(Math.round((currentOffset + delta) * 10) / 10);
}}
async function resetOffset() {{
  await setOffset(0);
}}
async function setOffset(val) {{
  const t = v.currentTime || 0;
  const d = await postControl('offset', {{offsetSec: val}});
  if (d.ok) {{
    currentOffset = d.offsetSec;
    document.getElementById('offsetVal').textContent = (currentOffset >= 0 ? '+' : '') + currentOffset.toFixed(1) + 's';
    v.src = masterUrl + '?v=' + Date.now();
    v.addEventListener('loadedmetadata', () => {{ try {{ v.currentTime = t; v.play(); }} catch(e) {{}} }}, {{once: true}});
  }}
}}

async function switchStream(newUrl) {{
  const t = v.currentTime || 0;
  const d = await postControl('stream', {{streamUrl: newUrl}});
  if (d.ok) {{
    v.src = masterUrl + '?v=' + Date.now();
    v.addEventListener('loadedmetadata', () => {{ try {{ v.currentTime = t; v.play(); }} catch(e) {{}} }}, {{once: true}});
  }}
}}

async function uploadSub(input) {{
  const f = input.files && input.files[0];
  if (!f) return;
  const text = await f.text();
  const d = await postControl('subtitle', {{label: f.name.replace(/\\.[^.]+$/, ''), lang: 'en', text}});
  if (d.ok) location.reload();
}}
</script>
</body>
</html>
"""


def render_home_html(lan_ip: str, port: int, recent: list[dict[str, Any]]) -> str:
    rec_html = "".join(
        f'<li><a href="/play/{html.escape(r["sid"])}">{html.escape(r["title"])}</a> '
        f'<span class="meta">({r["subtitles"]} subs · PTS {r["mpegtsPts"]})</span></li>'
        for r in recent
    ) or '<li class="meta">No sessions yet.</li>'

    return f"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>AirPlay + Subtitles</title>
<style>
  :root {{ --bg:#0b0e14; --card:#151a24; --border:#273043; --fg:#f1f5f9; --muted:#94a3b8; --accent:#38bdf8; }}
  * {{ box-sizing:border-box; }}
  body {{ margin:0; padding:24px; background:var(--bg); color:var(--fg); font-family:-apple-system,BlinkMacSystemFont,"SF Pro Text",system-ui,sans-serif; }}
  .wrap {{ max-width:760px; margin:0 auto; display:flex; flex-direction:column; gap:16px; }}
  .card {{ background:var(--card); border:1px solid var(--border); border-radius:14px; padding:16px; display:flex; flex-direction:column; gap:10px; }}
  label {{ font-size:12px; color:var(--muted); display:flex; flex-direction:column; gap:4px; }}
  input {{ background:#0b0e14; color:var(--fg); border:1px solid var(--border); border-radius:8px; padding:9px; font-size:13px; width:100%; }}
  button {{ background:#0284c7; color:#fff; border:none; border-radius:10px; padding:10px 16px; font-weight:600; cursor:pointer; align-self:flex-start; }}
  a {{ color:var(--accent); }}
  .meta {{ font-size:12px; color:var(--muted); }}
</style>
</head>
<body>
<div class="wrap">
  <h1 style="margin:0;font-size:20px">📺 AirPlay + Subtitles <span class="meta">v{html.escape(__version__)}</span></h1>
  <div class="meta">LAN endpoint: <code>http://{html.escape(lan_ip)}:{port}</code></div>

  <form class="card" method="POST" action="/cast">
    <strong style="font-size:14px">Manual Cast (HLS .m3u8 or .mp4 + .vtt/.srt)</strong>
    <label>Video Stream URL (.m3u8 or .mp4)
      <input name="streamUrl" required placeholder="https://.../master.m3u8">
    </label>
    <label>Subtitle URL (.vtt or .srt)
      <input name="subtitleUrl" placeholder="https://.../en.vtt">
    </label>
    <label>Referer Header (optional)
      <input name="referer" placeholder="https://example.com/">
    </label>
    <label>Title (optional)
      <input name="title" placeholder="Video">
    </label>
    <button type="submit">Open AirPlay Player</button>
  </form>

  <div class="card">
    <strong style="font-size:14px">Recent Sessions</strong>
    <ul style="margin:0;padding-left:18px;display:flex;flex-direction:column;gap:6px">{rec_html}</ul>
  </div>
</div>
</body>
</html>
"""


def make_handler(store: SessionStore, port: int, *, lan_ip_override: str | None = None) -> type[BaseHTTPRequestHandler]:
    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, fmt: str, *args: Any) -> None:
            return

        def _lan_ip(self) -> str:
            return lan_ip_override or get_lan_ip()

        def _client_ip(self) -> str:
            return self.client_address[0] if self.client_address else ""

        def _require_local_client(self) -> bool:
            if not is_local_client(self._client_ip()):
                self._send_json(403, {"ok": False, "error": "Control endpoints are restricted to local host"})
                return False
            return True

        def _require_session_token(self, sess: Session) -> bool:
            tok = self.headers.get("X-Session-Token") or ""
            if not tok or tok != sess.ctl_token:
                self._send_json(403, {"ok": False, "error": "Invalid or missing X-Session-Token"})
                return False
            return True

        def _cors_headers(self) -> None:
            self.send_header("Access-Control-Allow-Origin", "*")
            self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
            self.send_header("Access-Control-Allow-Headers", "Content-Type")
            self.send_header("Access-Control-Allow-Private-Network", "true")

        def _send_bytes(
            self,
            code: int,
            body: bytes,
            content_type: str,
            *,
            cors: bool = False,
            extra_headers: dict[str, str] | None = None,
        ) -> None:
            try:
                self.send_response(code)
                if cors:
                    self._cors_headers()
                self.send_header("Content-Type", content_type)
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Cache-Control", "no-store")
                if extra_headers:
                    for k, v in extra_headers.items():
                        self.send_header(k, v)
                self.end_headers()
                if self.command != "HEAD":
                    self.wfile.write(body)
            except (BrokenPipeError, ConnectionResetError):
                pass

        def _send_json(self, code: int, obj: dict[str, Any], *, cors: bool = False) -> None:
            self._send_bytes(
                code, json.dumps(obj).encode("utf-8"), "application/json; charset=utf-8", cors=cors
            )

        def _redirect(self, location: str) -> None:
            try:
                self.send_response(302)
                self.send_header("Location", location)
                self.send_header("Content-Length", "0")
                self.end_headers()
            except (BrokenPipeError, ConnectionResetError):
                pass

        def _read_body_bytes(self) -> bytes:
            n = int(self.headers.get("Content-Length", "0") or "0")
            if n < 0 or n > MAX_POST_BYTES:
                raise ValueError("Request body too large")
            return self.rfile.read(n) if n > 0 else b""

        def _base_prefix(self, sid: str) -> str:
            return f"http://{self._lan_ip()}:{port}/p/{sid}"

        def do_OPTIONS(self) -> None:
            parsed = urllib.parse.urlparse(self.path)
            if parsed.path in ("/api/sessions", "/api/health"):
                try:
                    self.send_response(204)
                    self._cors_headers()
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                except (BrokenPipeError, ConnectionResetError):
                    pass
                return
            self._send_bytes(403, b"", "text/plain")

        def do_HEAD(self) -> None:
            self.do_GET()

        def do_GET(self) -> None:
            parsed = urllib.parse.urlparse(self.path)
            path = parsed.path
            qs = urllib.parse.parse_qs(parsed.query)

            if path == "/":
                if not self._require_local_client():
                    return
                body = render_home_html(self._lan_ip(), port, store.list_recent()).encode("utf-8")
                self._send_bytes(200, body, "text/html; charset=utf-8")
                return

            if path == "/api/health":
                if not self._require_local_client():
                    return
                self._send_json(
                    200,
                    {
                        "ok": True,
                        "version": __version__,
                        "lanIp": self._lan_ip(),
                        "port": port,
                        "sessions": len(store.list_recent()),
                    },
                    cors=True,
                )
                return

            if path == "/cast":
                if not self._require_local_client():
                    return
                token = (qs.get("p") or [""])[0]
                if not token:
                    self._redirect("/")
                    return
                try:
                    data = json.loads(b64u_decode(token))
                    sess = store.create(data)
                    self._redirect(f"http://{self._lan_ip()}:{port}/play/{sess.sid}")
                except SecurityError as exc:
                    self._send_bytes(403, f"Blocked URL: {exc}".encode("utf-8"), "text/plain; charset=utf-8")
                except Exception as exc:
                    self._send_bytes(400, f"Cast error: {exc}".encode("utf-8"), "text/plain; charset=utf-8")
                return

            m_play = re.match(r"^/play/([A-Za-z0-9_-]+)$", path)
            if m_play:
                if not self._require_local_client():
                    return
                sess = store.get(m_play.group(1))
                if not sess:
                    self._send_bytes(404, b"Session expired or not found", "text/plain; charset=utf-8")
                    return
                lan_ip = self._lan_ip()
                host_hdr = (self.headers.get("Host") or "").split(":", 1)[0]
                if host_hdr in ("127.0.0.1", "localhost") and lan_ip != "127.0.0.1":
                    self._redirect(f"http://{lan_ip}:{port}/play/{sess.sid}")
                    return
                page = render_player_html(sess, lan_ip, port).encode("utf-8")
                self._send_bytes(200, page, "text/html; charset=utf-8")
                return

            m_p = re.match(r"^/p/([A-Za-z0-9_-]+)/(.+)$", path)
            if m_p:
                sid, sub = m_p.group(1), m_p.group(2)
                sess = store.get(sid)
                if not sess:
                    self._send_bytes(404, b"Session not found", "text/plain; charset=utf-8")
                    return
                base_prefix = self._base_prefix(sid)

                try:
                    if sub == "master.m3u8":
                        m3u8 = build_master_playlist(sess, base_prefix, store.config, store.signer)
                        self._send_bytes(
                            200, m3u8.encode("utf-8"), "application/vnd.apple.mpegurl; charset=utf-8"
                        )
                        return

                    if sub in ("m3u8", "variant.m3u8"):
                        u_tok = (qs.get("u") or [""])[0]
                        sig = (qs.get("s") or [""])[0]
                        target = b64u_decode(u_tok)
                        if not store.signer.verify(sid, target, sig):
                            self._send_bytes(403, b"Invalid URL signature", "text/plain; charset=utf-8")
                            return
                        raw, final_url, _ = fetch_upstream(target, sess.upstream_headers(), store.config, timeout=15.0)
                        rewritten = rewrite_media_playlist(
                            sess,
                            raw.decode("utf-8", errors="replace"),
                            final_url,
                            base_prefix,
                            store.config,
                            store.signer,
                        )
                        self._send_bytes(
                            200, rewritten.encode("utf-8"), "application/vnd.apple.mpegurl; charset=utf-8"
                        )
                        return

                    if sub == "seg" or sub.startswith("seg."):
                        u_tok = (qs.get("u") or [""])[0]
                        sig = (qs.get("s") or [""])[0]
                        target = b64u_decode(u_tok)
                        if not store.signer.verify(sid, target, sig):
                            self._send_bytes(403, b"Invalid URL signature", "text/plain; charset=utf-8")
                            return
                        extra: dict[str, str] = {}
                        if self.headers.get("Range"):
                            extra["Range"] = self.headers["Range"]
                        with open_upstream(target, sess.upstream_headers(extra), store.config, timeout=20.0) as resp:
                            status = getattr(resp, "status", 200)
                            ctype = resp.headers.get("Content-Type", "video/mp2t")
                            clen = resp.headers.get("Content-Length")
                            crange = resp.headers.get("Content-Range")
                            try:
                                self.send_response(status)
                                self.send_header("Content-Type", ctype)
                                if clen:
                                    self.send_header("Content-Length", clen)
                                if crange:
                                    self.send_header("Content-Range", crange)
                                self.send_header("Accept-Ranges", "bytes")
                                self.end_headers()
                                if self.command != "HEAD":
                                    while True:
                                        chunk = resp.read(65536)
                                        if not chunk:
                                            break
                                        self.wfile.write(chunk)
                            except (BrokenPipeError, ConnectionResetError):
                                pass
                        return

                    m_sm3u8 = re.match(r"^subs/(\d+)\.m3u8$", sub)
                    if m_sm3u8:
                        idx = int(m_sm3u8.group(1))
                        if idx >= len(sess.subtitles):
                            self._send_bytes(404, b"Subtitle track not found", "text/plain")
                            return
                        pl = build_subtitle_playlist(sess, idx, base_prefix, store.config)
                        self._send_bytes(
                            200, pl.encode("utf-8"), "application/vnd.apple.mpegurl; charset=utf-8"
                        )
                        return

                    m_svtt = re.match(r"^subs/(\d+)\.vtt$", sub)
                    if m_svtt:
                        idx = int(m_svtt.group(1))
                        if idx >= len(sess.subtitles):
                            self._send_bytes(404, b"Subtitle track not found", "text/plain")
                            return
                        raw = ensure_subtitle_text(sess, idx, store.config)
                        vtt, _ = normalize_to_vtt(
                            raw, mpegts_pts=sess.mpegts_pts, offset_sec=sess.offset_sec
                        )
                        self._send_bytes(200, vtt.encode("utf-8"), "text/vtt; charset=utf-8")
                        return

                    m_remux = re.match(r"^remux/([A-Za-z0-9_.-]+)$", sub)
                    if m_remux and sess.remux_dir:
                        fname = m_remux.group(1)
                        fpath = os.path.join(sess.remux_dir, fname)
                        if not os.path.isfile(fpath):
                            self._send_bytes(404, b"Remux file not ready", "text/plain")
                            return
                        with open(fpath, "rb") as f:
                            data = f.read()
                        if fname.endswith(".m3u8"):
                            ctype = "application/vnd.apple.mpegurl; charset=utf-8"
                            probe_media_playlist_metadata(
                                sess, data.decode("utf-8", errors="replace"), "", store.config
                            )
                        else:
                            ctype = "video/mp2t"
                        self._send_bytes(200, data, ctype)
                        return

                except SecurityError as exc:
                    self._send_bytes(403, f"Blocked upstream: {exc}".encode("utf-8"), "text/plain; charset=utf-8")
                    return
                except Exception as exc:
                    self._send_bytes(502, f"Proxy error: {exc}".encode("utf-8"), "text/plain; charset=utf-8")
                    return

            self._send_bytes(404, b"Not found", "text/plain; charset=utf-8")

        def do_POST(self) -> None:
            parsed = urllib.parse.urlparse(self.path)
            path = parsed.path

            if not self._require_local_client():
                return

            if path == "/api/sessions":
                try:
                    data = json.loads(self._read_body_bytes().decode("utf-8"))
                    sess = store.create(data)
                    lan_ip = self._lan_ip()
                    self._send_json(
                        200,
                        {
                            "ok": True,
                            "sid": sess.sid,
                            "playUrl": f"http://{lan_ip}:{port}/play/{sess.sid}",
                            "masterUrl": f"http://{lan_ip}:{port}/p/{sess.sid}/master.m3u8",
                        },
                        cors=True,
                    )
                except SecurityError as exc:
                    self._send_json(403, {"ok": False, "error": str(exc)}, cors=True)
                except Exception as exc:
                    self._send_json(400, {"ok": False, "error": str(exc)}, cors=True)
                return

            if path == "/cast":
                try:
                    raw = self._read_body_bytes().decode("utf-8")
                    ctype = (self.headers.get("Content-Type") or "").lower()
                    if "application/json" in ctype:
                        data = json.loads(raw)
                    else:
                        form = urllib.parse.parse_qs(raw)
                        data = (
                            json.loads(form["payload"][0])
                            if "payload" in form
                            else {k: v[0] for k, v in form.items()}
                        )
                    sess = store.create(data)
                    self._redirect(f"http://{self._lan_ip()}:{port}/play/{sess.sid}")
                except SecurityError as exc:
                    self._send_bytes(403, f"Blocked URL: {exc}".encode("utf-8"), "text/plain; charset=utf-8")
                except Exception as exc:
                    self._send_bytes(400, f"Cast error: {exc}".encode("utf-8"), "text/plain; charset=utf-8")
                return

            m_ctl = re.match(r"^/api/sessions/([A-Za-z0-9_-]+)/(offset|subtitle|stream)$", path)
            if m_ctl:
                sid, action = m_ctl.group(1), m_ctl.group(2)
                sess = store.get(sid)
                if not sess:
                    self._send_json(404, {"ok": False, "error": "Session not found"})
                    return
                if not self._require_session_token(sess):
                    return
                try:
                    data = json.loads(self._read_body_bytes().decode("utf-8"))
                    if action == "offset":
                        sess.offset_sec = float(data.get("offsetSec", 0.0))
                        self._send_json(200, {"ok": True, "offsetSec": sess.offset_sec})
                    elif action == "subtitle":
                        tr = SubTrack(
                            label=str(data.get("label") or "Uploaded").strip() or "Uploaded",
                            lang=str(data.get("lang") or "en").strip()[:8] or "en",
                            raw_text=str(data.get("text") or ""),
                            fetched=True,
                        )
                        sess.subtitles.insert(0, tr)
                        self._send_json(200, {"ok": True, "subtitles": len(sess.subtitles)})
                    elif action == "stream":
                        new_url = str(data.get("streamUrl") or "").strip()
                        validate_upstream_url(new_url, allow_private=store.config.allow_private_upstream)
                        with sess.lock:
                            sess.cleanup()
                            sess.stream_url = new_url
                            sess.pts_probed = False
                            sess.mpegts_pts = 0
                        self._send_json(200, {"ok": True, "streamUrl": new_url})
                except SecurityError as exc:
                    self._send_json(403, {"ok": False, "error": str(exc)})
                except Exception as exc:
                    self._send_json(400, {"ok": False, "error": str(exc)})
                return

            self._send_json(404, {"ok": False, "error": "Not found"})

    return Handler


class ReusableThreadingHTTPServer(ThreadingHTTPServer):
    allow_reuse_address = True
    daemon_threads = True


def build_arg_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(
        prog="airplay-subs",
        description="Local HLS proxy that injects sideloaded WebVTT/SRT subtitles for Apple AirPlay 2.",
    )
    ap.add_argument("--host", default=DEFAULT_HOST, help=f"Bind address (default: {DEFAULT_HOST})")
    ap.add_argument("--port", type=int, default=DEFAULT_PORT, help=f"Listen port (default: {DEFAULT_PORT})")
    ap.add_argument(
        "--allow-private-upstream",
        action="store_true",
        help="Allow fetching upstream media from LAN/private IPs (e.g. local Jellyfin/NAS).",
    )
    ap.add_argument(
        "--insecure",
        action="store_true",
        help="Disable TLS certificate verification for upstream media hosts.",
    )
    ap.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    return ap


def main(argv: list[str] | None = None) -> int:
    args = build_arg_parser().parse_args(argv)
    config = ProxyConfig(
        allow_private_upstream=args.allow_private_upstream,
        insecure_tls=args.insecure,
    )
    store = SessionStore(config=config)
    atexit.register(store.cleanup_all)

    httpd = ReusableThreadingHTTPServer((args.host, args.port), make_handler(store, args.port))

    def _handle_signal(_signum: int, _frame: Any) -> None:
        store.cleanup_all()
        sys.exit(0)

    signal.signal(signal.SIGTERM, _handle_signal)
    signal.signal(signal.SIGINT, _handle_signal)

    lan_ip = get_lan_ip()
    print(
        f"airplay-subs {__version__} listening on http://{args.host}:{args.port} "
        f"(LAN: http://{lan_ip}:{args.port})",
        flush=True,
    )
    try:
        httpd.serve_forever()
    finally:
        store.cleanup_all()
    return 0
