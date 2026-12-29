"""Auto-Niche Discovery: scans Shorts and trend data, scores faceless niches, selects and pivots."""
from __future__ import annotations

import logging
import math
import re
import statistics
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone
from typing import Any

import requests

import config
from db import Database, now_iso

log = logging.getLogger("autopilot.niche")

# stock / replay / safety are editorial starting estimates (0-1); live data adjusts them.
NICHES: dict[str, dict[str, Any]] = {
    "ai_tech": {
        "name": "AI/Tech Hacks", "category_id": "28",
        "queries": ["AI tools tips shorts", "tech hacks shorts"],
        "keywords": ["ai", "chatgpt", "gemini", "claude", "app", "tech", "iphone", "android", "robot", "software"],
        "visuals": ["person typing laptop", "smartphone screen", "server room", "futuristic technology"],
        "stock": 0.80, "replay": 0.60, "safety": 0.85,
        "guardrail": "Only name features you are sure exist. No piracy, hacking into accounts or cheating."},
    "psychology": {
        "name": "Psychology/Human Behavior", "category_id": "27",
        "queries": ["psychology facts shorts", "human behavior explained shorts"],
        "keywords": ["psychology", "brain", "mind", "behavior", "habit", "memory", "emotion", "study"],
        "visuals": ["person thinking", "crowd walking city", "eyes close up", "people talking cafe"],
        "stock": 0.95, "replay": 0.75, "safety": 0.80,
        "guardrail": "Use well-established findings only. No diagnosis, therapy or medical advice."},
    "science_space": {
        "name": "Science/Space Mysteries", "category_id": "28",
        "queries": ["space mysteries shorts", "science facts shorts"],
        "keywords": ["space", "nasa", "planet", "moon", "mars", "star", "black hole", "science", "comet", "ocean"],
        "visuals": ["galaxy stars", "earth from space", "night sky telescope", "deep ocean"],
        "stock": 0.90, "replay": 0.80, "safety": 0.95,
        "guardrail": "Separate confirmed science from hypotheses. No invented discoveries or conspiracy claims."},
    "business_money": {
        "name": "Business/Money Stories", "category_id": "27",
        "queries": ["business story shorts", "company history shorts"],
        "keywords": ["business", "company", "brand", "market", "startup", "ceo", "economy", "money"],
        "visuals": ["city skyscrapers", "business meeting", "counting coins", "factory production line"],
        "stock": 0.85, "replay": 0.65, "safety": 0.65,
        "guardrail": "Tell documented company history. No investment, tax or get-rich advice; no accusations."},
    "pc_productivity": {
        "name": "PC/Productivity Tricks", "category_id": "28",
        "queries": ["windows tips and tricks shorts", "productivity hacks shorts"],
        "keywords": ["windows", "pc", "keyboard", "shortcut", "excel", "chrome", "productivity", "laptop"],
        "visuals": ["keyboard close up", "hands using mouse", "desk setup computer", "office worker laptop"],
        "stock": 0.70, "replay": 0.70, "safety": 0.92,
        "guardrail": "Only real built-in features with exact key names. No registry hacks, cracks or activators."},
}

WEIGHTS = {"velocity": 0.35, "retention": 0.20, "stock": 0.15, "safety": 0.20, "trend": 0.10}
MIN_SAFETY = 0.55
RISKY = re.compile(r"\b(kill|killed|murder|suicide|death|dead|gore|sex|nsfw|crypto|forex|gambl\w*|casino|"
                   r"get rich|cure|weight loss|election|war|shooting|terror\w*|crack|hack account)\b", re.I)


def youtube_reader():
    """Read-only YouTube client from the API key, or from an existing OAuth token."""
    from googleapiclient.discovery import build

    if config.YOUTUBE_API_KEY:
        return build("youtube", "v3", developerKey=config.YOUTUBE_API_KEY, cache_discovery=False)
    if config.TOKEN_FILE.exists():
        from uploader import get_credentials
        try:
            return build("youtube", "v3", credentials=get_credentials(interactive=False), cache_discovery=False)
        except Exception as exc:  # expired sign-in must not stop research
            log.warning("Saved sign-in unusable for research: %s", exc)
    return None


