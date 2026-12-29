"""1080x1920 Short builder: keyless stock media, Ken Burns cuts, captions and voice + music mix.

Visuals come from free APIs that need no key, tried in this order for every scene:
Openverse -> Wikimedia Commons -> NASA -> your own clips in assets/broll -> generated gradient.
Only public-domain, CC0 and CC BY media (plus NASA's library) are used; credits go in the description.
"""
from __future__ import annotations

import hashlib
import html
import json
import logging
import math
import os
import random
import re
import shutil
import subprocess
import time
from dataclasses import asdict, dataclass, field
from datetime import date
from pathlib import Path
from urllib.parse import quote

import requests

import config
from db import Database
from voiceover import Word, background_music

log = logging.getLogger("autopilot.editor")

WIDTH, HEIGHT = 1080, 1920
BIG_W, BIG_H = WIDTH * 3 // 2, HEIGHT * 3 // 2  # working canvas; upscaling stops zoompan jitter
MIN_CUT, TARGET_CUT, MAX_CUT = 2.0, 2.5, 3.0
TAIL = 0.35
VIDEO_EXT = {".mp4", ".mov", ".mkv", ".webm"}
IMAGE_EXT = {".jpg", ".jpeg", ".png", ".webp"}
MOTIONS = ("zoom_in", "pan_right", "zoom_out", "pan_left", "pan_up")
MAX_IMAGE_BYTES = 25 * 1024 * 1024
MAX_VIDEO_BYTES = 80 * 1024 * 1024
SEARCH_TTL_DAYS = 14

OPENVERSE_URL = "https://api.openverse.org/v1/images/"  # api.openverse.engineering redirects here
COMMONS_URL = "https://commons.wikimedia.org/w/api.php"
NASA_SEARCH_URL = "https://images-api.nasa.gov/search"
NASA_ASSET_URL = "https://images-api.nasa.gov/asset/"
# Seconds between calls. Openverse allows anonymous users about 20 a minute and 200 a day.
MIN_INTERVAL = {"openverse": 3.2, "commons": 0.5, "nasa": 0.5}


@dataclass
class Asset:
    """One search result. NASA file URLs are looked up only when the item is actually downloaded."""
    asset_id: str
    provider: str
    kind: str            # "image" or "video"
    url: str = ""
    nasa_id: str = ""
    credit: str = ""     # attribution line, empty when none is required
    license_url: str = ""


@dataclass
class Shot:
    path: Path | None  # None means a generated gradient background
    kind: str          # "video", "image" or "generated"
    asset_id: str
    credit: str = ""
    license_url: str = ""


@dataclass
class RenderResult:
    video_path: Path
    cover_path: Path
    duration: float
    generated_ratio: float
    needs_review: bool = False  # too many gradients or repeats to publish unseen
    credits: list[str] = field(default_factory=list)


def run(cmd: list[str], cwd: Path | None = None) -> None:
    result = subprocess.run(cmd, cwd=cwd, capture_output=True, text=True, errors="replace")
    if result.returncode != 0:
        raise RuntimeError(f"FFmpeg failed ({result.returncode}):\n{result.stderr[-1500:]}")


def ffmpeg_base() -> list[str]:
    return [config.ffmpeg_path(), "-y", "-hide_banner", "-loglevel", "error"]


def encoder_args(final: bool) -> list[str]:
    """Intel Quick Sync on the UHD 620 when it works, otherwise libx264."""
    choice = config.VIDEO_ENCODER
    if choice == "auto":
        probe = subprocess.run(
            [config.ffmpeg_path(), "-hide_banner", "-loglevel", "error", "-f", "lavfi", "-i",
             "color=black:s=1080x1920:d=0.2", "-c:v", "h264_qsv", "-pix_fmt", "nv12", "-f", "null", "-"],
            capture_output=True)
        choice = "h264_qsv" if probe.returncode == 0 else "libx264"
        config.VIDEO_ENCODER = choice
        log.info("Video encoder: %s", choice)
    if choice == "h264_qsv":
        return ["-c:v", "h264_qsv", "-preset", "medium", "-global_quality", "22" if final else "19",
                "-pix_fmt", "nv12"]
    return ["-c:v", "libx264", "-preset", "veryfast", "-crf", "21" if final else "18", "-pix_fmt", "yuv420p"]


