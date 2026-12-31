"""Minimal MPEG-TS parser for extracting the earliest audio/video PES PTS."""

from __future__ import annotations

TS_PACKET_SIZE = 188
TS_SYNC_BYTE = 0x47


def extract_first_ts_pts(data: bytes, max_packets: int = 400) -> int | None:
    """Scan initial MPEG-TS packets and return the minimum PES PTS (90 kHz clock).

    Returns ``None`` if ``data`` does not look like clear MPEG-TS (e.g. fMP4 or
    AES-128 encrypted segments) or contains no PES PTS header.
    """
    n = len(data)
    if n < TS_PACKET_SIZE * 2:
        return None

    start = -1
    limit = min(n - TS_PACKET_SIZE, 2048)
    for off in range(max(0, limit)):
        if data[off] == TS_SYNC_BYTE and data[off + TS_PACKET_SIZE] == TS_SYNC_BYTE:
            start = off
            break
    if start < 0:
        return None

    min_pts: int | None = None
    packets_checked = 0
    for off in range(start, n - TS_PACKET_SIZE + 1, TS_PACKET_SIZE):
        if data[off] != TS_SYNC_BYTE:
            continue
        packets_checked += 1
        if packets_checked > max_packets:
            break
        pusi = (data[off + 1] & 0x40) != 0
        if not pusi:
            continue
        afc = (data[off + 3] >> 4) & 0x03
        if afc not in (1, 3):
            continue
        p = off + 4
        if afc == 3:
            if p >= off + TS_PACKET_SIZE:
                continue
            p += 1 + data[p]
        if p + 14 > off + TS_PACKET_SIZE:
            continue
        if data[p] != 0x00 or data[p + 1] != 0x00 or data[p + 2] != 0x01:
            continue
        stream_id = data[p + 3]
        # MPEG audio (0xC0..0xDF) or video (0xE0..0xEF)
        if not (0xC0 <= stream_id <= 0xEF):
            continue
        pts_dts_flags = (data[p + 7] >> 6) & 0x03
        if pts_dts_flags not in (2, 3):
            continue
        b0, b1, b2, b3, b4 = data[p + 9 : p + 14]
        pts = (
            ((b0 & 0x0E) << 29)
            | (b1 << 22)
            | ((b2 & 0xFE) << 14)
            | (b3 << 7)
            | ((b4 & 0xFE) >> 1)
        )
        if min_pts is None or pts < min_pts:
            min_pts = pts
    return min_pts
