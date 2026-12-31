// ==UserScript==
// @name         AirPlay + Subtitles
// @namespace    https://github.com/FaresKi/airplay-subs
// @version      0.1.0
// @description  Captures HLS (.m3u8) / MP4 streams and WebVTT/SRT subtitles (including cross-origin iframes) and opens them in the local AirPlay + Subtitles proxy.
// @match        *://*/*
// @exclude      http://127.0.0.1:8788/*
// @exclude      http://localhost:8788/*
// @exclude      http://10.*:8788/*
// @exclude      http://192.168.*:8788/*
// @exclude      http://172.16.*:8788/*
// @run-at       document-start
// @inject-into  page
// @grant        none
// ==/UserScript==

(function () {
  "use strict";

  if (window.__airplaySubsLoaded) return;
  window.__airplaySubsLoaded = true;

  const PROXY_LOCAL = "http://127.0.0.1:8788";
  const state = {
    streams: new Map(), // url -> { url, score, isMaster, label, seenAt }
    subtitles: new Map(), // key -> { url, text, label, lang, active, seenAt }
    dismissed: false,
    uiMounted: false,
    btnEl: null,
    badgeEl: null,
  };

  function resolveUrl(u) {
    try {
      const abs = new URL(String(u), window.location.href).href;
      if (!abs.startsWith("http://") && !abs.startsWith("https://")) return null;
      if (abs.startsWith(PROXY_LOCAL)) return null;
      return abs;
    } catch (_) {
      return null;
    }
  }

  function guessLabelFromUrl(u) {
    try {
      const parsed = new URL(u);
      const audioParam = parsed.searchParams.get("audio") || parsed.searchParams.get("lang");
      const tail = decodeURIComponent(parsed.pathname.split("/").pop() || "")
        .replace(/\.(vtt|srt|txt|m3u8|mp4)$/i, "")
        .replace(/[_-]+/g, " ")
        .trim();
      if (audioParam) return `${tail || "stream"} (audio=${audioParam})`;
      if (tail && tail.length <= 36) return tail;
    } catch (_) {}
    return "Subtitles";
  }

  function guessLang(label, url) {
    const s = ((label || "") + " " + (url || "")).toLowerCase();
    if (/\b(fr|fre|fra|french|fran[cç]ais)\b/.test(s)) return "fr";
    if (/\b(en|eng|english)\b/.test(s)) return "en";
    if (/\b(es|spa|spanish|espa[nñ]ol)\b/.test(s)) return "es";
    if (/\b(ar|ara|arabic)\b/.test(s)) return "ar";
    if (/\b(de|ger|deu|german)\b/.test(s)) return "de";
    if (/\b(it|ita|italian)\b/.test(s)) return "it";
    if (/\b(pt|por|portuguese)\b/.test(s)) return "pt";
    return "en";
  }

  function audioPenalty(url) {
    try {
      const parsed = new URL(url);
      const audio = (parsed.searchParams.get("audio") || parsed.searchParams.get("lang") || "").toLowerCase();
      if (audio && !/^(en|eng|english|orig|original|default|und)$/.test(audio)) {
        return -15;
      }
    } catch (_) {}
    return 0;
  }

  function recordStream(rawUrl, baseScore, isMaster) {
    const url = resolveUrl(rawUrl);
    if (!url) return;
    const score = baseScore + audioPenalty(url);
    const prev = state.streams.get(url);
    const label = (isMaster ? "[Master] " : "") + guessLabelFromUrl(url);
    if (!prev || score > prev.score || (isMaster && !prev.isMaster)) {
      state.streams.set(url, {
        url,
        score,
        isMaster: Boolean(isMaster || (prev && prev.isMaster)),
        label,
        seenAt: prev ? prev.seenAt : Date.now(),
      });
      scheduleUiRefresh();
    }
  }

  function recordSubtitle(opts) {
    const url = opts.url ? resolveUrl(opts.url) : "";
    const text = typeof opts.text === "string" ? opts.text : "";
    if (!url && !text.trim()) return;
    const key = url || ("inline:" + (opts.label || "sub") + ":" + text.slice(0, 80));
    const prev = state.subtitles.get(key);
    const label = opts.label || (prev && prev.label) || (url ? guessLabelFromUrl(url) : "Subtitles");
    const lang = opts.lang || (prev && prev.lang) || guessLang(label, url);
    state.subtitles.set(key, {
      url: url || (prev && prev.url) || "",
      text: text || (prev && prev.text) || "",
      label,
      lang,
      active: Boolean(opts.active || (prev && prev.active)),
      seenAt: Date.now(),
    });
    scheduleUiRefresh();
  }

  function inspectUrlString(rawUrl) {
    const url = resolveUrl(rawUrl);
    if (!url) return;
    const low = url.toLowerCase();
    if (/\.m3u8(\?|$|#)/.test(low) || /[?&](?:url|src|file)=[^&]*\.m3u8/i.test(low)) {
      const score = /master/.test(low) ? 75 : 55;
      recordStream(url, score, false);
    } else if (/\.mp4(\?|$|#)/.test(low) && !/thumb|preview|sprite|poster/.test(low)) {
      recordStream(url, 30, false);
    } else if (/\.(vtt|srt)(\?|$|#)/.test(low)) {
      recordSubtitle({ url, label: guessLabelFromUrl(url) });
    }
  }

  const SRT_HEAD_RE = /^\s*(?:\ufeff)?\d+\s*\r?\n\s*\d{1,2}:\d{2}:\d{2}[.,]\d{1,3}\s*-->/;

  function inspectResponseText(rawUrl, text) {
    if (!text || typeof text !== "string") return;
    const head = text.slice(0, 512).replace(/^\ufeff/, "").trimStart();
    if (head.startsWith("#EXTM3U")) {
      const isMaster = text.includes("#EXT-X-STREAM-INF");
      recordStream(rawUrl, isMaster ? 100 : 65, isMaster);
      return;
    }
    if (head.startsWith("WEBVTT") || SRT_HEAD_RE.test(head)) {
      recordSubtitle({ url: rawUrl, text });
    }
  }

  // 1. Hook window.fetch
  const origFetch = window.fetch;
  if (typeof origFetch === "function") {
    window.fetch = function (input) {
      const reqUrl = typeof input === "string" ? input : (input && input.url) || "";
      if (reqUrl) inspectUrlString(reqUrl);
      const p = origFetch.apply(this, arguments);
      p.then((res) => {
        try {
          if (!res || !res.ok) return;
          const finalUrl = res.url || reqUrl;
          if (finalUrl) inspectUrlString(finalUrl);
          const ct = (res.headers && res.headers.get("content-type") || "").toLowerCase();
          const cl = parseInt((res.headers && res.headers.get("content-length")) || "0", 10);
          if (cl > 2 * 1024 * 1024) return;
          const looksText =
            !ct ||
            ct.includes("mpegurl") ||
            ct.includes("vtt") ||
            ct.includes("srt") ||
            ct.includes("subrip") ||
            ct.includes("text/") ||
            ct.includes("application/octet-stream");
          const looksMediaUrl =
            /\.(m3u8|vtt|srt|txt)(\?|$|#)/i.test(finalUrl || "") ||
            /m3u8|sub|caption|playlist|master/i.test(finalUrl || "");
          if (looksText || looksMediaUrl) {
            res.clone().text().then((txt) => inspectResponseText(finalUrl, txt)).catch(() => {});
          }
        } catch (_) {}
      }).catch(() => {});
      return p;
    };
  }

  // 2. Hook XMLHttpRequest
  const origOpen = XMLHttpRequest.prototype.open;
  const origSend = XMLHttpRequest.prototype.send;
  XMLHttpRequest.prototype.open = function (method, url) {
    this.__apUrl = url;
    if (url) inspectUrlString(url);
    return origOpen.apply(this, arguments);
  };
  XMLHttpRequest.prototype.send = function () {
    this.addEventListener("load", function () {
      try {
        const finalUrl = this.responseURL || this.__apUrl || "";
        if (finalUrl) inspectUrlString(finalUrl);
        if ((this.responseType === "" || this.responseType === "text") && typeof this.responseText === "string") {
          if (this.responseText.length < 2 * 1024 * 1024) {
            inspectResponseText(finalUrl, this.responseText);
          }
        }
      } catch (_) {}
    });
    return origSend.apply(this, arguments);
  };

  function fmtVttTime(sec) {
    if (!Number.isFinite(sec) || sec < 0) sec = 0;
    const ms = Math.round(sec * 1000);
    const h = Math.floor(ms / 3600000);
    const m = Math.floor((ms % 3600000) / 60000);
    const s = Math.floor((ms % 60000) / 1000);
    const r = ms % 1000;
    return (
      String(h).padStart(2, "0") + ":" +
      String(m).padStart(2, "0") + ":" +
      String(s).padStart(2, "0") + "." +
      String(r).padStart(3, "0")
    );
  }

  function scanDomMedia() {
    document.querySelectorAll("video").forEach((v) => {
      if (v.currentSrc) inspectUrlString(v.currentSrc);
      if (v.src) inspectUrlString(v.src);
      v.querySelectorAll("source").forEach((s) => {
        if (s.src) inspectUrlString(s.src);
      });
      v.querySelectorAll("track").forEach((t) => {
        const kind = (t.kind || "").toLowerCase();
        if (t.src && (!kind || kind === "subtitles" || kind === "captions")) {
          recordSubtitle({
            url: t.src,
            label: t.label || guessLabelFromUrl(t.src),
            lang: t.srclang || "",
            active: t.track && t.track.mode === "showing",
          });
        }
      });
      if (v.textTracks) {
        for (let i = 0; i < v.textTracks.length; i++) {
          const tr = v.textTracks[i];
          if (tr.kind !== "subtitles" && tr.kind !== "captions") continue;
          const cues = tr.cues;
          if (cues && cues.length > 0) {
            const lines = ["WEBVTT", ""];
            for (let j = 0; j < cues.length; j++) {
              const c = cues[j];
              if (typeof c.text === "string" && c.text.trim()) {
                lines.push(`${fmtVttTime(c.startTime)} --> ${fmtVttTime(c.endTime)}`);
                lines.push(c.text.trim());
                lines.push("");
              }
            }
            if (lines.length > 2) {
              recordSubtitle({
                label: tr.label || "Player Subtitles",
                lang: tr.language || "en",
                text: lines.join("\n"),
                active: tr.mode === "showing",
              });
            }
          }
        }
      }
    });

    try {
      const entries = performance.getEntriesByType("resource") || [];
      for (let i = 0; i < entries.length; i++) {
        if (entries[i] && entries[i].name) inspectUrlString(entries[i].name);
      }
    } catch (_) {}
  }

  function sortedStreams() {
    scanDomMedia();
    return Array.from(state.streams.values()).sort((a, b) => {
      if (a.score !== b.score) return b.score - a.score;
      // Prefer earliest-loaded stream on ties (typically default audio/language)
      return a.seenAt - b.seenAt;
    });
  }

  function collectSubtitles() {
    const arr = Array.from(state.subtitles.values());
    arr.sort((a, b) => {
      if (a.active !== b.active) return a.active ? -1 : 1;
      const aHasText = a.text ? 1 : 0;
      const bHasText = b.text ? 1 : 0;
      if (aHasText !== bHasText) return bHasText - aHasText;
      return b.seenAt - a.seenAt;
    });
    return arr.slice(0, 8).map((s) => ({
      label: s.label,
      lang: s.lang,
      url: s.url,
      text: s.text,
    }));
  }

  function b64uJson(obj) {
    const bytes = new TextEncoder().encode(JSON.stringify(obj));
    let bin = "";
    for (let i = 0; i < bytes.length; i++) bin += String.fromCharCode(bytes[i]);
    return btoa(bin).replace(/\+/g, "-").replace(/\//g, "_").replace(/=+$/, "");
  }

  async function castNow() {
    const candidates = sortedStreams();
    if (!candidates.length) {
      updateStatus("No stream yet — press Play");
      return;
    }
    const best = candidates[0];
    const subs = collectSubtitles();
    const title = (document.title || window.location.hostname || "AirPlay Video").trim().slice(0, 100);

    document.querySelectorAll("video").forEach((v) => {
      try { v.pause(); } catch (_) {}
    });

    const fullPayload = {
      streamUrl: best.url,
      candidateStreams: candidates.slice(0, 8).map((c) => ({ url: c.url, label: c.label })),
      subtitles: subs,
      referer: window.location.href,
      origin: window.location.origin,
      userAgent: navigator.userAgent,
      title,
    };

    updateStatus("Sending…");
    try {
      const res = await origFetch(`${PROXY_LOCAL}/api/sessions`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(fullPayload),
      });
      const data = await res.json();
      if (data && data.ok && data.playUrl) {
        updateStatus("Opening…");
        window.open(data.playUrl, "_blank", "noopener");
        setTimeout(() => scheduleUiRefresh(), 1500);
        return;
      }
    } catch (_) {}

    const compactPayload = {
      streamUrl: best.url,
      candidateStreams: candidates.slice(0, 4).map((c) => ({ url: c.url, label: c.label })),
      subtitles: subs.map((s) => ({
        label: s.label,
        lang: s.lang,
        url: s.url,
        text: !s.url && s.text && s.text.length < 16000 ? s.text : "",
      })),
      referer: window.location.href,
      origin: window.location.origin,
      title,
    };
    const token = b64uJson(compactPayload);
    window.open(`${PROXY_LOCAL}/cast?p=${encodeURIComponent(token)}`, "_blank", "noopener");
    setTimeout(() => scheduleUiRefresh(), 1500);
  }

  function updateStatus(msg) {
    if (state.badgeEl) state.badgeEl.textContent = msg;
  }

  function mountUi() {
    if (state.uiMounted || state.dismissed || !document.body) return;
    if (window.innerWidth < 260 || window.innerHeight < 140) return;

    const host = document.createElement("div");
    host.id = "airplay-subs-host";
    host.style.cssText =
      "position:fixed;top:12px;right:12px;z-index:2147483647;pointer-events:auto;";
    const shadow = host.attachShadow({ mode: "closed" });
    shadow.innerHTML = `
      <style>
        .pill {
          display: inline-flex; align-items: center; gap: 6px;
          background: rgba(15, 23, 42, 0.86); color: #f8fafc;
          border: 1px solid rgba(56, 189, 248, 0.55);
          border-radius: 999px; padding: 6px 11px;
          font: 600 12px/1 -apple-system, BlinkMacSystemFont, system-ui, sans-serif;
          backdrop-filter: blur(8px); -webkit-backdrop-filter: blur(8px);
          box-shadow: 0 4px 14px rgba(0,0,0,0.45);
          opacity: 0.45; transition: opacity 0.15s ease, transform 0.1s ease;
          cursor: pointer; user-select: none;
        }
        .pill:hover { opacity: 1; }
        .pill:active { transform: scale(0.96); }
        .badge {
          background: rgba(56, 189, 248, 0.2); color: #7dd3fc;
          border-radius: 999px; padding: 2px 6px; font-size: 11px;
        }
        .close { margin-left: 2px; opacity: 0.65; padding: 0 3px; font-size: 13px; }
        .close:hover { opacity: 1; color: #f87171; }
      </style>
      <div class="pill" id="apBtn" title="Send video + subtitles to local AirPlay HLS proxy">
        <span>📺 AirPlay + Subs</span>
        <span class="badge" id="apBadge"></span>
        <span class="close" id="apClose" title="Hide">×</span>
      </div>
    `;
    const btn = shadow.getElementById("apBtn");
    const badge = shadow.getElementById("apBadge");
    const closeBtn = shadow.getElementById("apClose");

    btn.addEventListener("click", (e) => {
      e.stopPropagation();
      if (e.target === closeBtn) {
        state.dismissed = true;
        host.remove();
        return;
      }
      castNow();
    });

    document.body.appendChild(host);
    state.uiMounted = true;
    state.btnEl = btn;
    state.badgeEl = badge;
  }

  let refreshTimer = null;
  function scheduleUiRefresh() {
    if (refreshTimer) return;
    refreshTimer = setTimeout(() => {
      refreshTimer = null;
      if (state.dismissed) return;
      const hasVideo = document.querySelector("video") !== null;
      if (state.streams.size === 0 && !hasVideo) return;
      mountUi();
      if (state.badgeEl) {
        const sCount = state.subtitles.size;
        const hasStream = state.streams.size > 0;
        if (!hasStream) state.badgeEl.textContent = "play video";
        else if (sCount > 0) state.badgeEl.textContent = `${sCount} sub${sCount > 1 ? "s" : ""}`;
        else state.badgeEl.textContent = "HLS ready";
      }
    }, 150);
  }

  window.addEventListener("DOMContentLoaded", () => {
    scanDomMedia();
    scheduleUiRefresh();
    if (document.body) {
      const mo = new MutationObserver(() => {
        if (!state.dismissed && document.querySelector("video")) {
          scanDomMedia();
          scheduleUiRefresh();
        }
      });
      mo.observe(document.body, { childList: true, subtree: true });
    }
  });
})();