# ---------------------------------------------------------------- search parsing
def _plain(value: str, limit: int) -> str:
    """Strip HTML and line breaks from API metadata."""
    text = " ".join(html.unescape(re.sub(r"<[^>]*>", " ", value or "")).split())
    return text[:limit].strip()


def parse_openverse(payload: dict) -> list[Asset]:
    assets = []
    for item in payload.get("results", []):
        licence = str(item.get("license", "")).lower()
        width, height = item.get("width") or 0, item.get("height") or 0
        if licence not in {"cc0", "pdm", "by"} or item.get("mature") or not item.get("url"):
            continue
        if width and height and min(width, height) < 500:
            continue
        credit = license_url = ""
        if licence == "by":
            version = item.get("license_version") or ""
            credit = (f'"{_plain(item.get("title") or "Untitled", 60)}" by '
                      f'{_plain(item.get("creator") or "unknown", 40)} (CC BY {version}) '
                      f'{item.get("foreign_landing_url") or item["url"]}')
            license_url = item.get("license_url") or ""
        assets.append(Asset(f"openverse-{item['id']}", "openverse", "image", item["url"],
                            credit=credit, license_url=license_url))
    return assets


def parse_commons(payload: dict) -> list[Asset]:
    assets = []
    pages = payload.get("query", {}).get("pages", [])
    for page in sorted(pages, key=lambda p: p.get("index", 0)):
        info = (page.get("imageinfo") or [{}])[0]
        meta = info.get("extmetadata", {})
        licence = _plain(meta.get("LicenseShortName", {}).get("value", ""), 40).lower()
        free = licence.startswith(("cc0", "public domain", "pd")) or re.match(r"cc by \d", licence)
        if not free or meta.get("Restrictions", {}).get("value"):
            continue
        if info.get("mime") not in {"image/jpeg", "image/png", "image/webp"}:
            continue
        if min(info.get("width", 0), info.get("height", 0)) < 500:
            continue
        credit = license_url = ""
        if licence.startswith("cc by"):
            title = page.get("title", "").removeprefix("File:").rsplit(".", 1)[0]
            credit = (f'"{_plain(title, 60)}" by '
                      f'{_plain(meta.get("Artist", {}).get("value", "") or "unknown", 40)} '
                      f'({licence.upper()}) https://commons.wikimedia.org/?curid={page["pageid"]}')
            license_url = meta.get("LicenseUrl", {}).get("value", "")
        assets.append(Asset(f"commons-{page['pageid']}", "commons", "image",
                            info.get("thumburl") or info.get("url", ""), credit=credit, license_url=license_url))
    return assets


def parse_nasa(payload: dict) -> list[Asset]:
    assets = []
    for item in payload.get("collection", {}).get("items", []):
        data = (item.get("data") or [{}])[0]
        nasa_id, kind = data.get("nasa_id"), data.get("media_type")
        if not nasa_id or kind not in {"image", "video"}:
            continue
        # A few library items belong to third parties; skip anything that says so.
        notes = " ".join(str(data.get(k, "")) for k in ("description", "photographer", "secondary_creator"))
        if "©" in notes or "copyright" in notes.lower():
            continue
        assets.append(Asset(f"nasa-{nasa_id}", "nasa", kind, nasa_id=nasa_id,
                            credit=f"NASA/{data.get('center') or 'HQ'}: {_plain(data.get('title', ''), 60)}"))
    return assets


def query_variants(keywords: list[str]) -> list[str]:
    """The scene's searches, plus a two-word version because long queries often return nothing."""
    queries = [" ".join(k.split()) for k in keywords if k.strip()]
    if queries and len(queries[0].split()) > 2:
        queries.append(" ".join(queries[0].split()[-2:]))
    return list(dict.fromkeys(queries)) or ["abstract background"]


