"""SRT and WebVTT normalization for Apple HLS AirPlay playback."""

from __future__ import annotations

import re

_TS_RE = re.compile(
    r"(?P<h>\d{1,2}:)?(?P<m>\d{2}):(?P<s>\d{2})[.,](?P<ms>\d{1,3})"
)
_CUE_LINE_RE = re.compile(
    r"^\s*(?P<start>(?:\d{1,2}:)?\d{2}:\d{2}[.,]\d{1,3})\s*-->\s*"
    r"(?P<end>(?:\d{1,2}:)?\d{2}:\d{2}[.,]\d{1,3})(?P<rest>.*)$"
)
_ASS_TAG_RE = re.compile(r"\{\\[^}]*\}")


def parse_timestamp_sec(ts: str) -> float:
    m = _TS_RE.match(ts.strip())
    if not m:
        return 0.0
    h = int(m.group("h")[:-1]) if m.group("h") else 0
    mn = int(m.group("m"))
    s = int(m.group("s"))
    ms_str = m.group("ms").ljust(3, "0")[:3]
    return h * 3600.0 + mn * 60.0 + s + int(ms_str) / 1000.0


def format_vtt_timestamp(sec: float) -> str:
    if sec < 0.0:
        sec = 0.0
    total_ms = int(round(sec * 1000.0))
    h, rem = divmod(total_ms, 3_600_000)
    m, rem = divmod(rem, 60_000)
    s, ms = divmod(rem, 1000)
    return f"{h:02d}:{m:02d}:{s:02d}.{ms:03d}"


def decode_subtitle_bytes(raw: bytes) -> str:
    for enc in ("utf-8-sig", "utf-8", "cp1252", "latin-1"):
        try:
            return raw.decode(enc)
        except UnicodeDecodeError:
            continue
    return raw.decode("utf-8", errors="replace")


def normalize_to_vtt(
    raw_text: str,
    mpegts_pts: int = 0,
    offset_sec: float = 0.0,
) -> tuple[str, float]:
    """Convert SRT or WebVTT text into Apple HLS-compliant WebVTT.

    Emits ``X-TIMESTAMP-MAP=LOCAL:00:00:00.000,MPEGTS:<pts>`` so AVPlayer /
    AirPlay 2 aligns cues with MPEG-TS segments that start at a non-zero PTS.

    Returns ``(vtt_text, max_cue_end_seconds)``.
    """
    text = raw_text.lstrip("\ufeff").replace("\r\n", "\n").replace("\r", "\n")
    lines = text.split("\n")

    out: list[str] = [
        "WEBVTT",
        f"X-TIMESTAMP-MAP=LOCAL:00:00:00.000,MPEGTS:{max(0, int(mpegts_pts))}",
        "",
    ]
    max_end = 0.0
    i = 0
    n = len(lines)

    if i < n and lines[i].strip().upper().startswith("WEBVTT"):
        i += 1
        while i < n and lines[i].strip() != "":
            i += 1

    while i < n:
        line = lines[i].strip()
        if not line:
            i += 1
            continue

        upper = line.upper()
        if upper.startswith(("NOTE", "STYLE", "REGION")):
            i += 1
            while i < n and lines[i].strip() != "":
                i += 1
            continue

        m = _CUE_LINE_RE.match(line)
        if not m and (i + 1) < n:
            m_next = _CUE_LINE_RE.match(lines[i + 1].strip())
            if m_next:
                i += 1
                m = m_next

        if not m:
            i += 1
            continue

        start_s = parse_timestamp_sec(m.group("start")) + offset_sec
        end_s = parse_timestamp_sec(m.group("end")) + offset_sec
        rest = m.group("rest").strip()
        i += 1

        payload: list[str] = []
        while i < n and lines[i].strip() != "":
            cleaned = _ASS_TAG_RE.sub("", lines[i]).strip()
            if cleaned:
                payload.append(cleaned)
            i += 1

        if not payload or end_s <= 0.0:
            continue
        if end_s <= start_s:
            end_s = start_s + 0.5
        if end_s > max_end:
            max_end = end_s

        timing = f"{format_vtt_timestamp(start_s)} --> {format_vtt_timestamp(end_s)}"
        if rest:
            timing = f"{timing} {rest}"
        out.append(timing)
        out.extend(payload)
        out.append("")

    return "\n".join(out), max_end
