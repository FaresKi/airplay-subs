"""HLS session store, upstream fetcher, playlist rewriter, and optional MP4 remux."""

from __future__ import annotations

import base64
import math
import os
import re
import secrets
import shutil
import ssl
import subprocess
import tempfile
import threading
import time
import urllib.parse
import urllib.request
from dataclasses import dataclass, field
from typing import Any

from .mpegts import extract_first_ts_pts
from .security import SecurityError, UrlSigner, validate_upstream_url
from .subtitles import decode_subtitle_bytes, normalize_to_vtt

SESSION_TTL_SEC = 6 * 3600
MAX_SESSIONS = 32
DEFAULT_UA = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
    "AppleWebKit/605.1.15 (KHTML, like Gecko) Version/18.0 Safari/605.1.15"
)

_URI_ATTR_RE = re.compile(r'URI="([^"]+)"')
_SUBTITLES_ATTR_RE = re.compile(r'(?:,\s*SUBTITLES="[^"]*"|SUBTITLES="[^"]*",?\s*)')
_EXTINF_RE = re.compile(r"^#EXTINF:([0-9.]+)")


def b64u_encode(text: str) -> str:
    return base64.urlsafe_b64encode(text.encode("utf-8")).decode("ascii").rstrip("=")


def b64u_decode(token: str) -> str:
    pad = "=" * (-len(token) % 4)
    return base64.urlsafe_b64decode(token + pad).decode("utf-8")


@dataclass
class ProxyConfig:
    allow_private_upstream: bool = False
    insecure_tls: bool = False
    max_playlist_bytes: int = 2 * 1024 * 1024

    def ssl_context(self) -> ssl.SSLContext:
        ctx = ssl.create_default_context()
        if self.insecure_tls:
            ctx.check_hostname = False
            ctx.verify_mode = ssl.CERT_NONE
        return ctx


class _SafeRedirectHandler(urllib.request.HTTPRedirectHandler):
    def __init__(self, allow_private: bool) -> None:
        super().__init__()
        self._allow_private = allow_private

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        abs_url = urllib.parse.urljoin(req.full_url, newurl)
        validate_upstream_url(abs_url, allow_private=self._allow_private)
        return super().redirect_request(req, fp, code, msg, headers, abs_url)


def open_upstream(
    url: str,
    headers: dict[str, str],
    config: ProxyConfig,
    timeout: float = 15.0,
):
    """Validate URL (including redirects) and open upstream HTTP response."""
    safe_url = validate_upstream_url(url, allow_private=config.allow_private_upstream)
    opener = urllib.request.build_opener(
        _SafeRedirectHandler(config.allow_private_upstream),
        urllib.request.HTTPSHandler(context=config.ssl_context()),
    )
    req = urllib.request.Request(safe_url, headers=headers)
    return opener.open(req, timeout=timeout)


def fetch_upstream(
    url: str,
    headers: dict[str, str],
    config: ProxyConfig,
    timeout: float = 15.0,
    max_bytes: int | None = None,
) -> tuple[bytes, str, str]:
    with open_upstream(url, headers, config, timeout=timeout) as resp:
        final_url = resp.geturl()
        ctype = resp.headers.get("Content-Type", "application/octet-stream")
        body = resp.read(max_bytes) if max_bytes else resp.read()
        return body, final_url, ctype


@dataclass
class SubTrack:
    label: str
    lang: str
    url: str = ""
    raw_text: str = ""
    fetched: bool = False


@dataclass
class Session:
    sid: str
    ctl_token: str
    stream_url: str
    title: str = "AirPlay Video"
    referer: str = ""
    origin: str = ""
    user_agent: str = DEFAULT_UA
    cookie: str = ""
    subtitles: list[SubTrack] = field(default_factory=list)
    candidate_streams: list[dict[str, str]] = field(default_factory=list)
    offset_sec: float = 0.0
    mpegts_pts: int = 0
    pts_probed: bool = False
    duration_sec: float = 0.0
    created_at: float = field(default_factory=time.time)
    last_access: float = field(default_factory=time.time)
    remux_dir: str | None = None
    remux_proc: subprocess.Popen[bytes] | None = None
    lock: threading.Lock = field(default_factory=threading.Lock)

    def upstream_headers(self, extra: dict[str, str] | None = None) -> dict[str, str]:
        hdrs = {
            "User-Agent": self.user_agent or DEFAULT_UA,
            "Accept": "*/*",
        }
        if self.referer:
            hdrs["Referer"] = self.referer
        if self.origin:
            hdrs["Origin"] = self.origin
        if self.cookie:
            hdrs["Cookie"] = self.cookie
        if extra:
            hdrs.update(extra)
        return hdrs

    def cleanup(self) -> None:
        if self.remux_proc is not None:
            try:
                self.remux_proc.terminate()
            except OSError:
                pass
            self.remux_proc = None
        if self.remux_dir and os.path.isdir(self.remux_dir):
            shutil.rmtree(self.remux_dir, ignore_errors=True)
            self.remux_dir = None