# ---------------------------------------------------------------- media
class MediaLibrary:
    def __init__(self, db: Database, seed: int) -> None:
        self.rng = random.Random(seed)
        self.recent = db.recent_assets()
        self.used: set[str] = set()
        self.bad: set[str] = set()
        self.searches: dict[tuple[str, str], list[Asset]] = {}
        self.by_scene: dict[int, list[Shot]] = {}
        self.last_used: dict[str, int] = {}
        self.dead: set[str] = set()
        self.failures: dict[str, int] = {}
        self.last_call: dict[str, float] = {}
        self.session = requests.Session()
        self.session.headers["User-Agent"] = config.USER_AGENT

    # -------------------------------------------------- HTTP and caching
    def _get_json(self, provider: str, url: str, params: dict | None = None) -> dict | None:
        if provider in self.dead:
            return None
        wait = MIN_INTERVAL[provider] - (time.monotonic() - self.last_call.get(provider, 0.0))
        if wait > 0:
            time.sleep(wait)
        self.last_call[provider] = time.monotonic()
        try:
            response = self.session.get(url, params=params, timeout=20)
            if response.status_code in {401, 403, 429}:
                log.warning("%s refused the request (HTTP %s); skipping it for this video",
                            provider, response.status_code)
                self.dead.add(provider)
                return None
            response.raise_for_status()
            payload = response.json()
            self.failures[provider] = 0
            return payload
        except (requests.RequestException, ValueError) as exc:
            log.warning("%s request failed: %s", provider, type(exc).__name__)
            self.failures[provider] = self.failures.get(provider, 0) + 1
            if self.failures[provider] >= 3:
                self.dead.add(provider)
            return None

    def _search(self, provider: str, query: str) -> list[Asset]:
        key = (provider, query.lower())
        if key in self.searches:
            return self.searches[key]
        digest = hashlib.sha256("|".join(key).encode()).hexdigest()[:24]
        cache_file = config.CACHE_DIR / "search" / f"{digest}.json"
        try:
            saved = json.loads(cache_file.read_text(encoding="utf-8"))
            # Empty answers expire after a day, useful ones after two weeks.
            ttl = SEARCH_TTL_DAYS if saved else 1
            if time.time() - cache_file.stat().st_mtime < ttl * 86400:
                self.searches[key] = [Asset(**a) for a in saved]
                return self.searches[key]
        except (OSError, ValueError, TypeError):
            pass

        if provider == "openverse":
            payload = self._get_json(provider, OPENVERSE_URL, {
                "q": query, "page": 1, "page_size": 5, "license": "cc0,pdm,by", "mature": "false"})
            parse = parse_openverse
        elif provider == "commons":
            payload = self._get_json(provider, COMMONS_URL, {
                "action": "query", "format": "json", "formatversion": 2, "generator": "search",
                "gsrsearch": f"{query} filetype:bitmap", "gsrnamespace": 6, "gsrlimit": 8, "prop": "imageinfo",
                "iiprop": "url|size|mime|extmetadata", "iiurlwidth": 1920})  # 1920 is a standard thumb size
            parse = parse_commons
        else:
            payload = self._get_json(provider, NASA_SEARCH_URL,
                                     {"q": query, "media_type": "image,video", "page_size": 8})
            parse = parse_nasa

        if payload is None:  # failed, so do not cache: try again next run
            self.searches[key] = []
            return []
        try:
            assets = parse(payload)
        except (AttributeError, KeyError, TypeError) as exc:
            log.warning("Unexpected %s reply: %s", provider, exc)
            assets = []
        cache_file.parent.mkdir(parents=True, exist_ok=True)
        cache_file.write_text(json.dumps([asdict(a) for a in assets]), encoding="utf-8")
        self.searches[key] = assets
        return assets

    def _nasa_file(self, asset: Asset) -> str:
        payload = self._get_json("nasa", NASA_ASSET_URL + quote(asset.nasa_id, safe=""))
        hrefs = [i.get("href", "") for i in (payload or {}).get("collection", {}).get("items", [])]
        wanted = (("~medium.mp4", "~mobile.mp4", "~small.mp4") if asset.kind == "video"
                  else ("~large.jpg", "~medium.jpg", "~orig.jpg", "~orig.png"))
        for suffix in wanted:
            for href in hrefs:
                if href.lower().endswith(suffix):
                    return href.replace("http://", "https://", 1).replace(" ", "%20")
        return ""

    def _download(self, asset: Asset) -> Path | None:
        folder = config.CACHE_DIR
        stem = f"{asset.provider}-{hashlib.sha256(asset.asset_id.encode()).hexdigest()[:20]}"
        suffix = ".mp4" if asset.kind == "video" else ".img"  # FFmpeg detects the image type itself
        target = folder / (stem + suffix)
        if target.exists() and target.stat().st_size > 0:
            os.utime(target)  # keep reused files out of the cache clean-up
            return target
        url = self._nasa_file(asset) if asset.provider == "nasa" else asset.url
        if not url.startswith("https://"):
            return None
        limit = MAX_VIDEO_BYTES if asset.kind == "video" else MAX_IMAGE_BYTES
        partial = folder / (stem + ".part")
        try:
            with self.session.get(url, stream=True, timeout=(15, 60)) as response:
                response.raise_for_status()
                if "text/html" in response.headers.get("Content-Type", ""):
                    raise ValueError("got a web page instead of media")
                size = 0
                with open(partial, "wb") as handle:
                    for chunk in response.iter_content(1 << 18):
                        size += len(chunk)
                        if size > limit:
                            raise ValueError("file too large")
                        handle.write(chunk)
            if size == 0:
                raise ValueError("empty file")
            partial.replace(target)
            return target
        except (requests.RequestException, ValueError, OSError) as exc:
            log.warning("Download from %s failed: %s", asset.provider, str(exc)[:150])
            partial.unlink(missing_ok=True)
            return None

    # -------------------------------------------------- choosing
    def _fetch(self, queries: list[str], allow_recent: bool) -> Shot | None:
        for provider in ("openverse", "commons", "nasa"):
            for query in queries:
                pool = [a for a in self._search(provider, query)
                        if a.asset_id not in self.used | self.bad
                        and (allow_recent or a.asset_id not in self.recent)]
                for asset in pool:
                    path = self._download(asset)
                    if path:
                        self.used.add(asset.asset_id)
                        return Shot(path, asset.kind, asset.asset_id, asset.credit, asset.license_url)
                    self.bad.add(asset.asset_id)
        return None

    def _local(self) -> Shot | None:
        files = [p for p in config.BROLL_DIR.rglob("*") if p.suffix.lower() in VIDEO_EXT | IMAGE_EXT]
        if not files:
            return None
        pool = [p for p in files if f"local-{p.name}" not in self.used] or files
        path = self.rng.choice(pool)
        self.used.add(f"local-{path.name}")
        return Shot(path, "video" if path.suffix.lower() in VIDEO_EXT else "image", f"local-{path.name}")

    def pick(self, keywords: list[str], scene: int, index: int) -> Shot:
        queries = query_variants(keywords)
        shot = self._fetch(queries, allow_recent=False) or self._fetch(queries, allow_recent=True) or self._local()
        if shot:
            self.by_scene.setdefault(scene, []).append(shot)
        else:  # a repeated picture with a new camera move beats a blank background
            earlier = self.by_scene.get(scene) or [s for shots in self.by_scene.values() for s in shots]
            if not earlier:
                return Shot(None, "generated", f"generated-{index}")
            shot = min(earlier, key=lambda s: self.last_used.get(s.asset_id, -1))
        self.last_used[shot.asset_id] = index
        return shot

    def reject(self, shot: Shot) -> None:
        """Forget a file FFmpeg could not read."""
        self.bad.add(shot.asset_id)
        for shots in self.by_scene.values():
            shots[:] = [s for s in shots if s.asset_id != shot.asset_id]
        if shot.path and shot.path.parent == config.CACHE_DIR:
            shot.path.unlink(missing_ok=True)


