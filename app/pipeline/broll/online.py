"""ONLINE B-roll, copyright-safe only.

* Pexels + Pixabay stock video (free keys, pasted once in Settings): free for commercial use, no credit needed.
* Wikimedia Commons videos that are PUBLIC DOMAIN or CC0 (no key): nobody owns the copyright.
* NASA Image and Video Library (no key): NASA footage is not copyrighted in the US.
* Openverse photos, CC0 / public-domain mark only (no key), animated with a slow pan.

`broll_license` = "free" uses all of them; "public_domain" uses only the no-copyright sources
(Commons PD/CC0, NASA, Openverse CC0/PDM). Every clip keeps its licence + link so it can be credited."""
from __future__ import annotations

import hashlib
import re
from pathlib import Path
from typing import Callable

import requests

from ...core.paths import CACHE

DL_DIR = CACHE / "broll_online"
DL_DIR.mkdir(parents=True, exist_ok=True)
UA = {"User-Agent": "OnDaGoEditor/2.3 (https://github.com/zzzaib/ondago-editor)"}
SOURCES = ("pexels", "pixabay", "commons", "nasa", "openverse")
# when no vision model ranks the clips: stock video first, then public-domain video, then photos
RANK = {"pexels": 4.3, "pixabay": 4.3, "commons": 4.1, "nasa": 4.0, "openverse": 3.6}
_TAG = re.compile(r"<[^>]+>")


def _relevant(query: str, *texts: str) -> bool:
    """Archive search engines match loosely: keep a result only if a real query word is in its title/description."""
    words = [w for w in re.findall(r"[a-z0-9]+", query.lower()) if len(w) > 3]
    blob = " ".join(texts).lower()
    return not words or any(w in blob or w.rstrip("s") in blob for w in words)


def _pick_file(files: list[dict], target_w: int = 1920) -> dict | None:
    mp4 = [f for f in files if (f.get("file_type") or "video/mp4").endswith("mp4") and f.get("width")]
    if not mp4:
        return None
    good = [f for f in mp4 if f["width"] >= 1280] or mp4
    return min(good, key=lambda f: abs(f["width"] - target_w))


def search_pexels(query: str, key: str, min_dur: float, orientation: str = "landscape", n: int = 6) -> list[dict]:
    r = requests.get("https://api.pexels.com/videos/search", headers={"Authorization": key, **UA},
                     params={"query": query, "per_page": n, "orientation": orientation, "size": "medium"}, timeout=20)
    r.raise_for_status()
    out = []
    for v in r.json().get("videos", []):
        f = _pick_file(v.get("video_files", []))
        if not f or v.get("duration", 0) < min_dur:
            continue
        out.append({"source": "pexels", "id": f"pexels_{v['id']}", "url": f["link"], "preview_url": v.get("image"),
                    "page": v.get("url"), "author": (v.get("user") or {}).get("name", ""), "kind": "video",
                    "license": "Pexels License (free, no credit needed)",
                    "duration": v.get("duration", 0), "query": query, "file_start": 0.0})
    return out


def search_pixabay(query: str, key: str, min_dur: float, n: int = 6) -> list[dict]:
    r = requests.get("https://pixabay.com/api/videos/", headers=UA,
                     params={"key": key, "q": query[:100], "per_page": max(3, n), "safesearch": "true"}, timeout=20)
    r.raise_for_status()
    out = []
    for h in r.json().get("hits", []):
        vids = h.get("videos", {})
        f = next((vids[k] for k in ("large", "medium", "small") if vids.get(k, {}).get("url")), None)
        if not f or h.get("duration", 0) < min_dur:
            continue
        out.append({"source": "pixabay", "id": f"pixabay_{h['id']}", "url": f["url"],
                    "preview_url": f.get("thumbnail") or (vids.get("medium") or {}).get("thumbnail"),
                    "page": h.get("pageURL"), "author": h.get("user", ""), "kind": "video",
                    "license": "Pixabay Content License (free, no credit needed)",
                    "duration": h.get("duration", 0), "query": query, "file_start": 0.0})
    return out


def search_openverse(query: str, n: int = 4) -> list[dict]:
    """Keyless: photos marked CC0 or Public Domain (no copyright, no conditions)."""
    r = requests.get("https://api.openverse.org/v1/images/", headers=UA, timeout=20,
                     params={"q": query[:200], "page_size": max(3, n), "license": "cc0,pdm", "mature": "false"})
    r.raise_for_status()
    out = []
    for h in r.json().get("results", []):
        w = h.get("width") or 0
        if (w and w < 900) or not h.get("url"):
            continue
        lic = f"{(h.get('license') or '').upper()} {h.get('license_version') or ''}".strip()
        out.append({"source": "openverse", "id": f"ov_{h.get('id', '')[:24]}", "url": h["url"],
                    "preview_url": h.get("thumbnail") or h["url"], "page": h.get("foreign_landing_url", ""),
                    "author": h.get("creator") or "unknown", "license": lic.replace("PDM", "Public Domain Mark"),
                    "kind": "image", "duration": 999, "query": query, "file_start": 0.0})
    return out


