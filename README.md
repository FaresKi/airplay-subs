# airplay-subs

Zero-dependency local HLS proxy + Safari userscript that makes sideloaded WebVTT and SRT subtitles render natively over **Apple AirPlay 2**.

## Why

When you tap Safari's built-in AirPlay button on a web video player, AirPlay Video hands the raw `.m3u8` / `.mp4` URL directly to the TV and drops both HTML/CSS subtitle overlays and `<track>` elements. Apple's AirPlay receiver only displays subtitles declared inside the HLS master playlist (`#EXT-X-MEDIA:TYPE=SUBTITLES`) with `X-TIMESTAMP-MAP` aligned to the stream's MPEG-TS PTS.

```mermaid
flowchart LR
  U["Safari Userscript<br/>(captures .m3u8 + .vtt/.srt)"] -- "POST 127.0.0.1:8788" --> P["airplay-subs Proxy<br/>(rewrites master.m3u8 + syncs PTS)"]
  P -- "Opens native &lt;video&gt; tab on LAN IP" --> S["Safari AirPlay Picker"]
  S -- "AirPlay Video URL" --> TV["AirPlay 2 TV / Apple TV<br/>pulls video + WebVTT over LAN"]
```

## Features

- **Zero Python dependencies** (Python 3.10+ stdlib only; optional `ffmpeg` for lossless `-c copy` remuxing of direct `.mp4` URLs).
- **Automatic MPEG-TS PTS sync**: reads the first 64 KB of segment 0 to extract the starting 90 kHz PES PTS and emits `X-TIMESTAMP-MAP=LOCAL:00:00:00.000,MPEGTS:<pts>` automatically.
- **SRT & WebVTT normalization**: strips BOM and ASS tags, converts SRT commas to WebVTT dots, and supports live `±0.5s / ±2.0s` sync offsets and manual `.srt`/`.vtt` uploads.
- **Multi-stream selector**: captures candidate streams on multi-audio/multi-source pages so you can switch streams from the player page.
- **Hardened by default**:
  - Control and session endpoints (`/`, `/api/*`, `/cast`, `/play/*`) only accept requests from the local host.
  - Session mutation endpoints (`/offset`, `/subtitle`, `/stream`) require a per-session `X-Session-Token`.
  - Upstream fetches verify TLS certificates and block non-public IPs (loopback, RFC1918, link-local/IMDS) including across HTTP redirects, unless `--allow-private-upstream` is passed.
  - Proxied `/variant.m3u8` and `/seg.*` URLs are HMAC-SHA256 signed per process and bound to their session ID.

## Quick Start (macOS + Safari)

### 1. Start the local proxy

Run manually:

```bash
python3 -m airplay_subs
```

Or install as a persistent macOS LaunchAgent (auto-starts on login):

```bash
./scripts/install-macos.sh
# To remove later:
./scripts/uninstall-macos.sh
```

### 2. Enable the Safari Userscript

1. Install the free open-source **[Userscripts](https://apps.apple.com/app/userscripts/id1463298887)** extension from the Mac App Store.
2. Open the **Userscripts** app → **Change Userscripts Directory** → select this repo's `userscripts/` folder.
3. In **Safari → Settings → Extensions**, enable **Userscripts** and allow it on the websites you use.

### 3. Cast with Subtitles

1. Start playing a video in Safari (enable subtitles once in the player so the `.vtt`/`.srt` loads).
2. Click the floating **`📺 AirPlay + Subs`** pill in the top-right corner of the video frame.
3. In the opened player tab, click **AirPlay to TV** and pick your TV.

## CLI Options

| Flag | Default | Description |
| --- | --- | --- |
| `--host` | `0.0.0.0` | Bind address (must be reachable by your AirPlay TV on LAN) |
| `--port` | `8788` | HTTP listen port |
| `--allow-private-upstream` | `false` | Permit upstream media hosted on LAN/private IPs (e.g. Jellyfin/NAS) |
| `--insecure` | `false` | Disable TLS certificate verification for upstream hosts |

## Running Tests

```bash
python3 -m unittest discover -s tests -v
```

## License

MIT — see [LICENSE](LICENSE).