def clean_cache(max_age_days: int = 30) -> None:
    cutoff = time.time() - max_age_days * 86400
    for path in config.CACHE_DIR.rglob("*"):
        if path.is_file() and path.stat().st_mtime < cutoff:
            path.unlink(missing_ok=True)


# ---------------------------------------------------------------- shots
def plan_cuts(words: list[Word], scene_count: int, duration: float) -> list[tuple[int, int, int]]:
    """Return (scene, first_frame, end_frame) cuts of 2-3 seconds, nudged onto word starts."""
    total = duration + TAIL
    count = max(1, round(total / TARGET_CUT), math.ceil(total / MAX_CUT))
    step = total / count
    slack = max(0.0, min(0.2, (MAX_CUT - step) / 2, (step - MIN_CUT) / 2))
    marks = [0.0]
    for i in range(1, count):
        ideal = i * step
        near = min((w.start for w in words), key=lambda s: abs(s - ideal), default=ideal)
        marks.append(near if abs(near - ideal) <= slack else ideal)
    marks.append(total)
    cuts = []
    for start, end in zip(marks, marks[1:]):
        middle = (start + end) / 2
        scene = max((w.scene for w in words if w.start <= middle), default=0)
        cuts.append((min(scene, scene_count - 1), round(start * config.FPS), round(end * config.FPS)))
    return cuts