class SessionStore:
    def __init__(self, config: ProxyConfig, signer: UrlSigner | None = None) -> None:
        self.config = config
        self.signer = signer or UrlSigner()
        self._lock = threading.Lock()
        self._sessions: dict[str, Session] = {}

    def create(self, data: dict[str, Any]) -> Session:
        stream_url = str(data.get("streamUrl") or data.get("stream_url") or "").strip()
        validate_upstream_url(stream_url, allow_private=self.config.allow_private_upstream)

        subs: list[SubTrack] = []
        raw_subs = data.get("subtitles") or []
        if isinstance(raw_subs, list):
            for idx, item in enumerate(raw_subs):
                if not isinstance(item, dict):
                    continue
                s_url = str(item.get("url") or "").strip()
                s_text = str(item.get("text") or "")
                if not s_url and not s_text.strip():
                    continue
                if s_url:
                    validate_upstream_url(s_url, allow_private=self.config.allow_private_upstream)
                label = str(item.get("label") or f"Subtitle {idx + 1}").strip() or f"Subtitle {idx + 1}"
                lang = str(item.get("lang") or "en").strip()[:8] or "en"
                subs.append(
                    SubTrack(
                        label=label,
                        lang=lang,
                        url=s_url,
                        raw_text=s_text,
                        fetched=bool(s_text.strip()),
                    )
                )

        single_url = str(data.get("subtitleUrl") or data.get("subtitle_url") or "").strip()
        single_text = str(data.get("subtitleText") or data.get("subtitle_text") or "")
        if (single_url or single_text.strip()) and not any(
            s.url == single_url and single_url for s in subs
        ):
            if single_url:
                validate_upstream_url(single_url, allow_private=self.config.allow_private_upstream)
            subs.insert(
                0,
                SubTrack(
                    label=str(data.get("subtitleLabel") or "Subtitles").strip() or "Subtitles",
                    lang=str(data.get("subtitleLang") or "en").strip()[:8] or "en",
                    url=single_url,
                    raw_text=single_text,
                    fetched=bool(single_text.strip()),
                ),
            )

        candidates: list[dict[str, str]] = []
        raw_cands = data.get("candidateStreams") or []
        seen_urls: set[str] = set()
        if isinstance(raw_cands, list):
            for idx, item in enumerate(raw_cands[:12]):
                if isinstance(item, str):
                    c_url, c_lbl = item.strip(), f"Stream {idx + 1}"
                elif isinstance(item, dict):
                    c_url = str(item.get("url") or "").strip()
                    c_lbl = str(item.get("label") or f"Stream {idx + 1}").strip()
                else:
                    continue
                if not c_url or c_url in seen_urls:
                    continue
                try:
                    validate_upstream_url(c_url, allow_private=self.config.allow_private_upstream)
                except SecurityError:
                    continue
                seen_urls.add(c_url)
                candidates.append({"url": c_url, "label": c_lbl[:80]})
        if stream_url not in seen_urls:
            candidates.insert(0, {"url": stream_url, "label": "Primary stream"})

        sid = secrets.token_urlsafe(8)
        sess = Session(
            sid=sid,
            ctl_token=secrets.token_urlsafe(16),
            stream_url=stream_url,
            title=str(data.get("title") or "AirPlay Video").strip()[:120] or "AirPlay Video",
            referer=str(data.get("referer") or "").strip(),
            origin=str(data.get("origin") or "").strip(),
            user_agent=str(data.get("userAgent") or DEFAULT_UA).strip() or DEFAULT_UA,
            cookie=str(data.get("cookie") or "").strip(),
            subtitles=subs,
            candidate_streams=candidates,
            offset_sec=float(data.get("offsetSec") or 0.0),
        )
        with self._lock:
            self._prune_locked()
            self._sessions[sid] = sess
        return sess

    def get(self, sid: str) -> Session | None:
        with self._lock:
            sess = self._sessions.get(sid)
            if sess is not None:
                sess.last_access = time.time()
            return sess

    def list_recent(self) -> list[dict[str, Any]]:
        with self._lock:
            self._prune_locked()
            items = sorted(self._sessions.values(), key=lambda s: s.created_at, reverse=True)
            return [
                {
                    "sid": s.sid,
                    "title": s.title,
                    "streamUrl": s.stream_url,
                    "subtitles": len(s.subtitles),
                    "mpegtsPts": s.mpegts_pts,
                    "offsetSec": s.offset_sec,
                    "durationSec": round(s.duration_sec, 1),
                }
                for s in items[:10]
            ]

    def cleanup_all(self) -> None:
        with self._lock:
            for s in list(self._sessions.values()):
                s.cleanup()
            self._sessions.clear()

    def _prune_locked(self) -> None:
        now = time.time()
        expired = [k for k, v in self._sessions.items() if now - v.last_access > SESSION_TTL_SEC]
        for k in expired:
            self._sessions.pop(k).cleanup()
        while len(self._sessions) >= MAX_SESSIONS:
            oldest = min(self._sessions.values(), key=lambda s: s.last_access)
            self._sessions.pop(oldest.sid).cleanup()


