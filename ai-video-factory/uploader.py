"""OAuth2 sign-in and resumable upload through the YouTube Data API v3."""
from __future__ import annotations

import logging
import random
import re
import time
from pathlib import Path

import httplib2
from google.auth.exceptions import RefreshError
from google.auth.transport.requests import Request
from google.oauth2.credentials import Credentials
from google_auth_oauthlib.flow import InstalledAppFlow
from googleapiclient.discovery import build
from googleapiclient.errors import HttpError
from googleapiclient.http import MediaFileUpload

import config

log = logging.getLogger("autopilot.uploader")

SCOPES = [
    "https://www.googleapis.com/auth/youtube.upload",
    "https://www.googleapis.com/auth/youtube.force-ssl",
    "https://www.googleapis.com/auth/yt-analytics.readonly",
]


class AuthRequired(RuntimeError):
    """Raised when a browser sign-in is needed but the run is unattended."""


def get_credentials(interactive: bool = True) -> Credentials:
    creds = None
    if config.TOKEN_FILE.exists():
        creds = Credentials.from_authorized_user_file(str(config.TOKEN_FILE), SCOPES)
    if creds and creds.valid:
        return creds
    if creds and creds.expired and creds.refresh_token:
        try:
            creds.refresh(Request())
            config.TOKEN_FILE.write_text(creds.to_json(), encoding="utf-8")
            return creds
        except RefreshError as exc:
            log.warning("Saved sign-in was rejected: %s", exc)
    if not interactive or config.UNATTENDED:
        raise AuthRequired("YouTube sign-in needed. Run: .venv\\Scripts\\python main.py --mode auth")
    if not config.CLIENT_SECRET_FILE.exists():
        raise FileNotFoundError(f"Missing {config.CLIENT_SECRET_FILE} (see README, Google Cloud setup).")
    flow = InstalledAppFlow.from_client_secrets_file(str(config.CLIENT_SECRET_FILE), SCOPES)
    creds = flow.run_local_server(port=0, prompt="consent", access_type="offline")
    config.TOKEN_FILE.write_text(creds.to_json(), encoding="utf-8")
    return creds


def youtube_client(interactive: bool = True):
    return build("youtube", "v3", credentials=get_credentials(interactive), cache_discovery=False)


def analytics_client(interactive: bool = True):
    return build("youtubeAnalytics", "v2", credentials=get_credentials(interactive), cache_discovery=False)


def clean_title(title: str) -> str:
    title = re.sub(r"[<>]", "", title).strip()
    if "#shorts" not in title.lower() and len(title) <= 91:
        title += " #Shorts"
    return title[:100]


def build_description(description: str, hashtags: list[str]) -> str:
    tags = ["#Shorts"] + [h for h in hashtags if h.lower() != "#shorts"][:5]
    text = re.sub(r"[<>]", "", f"{description.strip()}\n\n{' '.join(tags)}")
    return text.encode("utf-8")[:4900].decode("utf-8", "ignore")


def clean_tags(tags: list[str]) -> list[str]:
    result, total = [], 0
    for tag in ["Shorts", *tags]:
        tag = re.sub(r"[<>,\"]", "", tag).strip()
        cost = len(tag) + (2 if " " in tag else 0) + 1
        if tag and tag.lower() not in {t.lower() for t in result} and total + cost <= 480:
            result.append(tag)
            total += cost
    return result


def upload_video(video_path: Path, title: str, description: str, tags: list[str], category_id: str,
                 privacy: str = config.UPLOAD_MODE, youtube=None) -> str:
    youtube = youtube or youtube_client()
    body = {
        "snippet": {"title": clean_title(title), "description": description, "tags": clean_tags(tags),
                    "categoryId": category_id, "defaultLanguage": config.LANGUAGE},
        "status": {"privacyStatus": privacy, "selfDeclaredMadeForKids": False,
                   "containsSyntheticMedia": config.CONTAINS_SYNTHETIC_MEDIA},
        "paidProductPlacementDetails": {"hasPaidProductPlacement": False},
    }
    media = MediaFileUpload(str(video_path), mimetype="video/mp4", chunksize=8 * 1024 * 1024, resumable=True)
    request = youtube.videos().insert(part=",".join(body), body=body, media_body=media)
    response, retries = None, 0
    while response is None:
        try:
            status, response = request.next_chunk()
            if status:
                log.info("Upload %d%%", int(status.progress() * 100))
        except HttpError as exc:
            if exc.resp.status not in {500, 502, 503, 504} or retries >= 6:
                raise
            retries += 1
            time.sleep(2 ** retries + random.random())
        except (OSError, httplib2.HttpLib2Error) as exc:
            if retries >= 6:
                raise
            retries += 1
            log.warning("Upload interrupted (%s); resuming", exc)
            time.sleep(2 ** retries + random.random())
    log.info("Uploaded as %s: https://youtube.com/shorts/%s", privacy, response["id"])
    return response["id"]


def set_thumbnail(youtube, video_id: str, image: Path, wait_seconds: int = 300) -> bool:
    """Custom Shorts covers need processing to finish and a phone-verified channel; failure is harmless."""
    try:
        deadline = time.time() + wait_seconds
        while time.time() < deadline:
            items = youtube.videos().list(part="processingDetails", id=video_id).execute().get("items", [])
            state = items[0].get("processingDetails", {}).get("processingStatus") if items else None
            if state != "processing":
                break
            time.sleep(20)
        youtube.thumbnails().set(videoId=video_id, media_body=MediaFileUpload(str(image))).execute()
        log.info("Custom cover set")
        return True
    except (HttpError, OSError, httplib2.HttpLib2Error) as exc:
        log.warning("Could not set the cover (video is still uploaded): %s", exc)
        return False
