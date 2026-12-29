"""Central configuration: .env loading, paths, FFmpeg discovery and the AI provider router."""
from __future__ import annotations

import json
import logging
import os
import re
import shutil
import time
from pathlib import Path
from typing import Any

import requests
from dotenv import load_dotenv

BASE_DIR = Path(__file__).resolve().parent
load_dotenv(BASE_DIR / ".env", encoding="utf-8-sig")

log = logging.getLogger("autopilot.config")


def _str(name: str, default: str = "") -> str:
    value = os.getenv(name, "").strip()
    return value if value else default


def _int(name: str, default: int) -> int:
    try:
        return int(_str(name, str(default)))
    except ValueError:
        log.warning("%s is not a whole number; using %s", name, default)
        return default


def _bool(name: str, default: bool) -> bool:
    return _str(name, str(default)).lower() in {"1", "true", "yes", "on"}


def _path(name: str, default: str) -> Path:
    path = Path(_str(name, default))
    return path if path.is_absolute() else BASE_DIR / path


# ---------------------------------------------------------------- paths
DB_PATH = _path("DB_PATH", "yt_autopilot.db")
OUTPUT_DIR = _path("OUTPUT_DIR", "output")
WORK_DIR = _path("WORK_DIR", "work")
CACHE_DIR = _path("CACHE_DIR", "assets/cache")
LOG_DIR = _path("LOG_DIR", "logs")
BROLL_DIR = _path("BROLL_DIR", "assets/broll")
MUSIC_DIR = _path("MUSIC_DIR", "assets/music")
FONTS_DIR = _path("FONTS_DIR", "assets/fonts")
CLIENT_SECRET_FILE = _path("CLIENT_SECRET_FILE", "client_secret.json")
TOKEN_FILE = _path("TOKEN_FILE", "token.json")


def ensure_dirs() -> None:
    for folder in (OUTPUT_DIR, WORK_DIR, CACHE_DIR, LOG_DIR, BROLL_DIR, MUSIC_DIR, FONTS_DIR):
        folder.mkdir(parents=True, exist_ok=True)


# ---------------------------------------------------------------- upload
_mode = _str("UPLOAD_MODE", "private").lower()
UPLOAD_MODE = _mode if _mode in {"private", "unlisted", "public"} else "private"
CONTAINS_SYNTHETIC_MEDIA = _bool("CONTAINS_SYNTHETIC_MEDIA", False)
SET_THUMBNAIL = _bool("SET_THUMBNAIL", True)
UNATTENDED = _bool("YTAP_UNATTENDED", False)

# ---------------------------------------------------------------- research
YOUTUBE_API_KEY = _str("YOUTUBE_API_KEY")
REGION_CODE = _str("REGION_CODE", "US").upper()
LANGUAGE = _str("LANGUAGE", "en")
PIVOT_AFTER_VIDEOS = _int("PIVOT_AFTER_VIDEOS", 7)
PIVOT_MIN_MEDIAN_VIEWS = _int("PIVOT_MIN_MEDIAN_VIEWS", 300)
PIVOT_MIN_AVG_VIEW_PCT = _int("PIVOT_MIN_AVG_VIEW_PCT", 55)

# ---------------------------------------------------------------- media
# No media keys are needed. Wikimedia asks for a way to reach the operator, so set MEDIA_CONTACT
# to your email address or channel URL; without it Commons may throttle or block requests.
MEDIA_CONTACT = _str("MEDIA_CONTACT")
USER_AGENT = "YT_AutoPilot/2.0 ({}) python-requests/{}".format(
    MEDIA_CONTACT.encode("ascii", "ignore").decode() or "personal video tool", requests.__version__)
VIDEO_ENCODER = _str("VIDEO_ENCODER", "auto").lower()
FPS = _int("FPS", 30)
CAPTION_FONT = _str("CAPTION_FONT", "Arial Black")
MUSIC_VOLUME = float(_str("MUSIC_VOLUME", "0.09"))

TTS_ENGINE = _str("TTS_ENGINE", "edge").lower()
EDGE_VOICES = [v.strip() for v in _str(
    "EDGE_VOICES", "en-US-AndrewNeural,en-US-AvaNeural,en-US-BrianNeural,en-US-EmmaNeural"
).split(",") if v.strip()]
EDGE_RATE = _int("EDGE_RATE", 6)
ELEVENLABS_API_KEY = _str("ELEVENLABS_API_KEY")
ELEVENLABS_VOICE_ID = _str("ELEVENLABS_VOICE_ID")
ELEVENLABS_MODEL = _str("ELEVENLABS_MODEL", "eleven_multilingual_v2")

# ---------------------------------------------------------------- comments
AUTO_REPLY = _bool("AUTO_REPLY", False)
MAX_REPLIES_PER_RUN = _int("MAX_REPLIES_PER_RUN", 5)

# ---------------------------------------------------------------- AI providers
AI_PROVIDER = _str("AI_PROVIDER", "auto").lower()
GEMINI_API_KEY = _str("GEMINI_API_KEY")
GEMINI_MODEL = _str("GEMINI_MODEL", "gemini-3.5-flash-lite")
ANTHROPIC_API_KEY = _str("ANTHROPIC_API_KEY")
CLAUDE_MODEL = _str("CLAUDE_MODEL", "claude-haiku-5-5")
OLLAMA_URL = _str("OLLAMA_URL", "http://localhost:11434").rstrip("/")
OLLAMA_MODEL = _str("OLLAMA_MODEL", "llama3.2:3b")