def parse_duration(iso: str) -> int:
    match = re.fullmatch(r"P(?:(\d+)D)?T?(?:(\d+)H)?(?:(\d+)M)?(?:(\d+)S)?", iso or "")
    if not match:
        return 0
    days, hours, minutes, seconds = (int(x or 0) for x in match.groups())
    return days * 86400 + hours * 3600 + minutes * 60 + seconds


def fetch_trends(geo: str = config.REGION_CODE) -> list[str]:
    """Headlines and search terms from the Google Trends RSS feed."""
    try:
        response = requests.get("https://trends.google.com/trending/rss", params={"geo": geo},
                                headers={"User-Agent": "Mozilla/5.0"}, timeout=30)
        response.raise_for_status()
        root = ET.fromstring(response.content)
    except (requests.RequestException, ET.ParseError) as exc:
        log.warning("Google Trends RSS unavailable: %s", exc)
        return []
    items = []
    for item in root.iter("item"):
        texts = [item.findtext("title", "")]
        texts += [el.text or "" for el in item.iter() if el.tag.endswith("news_item_title")]
        items.append(" | ".join(t for t in texts if t))
    return items


def fetch_most_popular(youtube) -> list[str]:
    """Titles from the mostPopular chart (music, movies and gaming only since July 2025)."""
    try:
        response = youtube.videos().list(part="snippet", chart="mostPopular", regionCode=config.REGION_CODE,
                                         maxResults=50).execute()
    except Exception as exc:  # googleapiclient raises several unrelated types
        log.warning("mostPopular chart unavailable: %s", exc)
        return []
    return [item["snippet"]["title"] for item in response.get("items", [])]


def fetch_recent_shorts(youtube, query: str, days: int = 7) -> list[dict[str, Any]]:
    since = (datetime.now(timezone.utc) - timedelta(days=days)).strftime("%Y-%m-%dT%H:%M:%SZ")
    search = youtube.search().list(
        part="id", q=query, type="video", videoDuration="short", order="viewCount", publishedAfter=since,
        maxResults=25, regionCode=config.REGION_CODE, relevanceLanguage=config.LANGUAGE,
        safeSearch="strict").execute()
    ids = [item["id"]["videoId"] for item in search.get("items", [])]
    if not ids:
        return []
    details = youtube.videos().list(part="snippet,statistics,contentDetails", id=",".join(ids)).execute()
    results = []
    now = datetime.now(timezone.utc)
    for item in details.get("items", []):
        if not 0 < parse_duration(item["contentDetails"].get("duration", "")) <= 180:
            continue
        stats = item.get("statistics", {})
        published = datetime.fromisoformat(item["snippet"]["publishedAt"].replace("Z", "+00:00"))
        hours = max(6.0, (now - published).total_seconds() / 3600)
        views = int(stats.get("viewCount", 0))
        results.append({
            "id": item["id"], "title": item["snippet"]["title"], "views": views, "velocity": views / hours,
            "engagement": (int(stats.get("likeCount", 0)) + 3 * int(stats.get("commentCount", 0))) / max(1, views),
        })
    return results


def _keyword_hits(texts: list[str], keywords: list[str]) -> int:
    patterns = [re.compile(rf"\b{re.escape(k)}\b", re.I) for k in keywords]
    return sum(1 for text in texts if any(p.search(text) for p in patterns))


