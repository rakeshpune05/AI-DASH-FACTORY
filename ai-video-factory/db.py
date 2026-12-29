"""SQLite storage: niches, topics, videos, analytics, replies, rules, plan and state."""
from __future__ import annotations

import json
import re
import sqlite3
from datetime import date, datetime, timezone
from difflib import SequenceMatcher
from pathlib import Path
from typing import Any

import config

SCHEMA = """
CREATE TABLE IF NOT EXISTS state (key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS niches (
    key TEXT PRIMARY KEY, name TEXT NOT NULL, retired_at TEXT, retire_reason TEXT);
CREATE TABLE IF NOT EXISTS niche_scores (
    id INTEGER PRIMARY KEY, niche_key TEXT NOT NULL, scanned_at TEXT NOT NULL,
    velocity REAL, retention REAL, stock REAL, safety REAL, trend REAL, total REAL, details TEXT);
CREATE TABLE IF NOT EXISTS topics (
    id INTEGER PRIMARY KEY, niche_key TEXT NOT NULL, topic TEXT NOT NULL,
    norm TEXT NOT NULL UNIQUE, created_at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS videos (
    id INTEGER PRIMARY KEY, run_date TEXT NOT NULL, niche_key TEXT NOT NULL, topic TEXT NOT NULL,
    title TEXT NOT NULL, script TEXT NOT NULL, metadata TEXT NOT NULL, video_path TEXT NOT NULL,
    cover_path TEXT, duration REAL, youtube_id TEXT, status TEXT NOT NULL DEFAULT 'rendered',
    privacy TEXT, created_at TEXT NOT NULL, published_at TEXT);
CREATE TABLE IF NOT EXISTS analytics (
    video_id INTEGER NOT NULL REFERENCES videos(id), snapshot_date TEXT NOT NULL,
    views INTEGER, engaged_views INTEGER, likes INTEGER, comments INTEGER, shares INTEGER,
    avg_view_seconds REAL, avg_view_pct REAL, subs_gained INTEGER, retention_curve TEXT,
    PRIMARY KEY (video_id, snapshot_date));
CREATE TABLE IF NOT EXISTS comment_replies (
    comment_id TEXT PRIMARY KEY, youtube_id TEXT NOT NULL, author TEXT, comment TEXT,
    reply TEXT, status TEXT NOT NULL, created_at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS rules (
    id INTEGER PRIMARY KEY, niche_key TEXT, category TEXT NOT NULL, rule TEXT NOT NULL,
    active INTEGER NOT NULL DEFAULT 1, created_at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS plan (
    id INTEGER PRIMARY KEY, niche_key TEXT NOT NULL, day INTEGER NOT NULL, topic TEXT NOT NULL,
    angle TEXT, used INTEGER NOT NULL DEFAULT 0, created_at TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS reports (id INTEGER PRIMARY KEY, created_at TEXT NOT NULL, report TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS used_assets (asset_id TEXT PRIMARY KEY, used_at TEXT NOT NULL);
"""

STOPWORDS = {"a", "an", "and", "are", "as", "at", "be", "by", "can", "do", "does", "for", "from", "how",
             "in", "is", "it", "its", "of", "on", "or", "that", "the", "this", "to", "was", "what",
             "when", "why", "will", "with", "you", "your"}


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def normalize_topic(topic: str) -> str:
    words = re.findall(r"[^\W_]+", topic.lower())
    kept = [w for w in words if w not in STOPWORDS] or words
    return " ".join(sorted(set(kept)))