def _signed_proxy_url(base_prefix: str, path: str, sid: str, target_url: str, signer: UrlSigner) -> str:
    tok = b64u_encode(target_url)
    sig = signer.sign(sid, target_url)
    return f"{base_prefix}/{path}?u={tok}&s={sig}"


def _seg_ext_for(abs_url: str, default: str = ".ts") -> str:
    path = urllib.parse.urlparse(abs_url).path.lower()
    for ext in (".ts", ".m4s", ".mp4", ".m4a", ".m4v", ".aac", ".vtt", ".key"):
        if path.endswith(ext):
            return ext
    return default


def ensure_subtitle_text(sess: Session, idx: int, config: ProxyConfig) -> str:
    if idx < 0 or idx >= len(sess.subtitles):
        return ""
    tr = sess.subtitles[idx]
    if not tr.fetched and tr.url:
        try:
            raw, _, _ = fetch_upstream(tr.url, sess.upstream_headers(), config, timeout=12.0)
            tr.raw_text = decode_subtitle_bytes(raw)
            tr.fetched = True
        except Exception:
            return ""
    return tr.raw_text


def probe_media_playlist_metadata(
    sess: Session, playlist_text: str, base_url: str, config: ProxyConfig
) -> None:
    total_dur = 0.0
    first_seg_url: str | None = None
    encrypted = False
    is_fmp4 = False

    for raw_line in playlist_text.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        if line.startswith("#EXTINF:"):
            m = _EXTINF_RE.match(line)
            if m:
                total_dur += float(m.group(1))
        elif line.startswith("#EXT-X-KEY:") and "METHOD=NONE" not in line.upper():
            encrypted = True
        elif line.startswith("#EXT-X-MAP:"):
            is_fmp4 = True
        elif not line.startswith("#") and first_seg_url is None:
            first_seg_url = urllib.parse.urljoin(base_url, line)

    with sess.lock:
        if total_dur > 0:
            sess.duration_sec = total_dur
        if sess.pts_probed:
            return
        sess.pts_probed = True

    if first_seg_url and not encrypted and not is_fmp4:
        try:
            head: bytes
            if sess.remux_dir and not first_seg_url.startswith(("http://", "https://")):
                seg_path = os.path.join(sess.remux_dir, os.path.basename(first_seg_url))
                with open(seg_path, "rb") as f:
                    head = f.read(65536)
            else:
                hdrs = sess.upstream_headers({"Range": "bytes=0-65535"})
                head, _, _ = fetch_upstream(first_seg_url, hdrs, config, timeout=8.0, max_bytes=65536)
            pts = extract_first_ts_pts(head)
            if pts is not None:
                with sess.lock:
                    sess.mpegts_pts = pts
        except Exception:
            pass


def build_subtitle_media_lines(sess: Session, base_prefix: str) -> list[str]:
    lines: list[str] = []
    for idx, tr in enumerate(sess.subtitles):
        safe_name = tr.label.replace('"', "'")
        safe_lang = re.sub(r"[^a-zA-Z0-9-]", "", tr.lang) or "en"
        default_flag = "YES" if idx == 0 else "NO"
        lines.append(
            f'#EXT-X-MEDIA:TYPE=SUBTITLES,GROUP-ID="airplay_subs",'
            f'NAME="{safe_name}",LANGUAGE="{safe_lang}",'
            f'DEFAULT={default_flag},AUTOSELECT=YES,FORCED=NO,'
            f'URI="{base_prefix}/subs/{idx}.m3u8"'
        )
    return lines


