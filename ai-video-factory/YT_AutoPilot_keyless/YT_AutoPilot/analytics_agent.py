"""Pulls performance data, runs the retention, stats and reply skills, and updates the rules."""
from __future__ import annotations

import json
import logging
import re
from datetime import date, datetime, timedelta, timezone
from typing import Any

from googleapiclient.errors import HttpError

import config
from db import Database
from niche_finder import NICHES, check_pivot
from skills_engine import SkillsEngine
from uploader import analytics_client, youtube_client

log = logging.getLogger("autopilot.analytics")

METRICS = ["views", "engagedViews", "averageViewDuration", "averageViewPercentage", "likes", "comments",
           "shares", "subscribersGained"]


def _query(analytics, **params) -> list[dict[str, Any]]:
    response = analytics.reports().query(ids="channel==MINE", **params).execute()
    names = [h["name"] for h in response.get("columnHeaders", [])]
    return [dict(zip(names, row)) for row in response.get("rows", []) or []]


def video_report(analytics, youtube_id: str, start: str) -> dict[str, Any]:
    """Watch-time metrics and audience retention curve. YouTube publishes these 2-3 days late."""
    base = {"startDate": start, "endDate": date.today().isoformat(), "filters": f"video=={youtube_id}"}
    result: dict[str, Any] = {}
    for metrics in (METRICS, [m for m in METRICS if m != "engagedViews"]):
        try:
            rows = _query(analytics, metrics=",".join(metrics), **base)
        except HttpError as exc:
            log.warning("Analytics report failed for %s: HTTP %s", youtube_id, exc.resp.status)
            continue
        if rows:
            result = rows[0]
        break
    try:
        curve = _query(analytics, metrics="audienceWatchRatio", dimensions="elapsedVideoTimeRatio", **base)
        result["curve"] = [[round(r["elapsedVideoTimeRatio"], 2), round(r["audienceWatchRatio"], 3)]
                           for r in curve]
    except HttpError as exc:
        log.info("No retention curve yet for %s (HTTP %s)", youtube_id, exc.resp.status)
    return result


def sync(db: Database, youtube, analytics) -> int:
    videos = db.tracked_videos()
    remote: dict[str, dict] = {}
    for i in range(0, len(videos), 50):
        ids = ",".join(v["youtube_id"] for v in videos[i:i + 50])
        response = youtube.videos().list(part="snippet,statistics,status", id=ids).execute()
        remote.update({item["id"]: item for item in response.get("items", [])})

    updated = 0
    for video in videos:
        item = remote.get(video["youtube_id"])
        if item is None:
            db.set_video_status(video["id"], "removed")
            continue
        privacy = item["status"]["privacyStatus"]
        published = video["published_at"]
        if privacy == "public" and not published:
            # A reviewed private upload keeps its upload time in publishedAt, so count from first sighting.
            published = datetime.now(timezone.utc).isoformat(timespec="seconds")
        db.set_video_remote(video["id"], privacy, published if privacy == "public" else None)
        if privacy != "public":
            continue
        stats = item.get("statistics", {})
        start = (datetime.fromisoformat(video["created_at"]) - timedelta(days=1)).date().isoformat()
        report = video_report(analytics, video["youtube_id"], start)
        db.save_analytics(video["id"], {
            "views": int(stats.get("viewCount", 0)), "likes": int(stats.get("likeCount", 0)),
            "comments": int(stats.get("commentCount", 0)), "engaged_views": report.get("engagedViews"),
            "shares": report.get("shares"), "avg_view_seconds": report.get("averageViewDuration"),
            "avg_view_pct": report.get("averageViewPercentage"), "subs_gained": report.get("subscribersGained"),
            "retention_curve": report.get("curve")})
        updated += 1
    log.info("Synced analytics for %d public video(s)", updated)
    return updated


def _summaries(rows: list[dict], with_script: bool = False) -> list[dict]:
    result = []
    for row in rows:
        item = {k: row[k] for k in ("topic", "title", "duration", "views", "engaged_views", "likes", "comments",
                                    "shares", "avg_view_pct", "subs_gained")}
        if with_script:
            curve = json.loads(row["retention_curve"]) if row["retention_curve"] else []
            item["retention_curve"] = curve[::5]
            item["narration"] = " ".join(s["narration"] for s in json.loads(row["script"])["scenes"])
        result.append(item)
    return result


def run_retention(db: Database, engine: SkillsEngine, niche_key: str) -> None:
    rows = [r for r in db.latest_performance(niche_key, min_age_hours=72, limit=10)
            if r["avg_view_pct"] or r["retention_curve"]]
    if not rows:
        log.info("Retention skill skipped: no watch-time data yet")
        return
    signature = f"{niche_key}:{len(rows)}:{rows[0]['id']}"
    if db.get_state("retention_signature") == signature:
        log.info("Retention skill skipped: no new mature videos since last time")
        return
    result = engine.retention(NICHES[niche_key], _summaries(rows, with_script=True), db.active_rules(niche_key))
    for rule in result["rules"]:
        db.add_rule(niche_key, str(rule.get("category", "general"))[:20], str(rule["rule"])[:300])
    db.set_state("retention_signature", signature)
    log.info("Retention findings: %s", result["findings"])


