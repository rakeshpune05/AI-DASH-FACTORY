"""Audio: voiceover with word-level timestamps (edge-tts, ElevenLabs optional) and background music."""
from __future__ import annotations

import asyncio
import base64
import logging
import random
import re
import subprocess
import time
from dataclasses import dataclass
from difflib import SequenceMatcher
from pathlib import Path

import requests

import config

log = logging.getLogger("autopilot.voice")

MIN_SECONDS, MAX_SECONDS = 40.0, 55.0

MUSIC_EXT = {".mp3", ".wav", ".m4a", ".aac", ".ogg", ".flac"}
PAD_SECONDS = 96  # longer than any Short, so the track never has to loop
# Four-chord progressions (Hz), eight seconds per chord.
PROGRESSIONS = (
    ((110.00, 220.00, 261.63, 329.63), (87.31, 174.61, 220.00, 261.63),
     (130.81, 196.00, 261.63, 329.63), (98.00, 196.00, 246.94, 293.66)),   # Am F C G
    ((146.83, 220.00, 293.66, 349.23), (116.54, 233.08, 293.66, 349.23),
     (87.31, 220.00, 261.63, 349.23), (130.81, 196.00, 261.63, 329.63)),   # Dm Bb F C
)


@dataclass
class Word:
    text: str
    start: float
    end: float
    scene: int = 0


def audio_duration(path: Path) -> float:
    result = subprocess.run(
        [config.ffprobe_path(), "-v", "error", "-show_entries", "format=duration", "-of", "csv=p=0", str(path)],
        capture_output=True, text=True, check=True)
    return float(result.stdout.strip())


def _norm(text: str) -> str:
    return re.sub(r"[\W_]+", "", text.lower())


def align_words(scene_texts: list[str], timed: list[Word], duration: float) -> list[Word]:
    """Give every script word (with its punctuation) a time, using the TTS engine's word marks."""
    script = [Word(token, -1.0, -1.0, index)
              for index, text in enumerate(scene_texts) for token in text.split() if _norm(token)]
    matcher = SequenceMatcher(None, [_norm(w.text) for w in script], [_norm(w.text) for w in timed],
                              autojunk=False)
    for block in matcher.get_matching_blocks():
        for offset in range(block.size):
            source = timed[block.b + offset]
            script[block.a + offset].start = source.start
            script[block.a + offset].end = source.end

    # Spread unmatched runs (numbers read aloud, symbols) across the gap, weighted by word length.
    i = 0
    while i < len(script):
        if script[i].start >= 0:
            i += 1
            continue
        j = i
        while j < len(script) and script[j].start < 0:
            j += 1
        left = script[i - 1].end if i else 0.0
        right = script[j].start if j < len(script) else duration
        total = sum(len(w.text) + 1 for w in script[i:j])
        cursor = left
        for word in script[i:j]:
            word.start = cursor
            cursor += max(0.0, right - left) * (len(word.text) + 1) / total
            word.end = cursor
        i = j
    return script


async def _edge_stream(text: str, voice: str, rate: int, out: Path) -> list[Word]:
    import edge_tts

    communicate = edge_tts.Communicate(text, voice, rate=f"{rate:+d}%", boundary="WordBoundary")
    words: list[Word] = []
    with open(out, "wb") as handle:
        async for chunk in communicate.stream():
            if chunk["type"] == "audio":
                handle.write(chunk["data"])
            elif chunk["type"] == "WordBoundary":
                start = chunk["offset"] / 10_000_000
                words.append(Word(chunk["text"], start, start + chunk["duration"] / 10_000_000))
    return words


def _edge(text: str, voice: str, rate: int, out: Path) -> list[Word]:
    for attempt in range(1, 4):
        try:
            words = asyncio.run(_edge_stream(text, voice, rate, out))
            if out.stat().st_size > 0:
                return words
            raise RuntimeError("edge-tts returned no audio")
        except Exception as exc:  # network, websocket and service errors
            if attempt == 3:
                raise RuntimeError(f"edge-tts failed: {exc}. Try: pip install -U edge-tts") from exc
            log.warning("edge-tts attempt %d failed: %s", attempt, exc)
            time.sleep(5 * attempt)
    return []