def _commons_public(meta: dict) -> str:
    """'' unless the Commons file is public domain / CC0 (checked on the machine-readable licence fields)."""
    short = _TAG.sub("", str((meta.get("LicenseShortName") or {}).get("value", ""))).strip()
    lic = str((meta.get("License") or {}).get("value", "")).lower()
    copyrighted = str((meta.get("Copyrighted") or {}).get("value", "")).lower()
    low = short.lower()
    if lic in ("cc0", "pd") or lic.startswith("pd-") or "cc0" in low or "public domain" in low or copyrighted == "false":
        return short or ("CC0" if lic == "cc0" else "Public domain")
    return ""


def search_commons(query: str, min_dur: float, n: int = 4) -> list[dict]:
    """Keyless: Wikimedia Commons videos that are public domain or CC0 (WebM, any size up to 1080p+)."""
    r = requests.get("https://commons.wikimedia.org/w/api.php", headers=UA, timeout=25, params={
        "action": "query", "format": "json", "generator": "search", "gsrsearch": f"{query[:120]} filetype:video",
        "gsrnamespace": 6, "gsrlimit": max(10, n * 4), "prop": "imageinfo", "iiurlwidth": 640,
        "iiprop": "url|size|mime|extmetadata",
        "iiextmetadatafilter": "LicenseShortName|License|Copyrighted|Artist|ImageDescription|ObjectName"})
    r.raise_for_status()
    pages = sorted((r.json().get("query") or {}).get("pages", {}).values(), key=lambda p: p.get("index", 0))
    out = []
    for pg in pages:
        ii = (pg.get("imageinfo") or [{}])[0]
        meta = ii.get("extmetadata") or {}
        lic = _commons_public(meta)
        dur = float(ii.get("duration") or 0)
        if not lic or not ii.get("url") or (ii.get("width") or 0) < 640 or dur < max(2.0, min_dur):
            continue
        if dur > 1200 or (ii.get("size") or 0) > 300e6:  # skip whole documentaries
            continue
        title = pg.get("title", "").replace("File:", "")
        desc = _TAG.sub(" ", str((meta.get("ImageDescription") or {}).get("value", "")))[:400]
        if not _relevant(query, title, desc):
            continue
        artist = _TAG.sub("", str((meta.get("Artist") or {}).get("value", ""))).strip()[:80]
        out.append({"source": "commons", "id": f"commons_{pg.get('pageid')}", "url": ii["url"],
                    "preview_url": ii.get("thumburl", ""), "page": ii.get("descriptionurl", ""),
                    "author": artist or "Wikimedia Commons", "license": lic, "kind": "video", "duration": dur,
                    "query": query, "file_start": min(5.0, max(0.0, (dur - min_dur) * 0.2)),
                    "title": title})
        if len(out) >= n:
            break
    return out


def search_nasa(query: str, min_dur: float, n: int = 3) -> list[dict]:
    """Keyless: NASA Image and Video Library. NASA footage is generally not copyrighted (US government work);
    items credited to someone else are skipped."""
    r = requests.get("https://images-api.nasa.gov/search", headers=UA, timeout=25,
                     params={"q": query[:100], "media_type": "video", "page_size": max(10, n * 4)})
    r.raise_for_status()
    out = []
    for it in (r.json().get("collection") or {}).get("items", []):
        d = (it.get("data") or [{}])[0]
        title, desc = d.get("title", ""), d.get("description", "")
        if not _relevant(query, title, " ".join(d.get("keywords") or []), desc[:300]):
            continue
        if any(k in (d.get("secondary_creator") or d.get("photographer") or "").lower() for k in ("courtesy", "©")):
            continue
        nid = d.get("nasa_id", "")
        prev = next((ln.get("href") for ln in it.get("links") or [] if ln.get("render") == "image"), "")
        out.append({"source": "nasa", "id": "nasa_" + re.sub(r"[^A-Za-z0-9_-]", "_", nid)[:60],
                    "url": "", "manifest": it.get("href", ""), "preview_url": prev,
                    "page": f"https://images.nasa.gov/details/{nid}", "author": d.get("center") or "NASA",
                    "license": "NASA media (public domain)", "kind": "video", "duration": 999,
                    "query": query, "file_start": 2.0, "title": title})
        if len(out) >= n:
            break
    return out