def rewrite_media_playlist(
    sess: Session,
    text: str,
    base_url: str,
    base_prefix: str,
    config: ProxyConfig,
    signer: UrlSigner,
) -> str:
    probe_media_playlist_metadata(sess, text, base_url, config)
    out: list[str] = []
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        if line.startswith("#EXT-X-KEY:") or line.startswith("#EXT-X-MAP:"):
            def _repl_uri(m: re.Match[str]) -> str:
                abs_u = urllib.parse.urljoin(base_url, m.group(1))
                ext = ".key" if line.startswith("#EXT-X-KEY:") else _seg_ext_for(abs_u, ".mp4")
                return f'URI="{_signed_proxy_url(base_prefix, "seg" + ext, sess.sid, abs_u, signer)}"'
            out.append(_URI_ATTR_RE.sub(_repl_uri, line))
        elif line.startswith("#"):
            out.append(line)
        else:
            abs_u = urllib.parse.urljoin(base_url, line)
            ext = _seg_ext_for(abs_u, ".ts")
            out.append(_signed_proxy_url(base_prefix, f"seg{ext}", sess.sid, abs_u, signer))
    return "\n".join(out) + "\n"


def is_direct_mp4(url: str, ctype: str, body_prefix: bytes) -> bool:
    low_u = url.split("?", 1)[0].lower()
    low_c = ctype.lower()
    if low_u.endswith((".mp4", ".m4v", ".mov")) or "video/mp4" in low_c:
        return True
    return len(body_prefix) >= 8 and body_prefix[4:8] == b"ftyp"


def ensure_mp4_hls_remux(sess: Session, config: ProxyConfig) -> str:
    validate_upstream_url(sess.stream_url, allow_private=config.allow_private_upstream)
    ffmpeg_bin = shutil.which("ffmpeg")
    if not ffmpeg_bin:
        raise RuntimeError("ffmpeg is required to remux direct MP4 streams to HLS")

    with sess.lock:
        if sess.remux_dir and os.path.isfile(os.path.join(sess.remux_dir, "video.m3u8")):
            return os.path.join(sess.remux_dir, "video.m3u8")
        if sess.remux_dir is None:
            sess.remux_dir = tempfile.mkdtemp(prefix=f"airplay_subs_{sess.sid}_")
        out_m3u8 = os.path.join(sess.remux_dir, "video.m3u8")
        seg_pat = os.path.join(sess.remux_dir, "seg_%05d.ts")
        if sess.remux_proc is None:
            hdr_lines = "".join(f"{k}: {v}\r\n" for k, v in sess.upstream_headers().items())
            cmd = [
                ffmpeg_bin,
                "-hide_banner",
                "-loglevel",
                "error",
                "-headers",
                hdr_lines,
                "-i",
                sess.stream_url,
                "-map",
                "0:v:0",
                "-map",
                "0:a?",
                "-c",
                "copy",
                "-f",
                "hls",
                "-hls_time",
                "6",
                "-hls_list_size",
                "0",
                "-hls_playlist_type",
                "event",
                "-hls_segment_filename",
                seg_pat,
                out_m3u8,
            ]
            sess.remux_proc = subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)

    deadline = time.monotonic() + 12.0
    while time.monotonic() < deadline:
        if os.path.isfile(out_m3u8) and os.path.getsize(out_m3u8) > 40:
            return out_m3u8
        time.sleep(0.25)
    raise RuntimeError("ffmpeg MP4->HLS remux timed out")