def _find_binary(env_name: str, exe: str) -> str:
    configured = _str(env_name)
    if configured:
        if Path(configured).is_file():
            return configured
        log.warning("%s points to a missing file: %s", env_name, configured)
    found = shutil.which(exe)
    if found:
        return found
    for candidate in (BASE_DIR / "ffmpeg" / "bin" / f"{exe}.exe", Path(f"C:/ffmpeg/bin/{exe}.exe")):
        if candidate.is_file():
            return str(candidate)
    raise FileNotFoundError(f"{exe} not found. Install FFmpeg or set {env_name} in .env (see README).")


def ffmpeg_path() -> str:
    return _find_binary("FFMPEG_PATH", "ffmpeg")


def ffprobe_path() -> str:
    return _find_binary("FFPROBE_PATH", "ffprobe")


class AIError(RuntimeError):
    """Raised when no AI provider returns usable JSON."""


def extract_json(text: str) -> dict[str, Any]:
    """Parse a model reply that should be one JSON object, tolerating fences and stray prose."""
    cleaned = re.sub(r"<think>.*?</think>", "", text, flags=re.DOTALL).strip()
    cleaned = re.sub(r"^```(?:json)?\s*|\s*```$", "", cleaned)
    start = cleaned.find("{")
    if start < 0:
        raise ValueError("reply contains no JSON object")
    data, _ = json.JSONDecoder(strict=False).raw_decode(cleaned[start:])
    if not isinstance(data, dict):
        raise ValueError("reply is not a JSON object")
    return data


class AIRouter:
    """Tries Gemini, Claude and local Ollama in order until one returns valid JSON."""

    def __init__(self, preferred: str = AI_PROVIDER) -> None:
        self.preferred = preferred

    def providers(self) -> list[str]:
        available = []
        if GEMINI_API_KEY:
            available.append("gemini")
        if ANTHROPIC_API_KEY:
            available.append("claude")
        available.append("ollama")
        if self.preferred in {"gemini", "claude", "ollama"}:
            available = [self.preferred] + [p for p in available if p != self.preferred]
            if self.preferred == "gemini" and not GEMINI_API_KEY:
                available.remove("gemini")
            if self.preferred == "claude" and not ANTHROPIC_API_KEY:
                available.remove("claude")
        return available

    def generate_json(self, system: str, prompt: str) -> dict[str, Any]:
        errors: list[str] = []
        for provider in self.providers():
            for attempt in range(3):
                try:
                    return extract_json(getattr(self, f"_{provider}")(system, prompt))
                except requests.ConnectionError as exc:
                    errors.append(f"{provider}: not reachable ({type(exc).__name__})")
                    break
                except requests.HTTPError as exc:
                    status = exc.response.status_code if exc.response is not None else 0
                    errors.append(f"{provider}: HTTP {status}")
                    if status not in {408, 429, 500, 502, 503, 529}:
                        break
                    time.sleep(8 * (attempt + 1))
                except (requests.RequestException, ValueError, KeyError, IndexError) as exc:
                    if provider == "ollama" and isinstance(exc, requests.Timeout):
                        errors.append("ollama: timed out")
                        break
                    errors.append(f"{provider}: {type(exc).__name__}: {str(exc)[:120]}")
                    time.sleep(2)
            log.warning("AI provider %s failed; trying the next one", provider)
        raise AIError("All AI providers failed -> " + " | ".join(errors[-6:]))

    def _gemini(self, system: str, prompt: str) -> str:
        response = requests.post(
            f"https://generativelanguage.googleapis.com/v1beta/models/{GEMINI_MODEL}:generateContent",
            headers={"x-goog-api-key": GEMINI_API_KEY},
            json={
                "systemInstruction": {"parts": [{"text": system}]},
                "contents": [{"role": "user", "parts": [{"text": prompt}]}],
                "generationConfig": {"responseMimeType": "application/json", "maxOutputTokens": 8192},
            },
            timeout=120,
        )
        response.raise_for_status()
        parts = response.json()["candidates"][0]["content"]["parts"]
        return "".join(p.get("text", "") for p in parts if not p.get("thought"))

    def _claude(self, system: str, prompt: str) -> str:
        response = requests.post(
            "https://api.anthropic.com/v1/messages",
            headers={"x-api-key": ANTHROPIC_API_KEY, "anthropic-version": "2023-06-01"},
            json={"model": CLAUDE_MODEL, "max_tokens": 8192, "system": system,
                  "messages": [{"role": "user", "content": prompt}]},
            timeout=180,
        )
        response.raise_for_status()
        return "".join(b.get("text", "") for b in response.json()["content"] if b.get("type") == "text")

    def _ollama(self, system: str, prompt: str) -> str:
        response = requests.post(
            f"{OLLAMA_URL}/api/chat",
            json={"model": OLLAMA_MODEL, "stream": False, "format": "json",
                  "messages": [{"role": "system", "content": system}, {"role": "user", "content": prompt}],
                  "options": {"num_ctx": 8192, "temperature": 0.8}},
            timeout=900,
        )
        response.raise_for_status()
        return response.json()["message"]["content"]