def _elevenlabs(text: str, out: Path) -> list[Word]:
    response = requests.post(
        f"https://api.elevenlabs.io/v1/text-to-speech/{config.ELEVENLABS_VOICE_ID}/with-timestamps",
        headers={"xi-api-key": config.ELEVENLABS_API_KEY},
        params={"output_format": "mp3_44100_128"},
        json={"text": text, "model_id": config.ELEVENLABS_MODEL},
        timeout=180)
    response.raise_for_status()
    payload = response.json()
    out.write_bytes(base64.b64decode(payload["audio_base64"]))
    alignment = payload["alignment"]
    words: list[Word] = []
    current, start, end = "", 0.0, 0.0
    for char, t0, t1 in zip(alignment["characters"], alignment["character_start_times_seconds"],
                            alignment["character_end_times_seconds"]):
        if char.isspace():
            if current:
                words.append(Word(current, start, end))
            current = ""
            continue
        if not current:
            start = t0
        current, end = current + char, t1
    if current:
        words.append(Word(current, start, end))
    return words


def synthesize(scene_texts: list[str], out: Path, voice: str) -> tuple[list[Word], float]:
    """Create the narration mp3; returns script words with timestamps and the duration in seconds."""
    text = " ".join(t.strip() for t in scene_texts)
    if config.TTS_ENGINE == "elevenlabs" and config.ELEVENLABS_API_KEY and config.ELEVENLABS_VOICE_ID:
        try:
            timed = _elevenlabs(text, out)
            duration = audio_duration(out)
            return align_words(scene_texts, timed, duration), duration
        except (requests.RequestException, KeyError, ValueError) as exc:
            log.warning("ElevenLabs failed (%s); falling back to edge-tts", type(exc).__name__)

    rate = config.EDGE_RATE
    timed = _edge(text, voice, rate, out)
    duration = audio_duration(out)
    target = MIN_SECONDS + 2 if duration < MIN_SECONDS else MAX_SECONDS - 2 if duration > MAX_SECONDS else None
    if target:
        adjusted = max(-12, min(30, round(((1 + rate / 100) * duration / target - 1) * 100)))
        log.info("Voiceover is %.1fs; re-recording at rate %+d%%", duration, adjusted)
        timed = _edge(text, voice, adjusted, out)
        duration = audio_duration(out)
    if not timed:
        log.warning("No word marks received; caption timing will be estimated")
    return align_words(scene_texts, timed, duration), duration


def _pad_expression(chords: tuple, detune: float) -> str:
    """Sine chords that cross-fade into each other; the envelopes always add up to one."""
    voices = []
    for index, chord in enumerate(chords):
        envelope = f"clip((6-abs(mod(t-{index * 8 + 4}+16,32)-16))/4,0,1)"
        tones = "+".join(f"{gain}*sin(2*PI*{freq * detune:.3f}*t)"
                         for freq, gain in zip(chord, (0.16, 0.12, 0.09, 0.07)))
        voices.append(f"{envelope}*({tones})")
    return "+".join(voices)


def synthesize_ambient(out: Path, variant: int) -> None:
    """Make a soft ambient pad from plain sine waves: original audio, nothing sampled or downloaded."""
    chords = PROGRESSIONS[variant % len(PROGRESSIONS)]
    source = (f"aevalsrc=exprs='{_pad_expression(chords, 1.0)}|{_pad_expression(chords, 1.003)}'"
              f":s=16000:d={PAD_SECONDS}")
    effects = ("lowpass=f=900,tremolo=f=0.15:d=0.2,aecho=0.8:0.6:180|310:0.25|0.18,"
               "afade=t=in:d=2,loudnorm=I=-16:TP=-2:LRA=11,aresample=48000")
    partial = out.with_name(out.stem + ".part.m4a")
    subprocess.run([config.ffmpeg_path(), "-y", "-hide_banner", "-loglevel", "error", "-f", "lavfi", "-i", source,
                    "-af", effects, "-c:a", "aac", "-b:a", "160k", str(partial)],
                   capture_output=True, text=True, check=True)
    partial.replace(out)


def background_music(rng: random.Random) -> Path | None:
    """Your own track from assets/music if there is one, otherwise a synthesized pad. Never raises."""
    tracks = sorted(p for p in config.MUSIC_DIR.rglob("*") if p.suffix.lower() in MUSIC_EXT)
    if tracks:
        return rng.choice(tracks)
    variant = rng.randrange(len(PROGRESSIONS))
    out = config.CACHE_DIR / f"ambient_{variant}.m4a"
    try:
        if not out.exists():
            log.info("assets/music is empty; synthesizing an ambient track")
            synthesize_ambient(out, variant)
        return out
    except (OSError, subprocess.SubprocessError) as exc:
        log.warning("Could not synthesize music; rendering voice only (%s)",
                    str(getattr(exc, "stderr", "") or exc)[-300:])
        return None