def motion_filter(motion: str, frames: int) -> str:
    progress = f"on/{max(1, frames - 1)}"
    zoom, x, y = "1.14", "(iw-iw/zoom)/2", "(ih-ih/zoom)/2"
    if motion == "zoom_in":
        zoom = f"1.02+0.13*{progress}"
    elif motion == "zoom_out":
        zoom = f"1.15-0.13*{progress}"
    elif motion == "pan_right":
        x = f"(iw-iw/zoom)*{progress}"
    elif motion == "pan_left":
        x = f"(iw-iw/zoom)*(1-{progress})"
    elif motion == "pan_up":
        y = f"(ih-ih/zoom)*(1-{progress})"
    return (f"fps={config.FPS},scale={BIG_W}:{BIG_H}:force_original_aspect_ratio=increase,"
            f"crop={BIG_W}:{BIG_H},setsar=1,"
            f"zoompan=z='{zoom}':x='{x}':y='{y}':d=1:s={WIDTH}x{HEIGHT}:fps={config.FPS}")


def prepare_still(source: Path, out: Path) -> None:
    """Turn any photo into a 9:16 still. Wide photos sit on a blurred copy instead of losing their sides."""
    probe = subprocess.run(
        [config.ffprobe_path(), "-v", "error", "-select_streams", "v:0", "-show_entries", "stream=width,height",
         "-of", "csv=p=0:s=x", str(source)], capture_output=True, text=True)
    try:
        width, height = (int(v) for v in probe.stdout.strip().splitlines()[0].split("x")[:2])
    except (ValueError, IndexError) as exc:
        raise RuntimeError(f"Unreadable image {source.name}") from exc
    if width / max(1, height) > 0.8:
        graph = (f"[0:v]format=rgb24,split[a][b];"
                 f"[a]scale=270:480:force_original_aspect_ratio=increase,crop=270:480,boxblur=8:2,"
                 f"eq=brightness=-0.18,scale={BIG_W}:{BIG_H}[bg];"
                 f"[b]crop='min(iw,ih*4/5)':ih,scale={BIG_W}:-2:flags=lanczos[fg];"
                 f"[bg][fg]overlay=(W-w)/2:(H-h)/2,setsar=1[v]")
    else:
        graph = (f"[0:v]format=rgb24,scale={BIG_W}:{BIG_H}:force_original_aspect_ratio=increase:flags=lanczos,"
                 f"crop={BIG_W}:{BIG_H},setsar=1[v]")
    run([*ffmpeg_base(), "-i", str(source), "-filter_complex", graph, "-map", "[v]", "-frames:v", "1",
         "-q:v", "2", str(out)])