def _nasa_video_url(manifest: str) -> str:
    r = requests.get(manifest.replace("http://", "https://"), headers=UA, timeout=25)
    r.raise_for_status()
    files = [u.replace("http://", "https://") for u in r.json() if isinstance(u, str) and u.lower().endswith(".mp4")]
    for tag in ("~medium.mp4", "~large.mp4", "~orig.mp4", "~mobile.mp4"):  # ~1080p is enough, orig can be huge
        for u in files:
            if u.endswith(tag):
                return u
    if not files:
        raise RuntimeError("NASA item has no MP4")
    return files[0]


_DEAD: dict[str, float] = {}  # source -> time it failed (don't hammer an unreachable site in one edit)


def search(queries: list[str], cfg: dict, min_dur: float, log: Callable[[str], None] = print,
           per_query: int = 3) -> list[dict]:
    import time
    pd_only = cfg.get("broll_license", "free") == "public_domain"
    engines = []
    if not pd_only:
        if cfg.get("pexels_key"):
            engines.append(("pexels", lambda q: search_pexels(q, cfg["pexels_key"], min_dur, n=per_query + 2)))
        if cfg.get("pixabay_key"):
            engines.append(("pixabay", lambda q: search_pixabay(q, cfg["pixabay_key"], min_dur, n=per_query + 2)))
    if cfg.get("broll_public_domain_video", True) or pd_only or not engines:
        engines.append(("commons", lambda q: search_commons(q, min_dur, n=2)))
        engines.append(("nasa", lambda q: search_nasa(q, min_dur, n=1)))
    engines.append(("openverse", lambda q: search_openverse(q, per_query + 2)))
    results: list[dict] = []
    seen = set()
    for q in queries[:3]:
        for name, fn in engines:
            if time.time() - _DEAD.get(name, 0) < 300:
                continue
            if name == "openverse" and len(results) >= per_query * 2:
                continue  # photos only when there aren't enough videos
            try:
                for c in fn(q)[:per_query]:
                    if c["id"] not in seen:
                        seen.add(c["id"])
                        results.append(c)
            except Exception as e:  # noqa: BLE001
                log(f"{name} search failed for '{q}': {e}")
                if isinstance(e, (requests.ConnectionError, requests.Timeout)):
                    _DEAD[name] = time.time()
    return results


def _download(url: str, dest: Path) -> Path:
    if dest.exists() and dest.stat().st_size > 0:
        return dest
    tmp = dest.with_suffix(dest.suffix + ".part")
    with requests.get(url, headers=UA, stream=True, timeout=60) as r:
        r.raise_for_status()
        with open(tmp, "wb") as fh:
            for chunk in r.iter_content(1 << 20):
                fh.write(chunk)
    tmp.replace(dest)
    return dest


def download_preview(c: dict, folder: Path) -> str | None:
    if not c.get("preview_url"):
        return None
    name = hashlib.md5(c["preview_url"].encode()).hexdigest()[:16] + ".jpg"
    try:
        return str(_download(c["preview_url"], folder / name))
    except Exception:
        return None


def download_video(c: dict) -> str:
    ext = Path(c.get("url", "").split("?")[0]).suffix.lower()
    if c.get("kind") == "image":
        return str(_download(c["url"], DL_DIR / f"{c['id']}{ext if ext in ('.jpg', '.jpeg', '.png', '.webp') else '.jpg'}"))
    if c.get("source") == "nasa" and not c.get("url"):
        c["url"] = _nasa_video_url(c["manifest"])
        ext = ".mp4"
    return str(_download(c["url"], DL_DIR / f"{c['id']}{ext if ext in ('.webm', '.ogv', '.mov', '.mp4') else '.mp4'}"))


def has_video_keys(cfg: dict) -> bool:
    return bool(cfg.get("pexels_key") or cfg.get("pixabay_key"))


def available(cfg: dict) -> bool:
    """Online B-roll works without keys (public-domain videos + CC0 photos); a free Pixabay/Pexels key adds
    a lot more stock video."""
    return has_video_keys(cfg) or bool(cfg.get("broll_keyless", True))


def credit_line(s: dict) -> str:
    """'Pixabay - user (Pixabay Content License)' for the description / credits file."""
    who = s.get("credit") or "stock"
    lic = s.get("license", "")
    return f"{s['source'].title() if s['source'] != 'nasa' else 'NASA'} - {who}" + (f" ({lic})" if lic else "")