def run_stats(db: Database, engine: SkillsEngine, niche_key: str, force: bool) -> None:
    last = db.get_state("last_stats")
    if not force and last and date.today() - date.fromisoformat(last) < timedelta(days=7):
        return
    rows = db.latest_performance(limit=14)
    if not rows:
        log.info("Stats skill skipped: no public videos with data yet")
        return
    _, reason = check_pivot(db, niche_key)
    report = engine.stats(NICHES[niche_key], _summaries(rows), reason)
    db.save_report(report)
    db.set_state("last_stats", date.today().isoformat())
    path = config.LOG_DIR / f"weekly_report_{date.today():%Y%m%d}.json"
    path.write_text(json.dumps(report, indent=2, ensure_ascii=False), encoding="utf-8")
    log.info("Weekly report saved to %s", path)


def draft_replies(db: Database, engine: SkillsEngine, youtube) -> None:
    mine = youtube.channels().list(part="id", mine=True).execute().get("items", [])
    my_id = mine[0]["id"] if mine else ""
    for video in db.tracked_videos(days=21):
        if video["privacy"] != "public":
            continue
        try:
            response = youtube.commentThreads().list(
                part="snippet", videoId=video["youtube_id"], maxResults=20, order="time",
                textFormat="plainText").execute()
        except HttpError as exc:
            log.info("Comments unavailable for %s (HTTP %s)", video["youtube_id"], exc.resp.status)
            continue
        fresh: dict[str, dict] = {}
        for thread in response.get("items", []):
            top = thread["snippet"]["topLevelComment"]
            snippet = top["snippet"]
            author_id = snippet.get("authorChannelId", {}).get("value", "")
            if author_id == my_id or thread["snippet"].get("totalReplyCount", 0) or db.has_comment(top["id"]):
                continue
            fresh[top["id"]] = {"id": top["id"], "author": snippet.get("authorDisplayName", ""),
                                "text": snippet.get("textDisplay", "")[:500]}
        if not fresh:
            continue
        batch = [{"id": c["id"], "text": c["text"]} for c in fresh.values()]
        result = engine.reply(video["title"], batch)
        for item in result["replies"]:
            if not isinstance(item, dict) or item.get("id") not in fresh:
                continue
            comment = fresh[item["id"]]
            reply = str(item.get("reply", "")).strip()[:300]
            unsafe = item.get("skip") or not reply or re.search(r"https?://|www\.|\.com\b", reply, re.I)
            db.save_reply(comment["id"], video["youtube_id"], comment["author"], comment["text"], reply,
                          "skipped" if unsafe else "draft")


def post_replies(db: Database, youtube) -> int:
    posted = 0
    for draft in db.draft_replies(config.MAX_REPLIES_PER_RUN):
        try:
            youtube.comments().insert(part="snippet", body={"snippet": {
                "parentId": draft["comment_id"], "textOriginal": draft["reply"]}}).execute()
        except HttpError as exc:
            log.warning("Reply failed (HTTP %s)", exc.resp.status)
            db.set_reply_status(draft["comment_id"], "failed")
            continue
        db.set_reply_status(draft["comment_id"], "posted")
        posted += 1
    log.info("Posted %d replies", posted)
    return posted


def export_drafts(db: Database) -> None:
    drafts = db.draft_replies(100)
    if not drafts:
        return
    path = config.LOG_DIR / "reply_drafts.txt"
    path.write_text("\n\n".join(f"Video {d['youtube_id']} | {d['author']}: {d['comment']}\nDraft: {d['reply']}"
                                for d in drafts), encoding="utf-8")
    log.info("%d reply draft(s) waiting in %s", len(drafts), path)


def run_analytics(db: Database, engine: SkillsEngine, force_stats: bool = False, post: bool = False) -> None:
    """Each step is isolated so one failure never blocks the others or today's video."""
    if not db.tracked_videos():
        log.info("Nothing uploaded yet, so there is nothing to analyse")
        return
    interactive = not config.UNATTENDED
    youtube = youtube_client(interactive)
    analytics = analytics_client(interactive)
    niche_key = db.get_state("active_niche")
    steps = [("sync", lambda: sync(db, youtube, analytics))]
    if niche_key in NICHES:
        steps += [("retention", lambda: run_retention(db, engine, niche_key)),
                  ("stats", lambda: run_stats(db, engine, niche_key, force_stats))]
    steps.append(("comments", lambda: draft_replies(db, engine, youtube)))
    if post or config.AUTO_REPLY:
        steps.append(("post replies", lambda: post_replies(db, youtube)))
    steps.append(("export drafts", lambda: export_drafts(db)))
    for name, step in steps:
        try:
            step()
        except Exception:
            log.exception("Analytics step '%s' failed", name)