def build_master_playlist(
    sess: Session, base_prefix: str, config: ProxyConfig, signer: UrlSigner
) -> str:
    raw, final_url, ctype = fetch_upstream(
        sess.stream_url,
        sess.upstream_headers(),
        config,
        timeout=15.0,
        max_bytes=config.max_playlist_bytes,
    )

    if is_direct_mp4(final_url, ctype, raw[:32]):
        ensure_mp4_hls_remux(sess, config)
        lines = ["#EXTM3U", "#EXT-X-VERSION:3"]
        if sess.subtitles:
            lines.extend(build_subtitle_media_lines(sess, base_prefix))
            lines.append('#EXT-X-STREAM-INF:BANDWIDTH=4000000,SUBTITLES="airplay_subs"')
        else:
            lines.append("#EXT-X-STREAM-INF:BANDWIDTH=4000000")
        lines.append(f"{base_prefix}/remux/video.m3u8")
        return "\n".join(lines) + "\n"

    text = raw.decode("utf-8", errors="replace").lstrip("\ufeff")
    if "#EXTM3U" not in text[:256]:
        raise RuntimeError(f"Upstream did not return an HLS playlist (Content-Type: {ctype})")

    is_master = "#EXT-X-STREAM-INF" in text
    has_subs = len(sess.subtitles) > 0

    if not is_master:
        probe_media_playlist_metadata(sess, text, final_url, config)
        lines = ["#EXTM3U", "#EXT-X-VERSION:3"]
        if has_subs:
            lines.extend(build_subtitle_media_lines(sess, base_prefix))
            lines.append('#EXT-X-STREAM-INF:BANDWIDTH=4000000,SUBTITLES="airplay_subs"')
        else:
            lines.append("#EXT-X-STREAM-INF:BANDWIDTH=4000000")
        lines.append(_signed_proxy_url(base_prefix, "variant.m3u8", sess.sid, final_url, signer))
        return "\n".join(lines) + "\n"

    out: list[str] = ["#EXTM3U"]
    injected_subs = False
    first_variant_url: str | None = None
    expect_variant_uri = False

    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line or line == "#EXTM3U":
            continue
        if line.startswith("#EXT-X-MEDIA:"):
            if has_subs and "TYPE=SUBTITLES" in line:
                continue
            def _repl_media_uri(m: re.Match[str]) -> str:
                abs_u = urllib.parse.urljoin(final_url, m.group(1))
                return f'URI="{_signed_proxy_url(base_prefix, "variant.m3u8", sess.sid, abs_u, signer)}"'
            out.append(_URI_ATTR_RE.sub(_repl_media_uri, line))
            continue

        if line.startswith("#EXT-X-STREAM-INF:"):
            if has_subs and not injected_subs:
                out.extend(build_subtitle_media_lines(sess, base_prefix))
                injected_subs = True
            if has_subs:
                cleaned = _SUBTITLES_ATTR_RE.sub("", line)
                line = f'{cleaned},SUBTITLES="airplay_subs"'
            out.append(line)
            expect_variant_uri = True
            continue

        if expect_variant_uri and not line.startswith("#"):
            abs_u = urllib.parse.urljoin(final_url, line)
            if first_variant_url is None:
                first_variant_url = abs_u
            out.append(_signed_proxy_url(base_prefix, "variant.m3u8", sess.sid, abs_u, signer))
            expect_variant_uri = False
            continue

        if line.startswith("#EXT-X-I-FRAME-STREAM-INF:"):
            def _repl_iframe_uri(m: re.Match[str]) -> str:
                abs_u = urllib.parse.urljoin(final_url, m.group(1))
                return f'URI="{_signed_proxy_url(base_prefix, "variant.m3u8", sess.sid, abs_u, signer)}"'
            out.append(_URI_ATTR_RE.sub(_repl_iframe_uri, line))
            continue

        out.append(line)

    if first_variant_url and not sess.pts_probed:
        try:
            vraw, vfinal, _ = fetch_upstream(first_variant_url, sess.upstream_headers(), config, timeout=10.0)
            probe_media_playlist_metadata(sess, vraw.decode("utf-8", errors="replace"), vfinal, config)
        except Exception:
            pass

    return "\n".join(out) + "\n"


def build_subtitle_playlist(sess: Session, idx: int, base_prefix: str, config: ProxyConfig) -> str:
    raw = ensure_subtitle_text(sess, idx, config)
    _, max_end = normalize_to_vtt(raw, mpegts_pts=sess.mpegts_pts, offset_sec=sess.offset_sec)
    dur = max(sess.duration_sec, max_end + 10.0, 7200.0)
    target = int(math.ceil(dur))
    return (
        "#EXTM3U\n"
        "#EXT-X-VERSION:3\n"
        f"#EXT-X-TARGETDURATION:{target}\n"
        "#EXT-X-MEDIA-SEQUENCE:0\n"
        "#EXT-X-PLAYLIST-TYPE:VOD\n"
        f"#EXTINF:{dur:.3f},\n"
        f"{base_prefix}/subs/{idx}.vtt?off={sess.offset_sec:.3f}&pts={sess.mpegts_pts}\n"
        "#EXT-X-ENDLIST\n"
    )