def discover(db: Database, exclude: set[str] | None = None) -> dict[str, Any]:
    """Score every niche, store the scores and activate the winner."""
    exclude = set(exclude or ()) | db.recently_retired()
    youtube = youtube_reader()
    trends = fetch_trends()
    popular = fetch_most_popular(youtube) if youtube else []
    if youtube is None:
        log.warning("No YOUTUBE_API_KEY or OAuth token: scoring from built-in estimates and Trends only")

    raw: dict[str, dict[str, Any]] = {}
    for key, niche in NICHES.items():
        shorts: list[dict[str, Any]] = []
        if youtube:
            for query in niche["queries"]:
                try:
                    shorts += fetch_recent_shorts(youtube, query)
                except Exception as exc:  # quota, network and API errors all degrade to estimates
                    log.warning("YouTube search failed for '%s': %s", query, exc)
        shorts = list({s["id"]: s for s in shorts}.values())
        top = sorted(shorts, key=lambda s: s["velocity"], reverse=True)[:15]
        raw[key] = {
            "velocity": statistics.median(s["velocity"] for s in top) if top else 0.0,
            "engagement": statistics.median(s["engagement"] for s in top) if top else 0.0,
            "risk": sum(bool(RISKY.search(s["title"])) for s in top) / len(top) if top else 0.0,
            "trend_hits": _keyword_hits(trends, niche["keywords"]) + 0.5 * _keyword_hits(popular, niche["keywords"]),
            "examples": [s["title"] for s in top[:8]],
            "sample_size": len(shorts),
        }

    max_velocity = max(math.log1p(r["velocity"]) for r in raw.values()) or 1.0
    max_engagement = max(r["engagement"] for r in raw.values()) or 1.0
    max_trend = max(r["trend_hits"] for r in raw.values()) or 1.0
    have_live = any(r["sample_size"] for r in raw.values())

    ranking = []
    for key, data in raw.items():
        niche = NICHES[key]
        scores = {
            "velocity": math.log1p(data["velocity"]) / max_velocity if have_live else 0.5,
            "retention": 0.5 * niche["replay"] + 0.5 * (data["engagement"] / max_engagement)
            if have_live else niche["replay"],
            "stock": niche["stock"],
            "safety": max(0.0, niche["safety"] - 0.5 * data["risk"]),
            "trend": data["trend_hits"] / max_trend,
        }
        scores["total"] = round(sum(scores[k] * w for k, w in WEIGHTS.items()) * 100, 2)
        details = {"examples": data["examples"], "sample_size": data["sample_size"], "live_data": have_live,
                   "trends": trends[:10]}
        db.save_niche_score(key, niche["name"], scores, details)
        ranking.append({"key": key, "name": niche["name"], "scores": scores, **details})

    ranking.sort(key=lambda r: r["scores"]["total"], reverse=True)
    eligible = [r for r in ranking if r["key"] not in exclude and r["scores"]["safety"] >= MIN_SAFETY]
    winner = (eligible or [r for r in ranking if r["scores"]["safety"] >= MIN_SAFETY] or ranking)[0]

    if db.get_state("active_niche") != winner["key"]:
        db.set_state("active_since", now_iso())
    db.set_state("active_niche", winner["key"])
    log.info("Winning niche: %s (score %.1f)", winner["name"], winner["scores"]["total"])
    for row in ranking:
        log.info("  %-28s total=%5.1f %s", row["name"], row["scores"]["total"],
                 " ".join(f"{k}={v:.2f}" for k, v in row["scores"].items() if k != "total"))
    return {**winner, "ranking": ranking, "live_data": have_live}


def check_pivot(db: Database, niche_key: str) -> tuple[bool, str]:
    """True when the last N public videos (72h+ old) are weak on BOTH views and retention."""
    since = db.get_state("active_since")
    rows = [r for r in db.latest_performance(niche_key, min_age_hours=72, limit=config.PIVOT_AFTER_VIDEOS)
            if r["published_at"] >= since[:10]]
    if len(rows) < config.PIVOT_AFTER_VIDEOS:
        return False, f"only {len(rows)}/{config.PIVOT_AFTER_VIDEOS} mature public videos"
    median_views = statistics.median(r["views"] or 0 for r in rows)
    percentages = [r["avg_view_pct"] for r in rows if r["avg_view_pct"]]
    avg_pct = statistics.mean(percentages) if percentages else None
    weak_views = median_views < config.PIVOT_MIN_MEDIAN_VIEWS
    weak_retention = avg_pct is None or avg_pct < config.PIVOT_MIN_AVG_VIEW_PCT
    retention_text = "n/a" if avg_pct is None else f"{avg_pct:.0f}%"
    return weak_views and weak_retention, f"median views {median_views:.0f}, average viewed {retention_text}"


def ensure_niche(db: Database) -> dict[str, Any]:
    """Return the active niche, discovering or pivoting first when needed."""
    key = db.get_state("active_niche")
    if key in NICHES:
        pivot, reason = check_pivot(db, key)
        if not pivot:
            log.info("Staying in %s (%s)", NICHES[key]["name"], reason)
            return {"key": key, **NICHES[key]}
        log.warning("Pivoting away from %s: %s", NICHES[key]["name"], reason)
        db.retire_niche(key, reason)
        winner = discover(db, exclude={key})
    else:
        winner = discover(db)
    return {"key": winner["key"], **NICHES[winner["key"]]}
