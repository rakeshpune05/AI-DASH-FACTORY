"""YT_AutoPilot orchestrator. Run `python main.py --help` for the modes."""
from __future__ import annotations

import argparse
import json
import logging
import os
import shutil
import subprocess
import sys
import time
from datetime import date
from logging.handlers import RotatingFileHandler

import config
from db import Database
from niche_finder import discover, ensure_niche
from skills_engine import FORMATS, SkillsEngine

log = logging.getLogger("autopilot")


def setup_logging() -> None:
    config.ensure_dirs()
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(errors="replace")
    handlers = [logging.StreamHandler(sys.stdout),
                RotatingFileHandler(config.LOG_DIR / "autopilot.log", maxBytes=2_000_000, backupCount=3,
                                    encoding="utf-8")]
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)-7s %(name)s: %(message)s",
                        handlers=handlers)
    logging.getLogger("googleapiclient.discovery_cache").setLevel(logging.ERROR)


class RunLock:
    """Stops two scheduled runs from rendering or uploading at once."""

    def __init__(self) -> None:
        self.path = config.BASE_DIR / ".run.lock"

    def __enter__(self) -> "RunLock":
        if self.path.exists() and time.time() - self.path.stat().st_mtime > 3 * 3600:
            self.path.unlink(missing_ok=True)
        try:
            handle = os.open(self.path, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
        except FileExistsError:
            raise SystemExit("Another run is in progress (delete .run.lock if that is wrong).")
        os.close(handle)
        return self

    def __exit__(self, *_: object) -> None:
        self.path.unlink(missing_ok=True)


def choose_topic(db: Database, engine: SkillsEngine, niche: dict, rules: list[str]) -> tuple[str, str, int | None]:
    planned = db.next_plan_item(niche["key"])
    if planned is None:
        performance = [{k: r[k] for k in ("topic", "views", "avg_view_pct")}
                       for r in db.latest_performance(niche["key"])]
        db.save_plan(niche["key"], engine.plan(niche, db.used_topics(), performance, rules)["days"])
        planned = db.next_plan_item(niche["key"])
    row = db.conn.execute("SELECT details FROM niche_scores WHERE niche_key = ? ORDER BY id DESC LIMIT 1",
                          (niche["key"],)).fetchone()
    details = json.loads(row["details"]) if row else {}
    trending = details.get("examples", []) + details.get("trends", [])

    for _ in range(3):
        ideas = engine.ideas(niche, db.used_topics(), trending, rules,
                             planned["topic"] if planned else "")["ideas"]
        for idea in ideas:
            topic = str(idea["topic"])
            if db.is_duplicate_topic(topic):
                continue
            plan_id = planned["id"] if planned and planned["topic"].lower() == topic.lower() else None
            return topic, str(idea["angle"]), plan_id
        log.warning("Every idea repeated an earlier topic; asking again")
    raise RuntimeError("Could not find an unused topic")


def create_short(db: Database, engine: SkillsEngine) -> int:
    """Niche -> content skills -> voiceover -> edit. Returns the database id of the rendered video."""
    from video_editor import build_short
    from voiceover import synthesize
    from uploader import build_description

    niche = ensure_niche(db)
    rules = db.active_rules(niche["key"])
    topic, angle, plan_id = choose_topic(db, engine, niche, rules)
    count = db.conn.execute("SELECT COUNT(*) AS n FROM videos").fetchone()["n"]
    format_name = list(FORMATS)[count % len(FORMATS)]
    voice_name = config.EDGE_VOICES[count % len(config.EDGE_VOICES)]
    log.info("Topic: %s | format: %s | voice: %s", topic, format_name, voice_name)

    hook = engine.hook(niche, topic, angle, format_name, rules)["hook"]
    draft = engine.script(niche, topic, hook, format_name, rules)
    script = engine.humanizer(draft)
    narration = " ".join(s["narration"] for s in script["scenes"])
    titles = engine.title(topic, narration, rules)
    thumbnail = engine.thumbnail(topic, titles["best"])
    cover_text = thumbnail["concepts"][thumbnail["best_index"]]["text"]
    angles = engine.shorts(topic, narration)
    seo = engine.seo(niche, topic, titles["best"], narration)

    work = config.WORK_DIR / f"{date.today():%Y%m%d}_{int(time.time())}"
    work.mkdir(parents=True, exist_ok=True)
    voice_file = work / "voice.mp3"
    words, duration = synthesize([s["narration"] for s in script["scenes"]], voice_file, voice_name)
    if duration > 90:
        raise RuntimeError(f"Voiceover is {duration:.0f}s, far over target; not rendering")
    result = build_short(db, script["scenes"], words, duration, voice_file, cover_text, work)
    if result.needs_review:
        log.warning("Too few real visuals (gradients or repeats). If uploaded, this video will be private.")

    credits = "\n\nMedia credits:\n" + "\n".join(result.credits) if result.credits else ""
    metadata = {"description": build_description(seo["description"] + credits, seo["hashtags"]), "tags": seo["tags"],
                "needs_review": result.needs_review,
                "category_id": niche["category_id"], "titles": titles["titles"],
                "thumbnail_concepts": thumbnail["concepts"], "alternative_angles": angles["angles"],
                "format": format_name, "voice": voice_name}
    video_id = db.add_video(niche_key=niche["key"], topic=topic, title=titles["best"], script=script,
                            metadata=metadata, video_path=str(result.video_path),
                            cover_path=str(result.cover_path), duration=result.duration)
    db.add_topic(niche["key"], topic)
    if plan_id:
        db.mark_plan_used(plan_id)
    result.video_path.with_suffix(".json").write_text(
        json.dumps({"title": titles["best"], **metadata, "script": script}, indent=2, ensure_ascii=False),
        encoding="utf-8")
    shutil.rmtree(work, ignore_errors=True)
    log.info("Short ready: %s (%.1fs)", result.video_path, result.duration)
    return video_id


def upload(db: Database, video_id: int) -> None:
    from pathlib import Path
    from uploader import set_thumbnail, upload_video, youtube_client

    video = dict(db.conn.execute("SELECT * FROM videos WHERE id = ?", (video_id,)).fetchone())
    metadata = json.loads(video["metadata"])
    db.set_video_status(video_id, "upload_pending")
    youtube = youtube_client(interactive=not config.UNATTENDED)
    privacy = "private" if metadata.get("needs_review") else config.UPLOAD_MODE
    youtube_id = upload_video(Path(video["video_path"]), video["title"], metadata["description"],
                              metadata["tags"], metadata["category_id"], privacy, youtube)
    db.mark_uploaded(video_id, youtube_id, privacy)
    if config.SET_THUMBNAIL and video["cover_path"]:
        set_thumbnail(youtube, youtube_id, Path(video["cover_path"]))


def check_environment() -> bool:
    ok = True

    def report(passed: bool, label: str, required: bool = True) -> None:
        nonlocal ok
        ok = ok and (passed or not required)
        print(f"  [{'OK' if passed else 'MISSING' if required else 'optional'}] {label}")

    try:
        filters = subprocess.run([config.ffmpeg_path(), "-hide_banner", "-filters"], capture_output=True,
                                 text=True).stdout
        config.ffprobe_path()
        for name in ("zoompan", "ass", "loudnorm", "aevalsrc"):
            report(f" {name} " in filters, f"FFmpeg filter '{name}'")
    except FileNotFoundError as exc:
        report(False, str(exc))
    report(bool(config.GEMINI_API_KEY or config.ANTHROPIC_API_KEY),
           "Gemini or Claude API key (otherwise local Ollama is used)", required=False)
    report(bool(config.MEDIA_CONTACT), "MEDIA_CONTACT (email or URL sent to Wikimedia)", required=False)
    report(bool(config.YOUTUBE_API_KEY), "YOUTUBE_API_KEY for niche research", required=False)
    report(config.CLIENT_SECRET_FILE.exists(), "client_secret.json (needed to upload)", required=False)
    report(config.TOKEN_FILE.exists(), "token.json (created by --mode auth)", required=False)
    print(f"  UPLOAD_MODE = {config.UPLOAD_MODE}")
    return ok


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="YouTube Shorts AutoPilot")
    parser.add_argument("--mode", required=True,
                        choices=["discover", "full", "preview", "analytics", "auth", "check"])
    parser.add_argument("--force", action="store_true", help="make another video even if one was uploaded today")
    parser.add_argument("--post-replies", action="store_true", help="analytics mode: post the drafted replies")
    args = parser.parse_args(argv)
    setup_logging()

    if args.mode == "check":
        return 0 if check_environment() else 1
    if args.mode == "auth":
        from uploader import get_credentials
        get_credentials(interactive=True)
        log.info("Signed in; token saved to %s", config.TOKEN_FILE)
        return 0

    with RunLock():
        db = Database()
        try:
            engine = SkillsEngine()
            if args.mode == "discover":
                winner = discover(db)
                print(f"\nSelected niche: {winner['name']} (score {winner['scores']['total']})"
                      f"{'' if winner['live_data'] else ' - built-in estimates only, add API keys'}")
            elif args.mode == "preview":
                create_short(db, engine)
            elif args.mode == "analytics":
                from analytics_agent import run_analytics
                run_analytics(db, engine, force_stats=True, post=args.post_replies)
            else:
                try:
                    from analytics_agent import run_analytics
                    run_analytics(db, engine)
                except Exception:
                    log.exception("Analytics refresh failed; continuing with today's video")
                if db.uploaded_today() and not args.force:
                    log.info("Already uploaded today; use --force for another")
                    return 0
                pending = db.pending_upload_today()
                if pending:
                    log.info("Retrying the upload of today's rendered video")
                    upload(db, pending["id"])
                else:
                    upload(db, create_short(db, engine))
            return 0
        finally:
            db.close()


if __name__ == "__main__":
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        sys.exit(130)
    except Exception as exc:
        log.error("Run failed: %s", exc, exc_info=True)
        sys.exit(1)