class Database:
    def __init__(self, path: Path | str = config.DB_PATH) -> None:
        self.conn = sqlite3.connect(path, timeout=30)
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA foreign_keys = ON")
        self.conn.executescript(SCHEMA)
        self.conn.commit()

    def close(self) -> None:
        self.conn.close()

    def _run(self, sql: str, params: tuple = ()) -> sqlite3.Cursor:
        with self.conn:
            return self.conn.execute(sql, params)

    def _all(self, sql: str, params: tuple = ()) -> list[dict[str, Any]]:
        return [dict(row) for row in self.conn.execute(sql, params).fetchall()]

    # ------------------------------------------------------------ state
    def get_state(self, key: str, default: str = "") -> str:
        row = self.conn.execute("SELECT value FROM state WHERE key = ?", (key,)).fetchone()
        return row["value"] if row else default

    def set_state(self, key: str, value: str) -> None:
        self._run("INSERT INTO state VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                  (key, value))

    # ------------------------------------------------------------ niches
    def save_niche_score(self, key: str, name: str, scores: dict[str, float], details: dict) -> None:
        self._run("INSERT OR IGNORE INTO niches (key, name) VALUES (?, ?)", (key, name))
        self._run(
            "INSERT INTO niche_scores (niche_key, scanned_at, velocity, retention, stock, safety, trend, total,"
            " details) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (key, now_iso(), scores["velocity"], scores["retention"], scores["stock"], scores["safety"],
             scores["trend"], scores["total"], json.dumps(details)))

    def retire_niche(self, key: str, reason: str) -> None:
        self._run("UPDATE niches SET retired_at = ?, retire_reason = ? WHERE key = ?", (now_iso(), reason, key))

    def recently_retired(self, days: int = 30) -> set[str]:
        rows = self._all("SELECT key FROM niches WHERE retired_at IS NOT NULL"
                         " AND julianday('now') - julianday(retired_at) < ?", (days,))
        return {r["key"] for r in rows}

    # ------------------------------------------------------------ topics
    def used_topics(self, limit: int = 100) -> list[str]:
        return [r["topic"] for r in self._all("SELECT topic FROM topics ORDER BY id DESC LIMIT ?", (limit,))]

    def is_duplicate_topic(self, topic: str) -> bool:
        norm = normalize_topic(topic)
        words = set(norm.split())
        for row in self._all("SELECT norm FROM topics"):
            other = set(row["norm"].split())
            overlap = len(words & other) / max(1, len(words | other))
            if overlap >= 0.6 or SequenceMatcher(None, norm, row["norm"]).ratio() >= 0.82:
                return True
        return False

    def add_topic(self, niche_key: str, topic: str) -> None:
        self._run("INSERT OR IGNORE INTO topics (niche_key, topic, norm, created_at) VALUES (?, ?, ?, ?)",
                  (niche_key, topic, normalize_topic(topic), now_iso()))

    # ------------------------------------------------------------ videos
    def add_video(self, *, niche_key: str, topic: str, title: str, script: dict, metadata: dict,
                  video_path: str, cover_path: str, duration: float) -> int:
        cursor = self._run(
            "INSERT INTO videos (run_date, niche_key, topic, title, script, metadata, video_path, cover_path,"
            " duration, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (date.today().isoformat(), niche_key, topic, title, json.dumps(script), json.dumps(metadata),
             video_path, cover_path, duration, now_iso()))
        return int(cursor.lastrowid)

    def mark_uploaded(self, video_id: int, youtube_id: str, privacy: str) -> None:
        self._run("UPDATE videos SET youtube_id = ?, status = 'uploaded', privacy = ?, published_at = ?"
                  " WHERE id = ?",
                  (youtube_id, privacy, now_iso() if privacy == "public" else None, video_id))

    def set_video_remote(self, video_id: int, privacy: str, published_at: str | None) -> None:
        self._run("UPDATE videos SET privacy = ?, published_at = ? WHERE id = ?", (privacy, published_at, video_id))

    def set_video_status(self, video_id: int, status: str) -> None:
        self._run("UPDATE videos SET status = ? WHERE id = ?", (status, video_id))

    def uploaded_today(self) -> bool:
        return bool(self._all("SELECT 1 FROM videos WHERE run_date = ? AND youtube_id IS NOT NULL",
                              (date.today().isoformat(),)))

    def pending_upload_today(self) -> dict[str, Any] | None:
        rows = self._all("SELECT * FROM videos WHERE run_date = ? AND status = 'upload_pending'"
                         " ORDER BY id DESC LIMIT 1", (date.today().isoformat(),))
        return rows[0] if rows else None

    def tracked_videos(self, days: int = 60) -> list[dict[str, Any]]:
        return self._all("SELECT * FROM videos WHERE youtube_id IS NOT NULL AND status = 'uploaded'"
                         " AND julianday('now') - julianday(created_at) < ? ORDER BY id DESC", (days,))

    # ------------------------------------------------------------ analytics
    def save_analytics(self, video_id: int, data: dict[str, Any]) -> None:
        curve = data.get("retention_curve")
        self._run(
            "INSERT OR REPLACE INTO analytics VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (video_id, date.today().isoformat(), data.get("views"), data.get("engaged_views"), data.get("likes"),
             data.get("comments"), data.get("shares"), data.get("avg_view_seconds"), data.get("avg_view_pct"),
             data.get("subs_gained"), json.dumps(curve) if curve else None))

    def latest_performance(self, niche_key: str | None = None, min_age_hours: int = 0,
                           limit: int = 14) -> list[dict[str, Any]]:
        """Newest analytics snapshot per public video, most recently published first."""
        sql = ("SELECT v.id, v.niche_key, v.topic, v.title, v.duration, v.script, v.published_at, a.views,"
               " a.engaged_views, a.likes, a.comments, a.shares, a.avg_view_seconds, a.avg_view_pct,"
               " a.subs_gained, a.retention_curve FROM videos v JOIN analytics a ON a.video_id = v.id"
               " AND a.snapshot_date = (SELECT MAX(snapshot_date) FROM analytics WHERE video_id = v.id)"
               " WHERE v.privacy = 'public' AND v.published_at IS NOT NULL"
               " AND (julianday('now') - julianday(v.published_at)) * 24 >= ?")
        params: list[Any] = [min_age_hours]
        if niche_key:
            sql += " AND v.niche_key = ?"
            params.append(niche_key)
        sql += " ORDER BY v.published_at DESC LIMIT ?"
        params.append(limit)
        return self._all(sql, tuple(params))

    # ------------------------------------------------------------ comments
    def has_comment(self, comment_id: str) -> bool:
        return bool(self._all("SELECT 1 FROM comment_replies WHERE comment_id = ?", (comment_id,)))

    def save_reply(self, comment_id: str, youtube_id: str, author: str, comment: str, reply: str,
                   status: str) -> None:
        self._run("INSERT OR REPLACE INTO comment_replies VALUES (?, ?, ?, ?, ?, ?, ?)",
                  (comment_id, youtube_id, author, comment, reply, status, now_iso()))

    def draft_replies(self, limit: int) -> list[dict[str, Any]]:
        return self._all("SELECT * FROM comment_replies WHERE status = 'draft' ORDER BY created_at LIMIT ?",
                         (limit,))

    def set_reply_status(self, comment_id: str, status: str) -> None:
        self._run("UPDATE comment_replies SET status = ? WHERE comment_id = ?", (status, comment_id))

    # ------------------------------------------------------------ rules
    def active_rules(self, niche_key: str) -> list[str]:
        rows = self._all("SELECT category, rule FROM rules WHERE active = 1 AND (niche_key IS NULL OR niche_key = ?)"
                         " ORDER BY id DESC LIMIT 12", (niche_key,))
        return [f"[{r['category']}] {r['rule']}" for r in rows]

    def add_rule(self, niche_key: str, category: str, rule: str) -> None:
        existing = self._all("SELECT id, rule FROM rules WHERE active = 1 AND niche_key = ?", (niche_key,))
        for row in existing:
            if SequenceMatcher(None, row["rule"].lower(), rule.lower()).ratio() > 0.75:
                self._run("UPDATE rules SET active = 0 WHERE id = ?", (row["id"],))
        self._run("INSERT INTO rules (niche_key, category, rule, created_at) VALUES (?, ?, ?, ?)",
                  (niche_key, category, rule, now_iso()))
        self._run("UPDATE rules SET active = 0 WHERE niche_key = ? AND id NOT IN"
                  " (SELECT id FROM rules WHERE niche_key = ? AND active = 1 ORDER BY id DESC LIMIT 12)",
                  (niche_key, niche_key))

    # ------------------------------------------------------------ plan and reports
    def save_plan(self, niche_key: str, days: list[dict]) -> None:
        self._run("DELETE FROM plan WHERE used = 0")
        for item in days:
            self._run("INSERT INTO plan (niche_key, day, topic, angle, created_at) VALUES (?, ?, ?, ?, ?)",
                      (niche_key, int(item["day"]), str(item["topic"]), str(item.get("angle", "")), now_iso()))

    def next_plan_item(self, niche_key: str) -> dict[str, Any] | None:
        for item in self._all("SELECT * FROM plan WHERE used = 0 AND niche_key = ? ORDER BY day, id", (niche_key,)):
            if not self.is_duplicate_topic(item["topic"]):
                return item
            self.mark_plan_used(item["id"])
        return None

    def mark_plan_used(self, plan_id: int) -> None:
        self._run("UPDATE plan SET used = 1 WHERE id = ?", (plan_id,))

    def save_report(self, report: dict) -> None:
        self._run("INSERT INTO reports (created_at, report) VALUES (?, ?)", (now_iso(), json.dumps(report)))

    # ------------------------------------------------------------ assets
    def recent_assets(self, days: int = 30) -> set[str]:
        rows = self._all("SELECT asset_id FROM used_assets WHERE julianday('now') - julianday(used_at) < ?", (days,))
        return {r["asset_id"] for r in rows}

    def add_assets(self, asset_ids: list[str]) -> None:
        for asset_id in asset_ids:
            self._run("INSERT OR REPLACE INTO used_assets VALUES (?, ?)", (asset_id, now_iso()))