def render_cut(shot: Shot, frames: int, motion: str, out: Path, rng: random.Random) -> None:
    seconds = frames / config.FPS
    cmd = ffmpeg_base()
    if shot.kind == "video":
        try:
            probe = subprocess.run(
                [config.ffprobe_path(), "-v", "error", "-show_entries", "format=duration", "-of", "csv=p=0",
                 str(shot.path)], capture_output=True, text=True, check=True)
            spare = float(probe.stdout.strip()) - seconds - 0.5
        except (subprocess.CalledProcessError, ValueError):
            spare = 0.0
        if spare > 0:
            cmd += ["-ss", f"{rng.uniform(0, spare):.2f}"]
        cmd += ["-stream_loop", "-1", "-i", str(shot.path)]
    else:
        still = out.with_suffix(".jpg")
        prepare_still(shot.path, still)
        cmd += ["-loop", "1", "-framerate", str(config.FPS), "-i", str(still)]
    cmd += ["-vf", motion_filter(motion, frames), "-frames:v", str(frames), "-an",
            *encoder_args(final=False), str(out)]
    run(cmd)


def render_gradient(frames: int, out: Path, rng: random.Random) -> None:
    """Dark animated gradient; a flat dark colour if this FFmpeg build lacks the gradients source."""
    seconds = frames / config.FPS + 1
    c0, c1 = rng.choice([("0x0b1620", "0x1f4050"), ("0x12122a", "0x3a2466"), ("0x071f18", "0x14503c"),
                         ("0x1a0f14", "0x4a1f33")])
    sources = [f"gradients=s={WIDTH}x{HEIGHT}:c0={c0}:c1={c1}:speed=0.02:r={config.FPS}:d={seconds:.2f}"
               f":seed={rng.randrange(1, 100000)}",
               f"color=c={c0}:s={WIDTH}x{HEIGHT}:r={config.FPS}:d={seconds:.2f}"]
    for i, source in enumerate(sources):
        try:
            run([*ffmpeg_base(), "-f", "lavfi", "-i", source, "-frames:v", str(frames), "-an",
                 *encoder_args(final=False), str(out)])
            return
        except RuntimeError:
            if i == len(sources) - 1:
                raise


# ---------------------------------------------------------------- captions
def ass_time(seconds: float) -> str:
    cs = max(0, round(seconds * 100))
    return f"{cs // 360000}:{cs // 6000 % 60:02d}:{cs // 100 % 60:02d}.{cs % 100:02d}"


def ass_escape(text: str) -> str:
    return text.replace("\\", "/").replace("{", "(").replace("}", ")").replace("\n", " ")


def chunk_words(words: list[Word], max_words: int = 3, max_chars: int = 14) -> list[list[Word]]:
    chunks: list[list[Word]] = []
    current: list[Word] = []
    for word in words:
        length = sum(len(w.text) + 1 for w in current) + len(word.text)
        if current and (len(current) >= max_words or length > max_chars or word.scene != current[-1].scene):
            chunks.append(current)
            current = []
        current.append(word)
        if word.text.endswith((".", "!", "?", ",", ":", ";")):
            chunks.append(current)
            current = []
    if current:
        chunks.append(current)
    return chunks


def build_ass(words: list[Word], emphasis: list[list[str]], cover_text: str, duration: float,
              out: Path, accent: str) -> None:
    """Word-by-word animated captions. `accent` is an ASS BGR colour."""
    header = f"""[Script Info]
ScriptType: v4.00+
PlayResX: {WIDTH}
PlayResY: {HEIGHT}
WrapStyle: 0
ScaledBorderAndShadow: yes

[V4+ Styles]
Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding
Style: Caption,{config.CAPTION_FONT},98,&H00FFFFFF,&H00FFFFFF,&H00000000,&H80000000,-1,0,0,0,100,100,0,0,1,8,3,2,90,90,520,1
Style: Cover,{config.CAPTION_FONT},104,{accent},&H00FFFFFF,&H00000000,&H80000000,-1,0,0,0,100,100,0,0,1,10,4,8,80,80,300,1

[Events]
Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text
"""
    events = []
    if cover_text:
        events.append(f"Dialogue: 1,{ass_time(0)},{ass_time(min(2.2, duration))},Cover,,0,0,0,,"
                      f"{{\\fad(0,180)}}{ass_escape(cover_text.upper())}")
    keywords = [{"".join(filter(str.isalnum, k.lower())) for phrase in group for k in phrase.split()}
                for group in emphasis]
    chunks = chunk_words(words)
    for c, chunk in enumerate(chunks):
        next_start = chunks[c + 1][0].start if c + 1 < len(chunks) else duration
        chunk_end = min(next_start, chunk[-1].end + 0.35)
        for i, active in enumerate(chunk):
            start = chunk[0].start if i == 0 else active.start
            end = chunk[i + 1].start if i + 1 < len(chunk) else chunk_end
            if end - start < 0.01:
                continue
            parts = []
            for j, word in enumerate(chunk):
                text = ass_escape(word.text.upper().rstrip(".,;:"))
                is_key = "".join(filter(str.isalnum, word.text.lower())) in keywords[word.scene]
                color = accent if (is_key or j == i) else "&H00FFFFFF"
                pop = "\\t(0,90,\\fscx112\\fscy112)" if j == i else ""
                parts.append(f"{{\\1c{color}&\\fscx100\\fscy100{pop}}}{text}")
            line = " ".join(parts)
            if i == 0:
                line = "{\\fad(70,0)}" + line
            events.append(f"Dialogue: 0,{ass_time(start)},{ass_time(end)},Caption,,0,0,0,,{line}")
    out.write_text(header + "\n".join(events) + "\n", encoding="utf-8")


# ---------------------------------------------------------------- assembly
def output_path() -> Path:
    base = config.OUTPUT_DIR / f"short_{date.today():%Y%m%d}.mp4"
    n = 2
    while base.exists():
        base = config.OUTPUT_DIR / f"short_{date.today():%Y%m%d}_{n}.mp4"
        n += 1
    return base


def build_credits(shots: list[Shot]) -> list[str]:
    """Attribution lines for the description: one per CC BY or NASA item, then the licence links."""
    credits = list(dict.fromkeys(s.credit for s in shots if s.credit))
    links = list(dict.fromkeys(s.license_url for s in shots if s.license_url))
    if links:
        credits.append("Licences (images cropped and animated): " + " ".join(links))
    return credits


# ---------------------------------------------------------------- assembly
def output_path() -> Path:
    base = config.OUTPUT_DIR / f"short_{date.today():%Y%m%d}.mp4"
    n = 2
    while base.exists():
        base = config.OUTPUT_DIR / f"short_{date.today():%Y%m%d}_{n}.mp4"
        n += 1
    return base


def final_mix(work: Path, voice: Path, music: Path | None, duration: float, out: Path) -> None:
    total = duration + TAIL
    fonts = ":fontsdir=fonts" if (work / "fonts").is_dir() else ""
    video = f"[0:v]eq=contrast=1.06:saturation=1.12:brightness=-0.02,vignette=PI/5,ass=captions.ass{fonts}[v]"
    cmd = [*ffmpeg_base(), "-f", "concat", "-safe", "0", "-i", "cuts.txt", "-i", str(voice.resolve())]
    # Voice and music are levelled to the same loudness first, so MUSIC_VOLUME is a true ratio.
    level = "loudnorm=I=-16:TP=-1.5:LRA=11,aresample=48000,aformat=sample_rates=48000:channel_layouts=stereo"
    voice_chain = f"[1:a]{level},apad,atrim=0:{total:.3f}"
    master = "loudnorm=I=-14:TP=-1.5:LRA=11,aresample=48000[a]"
    if music:
        cmd += ["-stream_loop", "-1", "-i", str(music.resolve())]
        audio = (f"{voice_chain}[vo];"
                 f"[2:a]{level},volume={config.MUSIC_VOLUME},atrim=0:{total:.3f},"
                 f"afade=t=out:st={max(0.0, total - 1.0):.3f}:d=1[bg];"
                 f"[vo][bg]amix=inputs=2:duration=first:normalize=0,{master}")
    else:
        audio = f"{voice_chain},{master}"
    cmd += ["-filter_complex", f"{video};{audio}", "-map", "[v]", "-map", "[a]", "-r", str(config.FPS),
            *encoder_args(final=True), "-c:a", "aac", "-b:a", "192k", "-t", f"{total:.3f}",
            "-movflags", "+faststart", str(out.resolve())]
    run(cmd, cwd=work)


def build_short(db: Database, scenes: list[dict], words: list[Word], duration: float, voice: Path,
                cover_text: str, work: Path) -> RenderResult:
    seed = int(hashlib.sha256(f"{date.today()}{scenes[0]['narration']}".encode()).hexdigest()[:12], 16)
    rng = random.Random(seed)
    library = MediaLibrary(db, seed)
    cuts = plan_cuts(words, len(scenes), duration)
    offset = rng.randrange(len(MOTIONS))
    names, rendered, generated = [], [], 0
    for index, (scene, first, end) in enumerate(cuts):
        keywords = scenes[scene]["visual_keywords"]
        name, frames = f"cut_{index:03d}.mp4", end - first
        motion = MOTIONS[(index + offset) % len(MOTIONS)]
        for _ in range(3):  # a corrupt download gets replaced
            shot = library.pick(keywords, scene, index)
            if shot.kind == "generated":
                break
            try:
                render_cut(shot, frames, motion, work / name, rng)
                break
            except RuntimeError as exc:
                log.warning("Bad media %s (%s)", shot.asset_id, str(exc)[-200:])
                library.reject(shot)
        else:
            shot = Shot(None, "generated", f"generated-{index}")
        if shot.kind == "generated":
            render_gradient(frames, work / name, rng)
            generated += 1
        rendered.append(shot)
        names.append(name)
        log.info("Cut %d/%d rendered (%s)", index + 1, len(cuts), shot.asset_id)

    (work / "cuts.txt").write_text("".join(f"file '{n}'\n" for n in names), encoding="utf-8")
    fonts = [p for p in config.FONTS_DIR.glob("*") if p.suffix.lower() in {".ttf", ".otf"}]
    if fonts:
        (work / "fonts").mkdir(exist_ok=True)
        for font in fonts:
            shutil.copy2(font, work / "fonts" / font.name)
    accent = rng.choice(["&H00FFFF", "&H00E5FF", "&H00FFEA"])  # yellow shades (ASS is BGR)
    build_ass(words, [s.get("emphasis", []) for s in scenes], cover_text, duration + TAIL,
              work / "captions.ass", accent)

    out = output_path()
    music = background_music(rng)
    try:
        final_mix(work, voice, music, duration, out)
    except RuntimeError as exc:
        if not music:
            raise
        log.warning("Mix with music failed; rendering voice only (%s)", str(exc)[-200:])
        final_mix(work, voice, None, duration, out)

    cover = out.with_name(out.stem + "_cover.jpg")
    run([*ffmpeg_base(), "-ss", "0.8", "-i", str(out), "-frames:v", "1", "-q:v", "3", str(cover)])
    db.add_assets([a for a in library.used if a.startswith(("openverse-", "commons-", "nasa-"))])
    clean_cache()
    ratio = generated / max(1, len(cuts))
    distinct = len({s.asset_id for s in rendered if s.kind != "generated"})
    return RenderResult(out, cover, duration + TAIL, ratio, ratio > 0.5 or distinct < len(cuts) / 3,
                        build_credits(rendered))
