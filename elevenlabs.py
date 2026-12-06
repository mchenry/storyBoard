"""ElevenLabs API client: voices, credit balance, speech-to-text, voice isolation, voice changer.

Docs: https://elevenlabs.io/docs/api-reference/ . Auth is the xi-api-key header. Errors come back
as {"detail": {...}} (an object with type/code/message) or, for validation, {"detail": [...]}.

Key: ELEVENLABS_API_KEY, or elevenlabs_key.txt next to this file.

Cost: these endpoints don't report what they charged, so callers read the credit balance before
and after (subscription()["character_count"] counts credits used this period). The rates used
for estimates are below (ElevenLabs pricing pages, Dec 2026).
"""

import json
import os
from pathlib import Path

import requests

BASE = "https://api.elevenlabs.io"
ROOT = Path(__file__).resolve().parent

STT_MODEL = "scribe_v3"
STS_MODEL = "eleven_multilingual_sts_v2"

# Credits per minute of audio, and USD per minute at API list prices.
CREDITS_PER_MIN = {"transcribe": 330, "isolate": 1000, "voice_change": 1000}
USD_PER_MIN = {"transcribe": 0.20 / 60, "isolate": 0.12, "voice_change": 0.12}


def estimate(seconds, steps):
    """Credits and list-price USD for running these steps on `seconds` of audio."""
    minutes = seconds / 60
    credits = round(sum(CREDITS_PER_MIN[s] for s in steps) * minutes)
    usd = round(sum(USD_PER_MIN[s] for s in steps) * minutes, 4)
    return {"credits": credits, "usd": usd, "steps": list(steps), "seconds": round(seconds, 2)}


class ElevenLabsError(Exception):
    def __init__(self, status, code, msg):
        super().__init__(f"ElevenLabs error {status}{f' ({code})' if code else ''}: {msg}")
        self.status, self.code = status, code


HINTS = {
    "insufficient_credits": "not enough ElevenLabs credits",
    "invalid_api_key": "the ElevenLabs key isn't valid",
    "missing_api_key": "no ElevenLabs key was sent",
    "voice_not_found": "that voice isn't on this ElevenLabs account",
    "rate_limit_exceeded": "too many requests; try again shortly",
    "concurrent_limit_exceeded": "too many requests at once; try again shortly",
    "audio_too_short": "the clip's sound is too short",
}


def api_key():
    key = os.environ.get("ELEVENLABS_API_KEY")
    if not key and (ROOT / "elevenlabs_key.txt").exists():
        key = (ROOT / "elevenlabs_key.txt").read_text().strip()
    return key


def _call(method, path, raw=False, **kw):
    key = api_key()
    if not key:
        raise ElevenLabsError(401, "missing_api_key", "no key: set ELEVENLABS_API_KEY or add storyBoard/elevenlabs_key.txt")
    r = requests.request(method, BASE + path, headers={"xi-api-key": key}, timeout=kw.pop("timeout", 180), **kw)
    if r.status_code >= 400:
        code, msg = None, r.text[:300] or r.reason
        try:
            detail = r.json().get("detail")
            if isinstance(detail, dict):
                code, msg = detail.get("code") or detail.get("status"), detail.get("message") or msg
            elif isinstance(detail, list) and detail:
                msg = "; ".join(str(d.get("msg", d)) for d in detail)
            elif isinstance(detail, str):
                msg = detail
        except ValueError:
            pass
        hint = HINTS.get(code)
        raise ElevenLabsError(r.status_code, code, f"{msg}{f' ({hint})' if hint else ''}")
    return r.content if raw else r.json()


def voices():
    """Every voice on the account: [{voice_id, name, category, labels, preview_url}], by name."""
    out, token = [], None
    for _ in range(10):  # at most 1,000 voices
        params = {"page_size": 100, "sort": "name", "sort_direction": "asc", "include_total_count": "false"}
        if token:
            params["next_page_token"] = token
        page = _call("GET", "/v2/voices", params=params, timeout=30)
        for v in page.get("voices", []):
            out.append({k: v.get(k) for k in ("voice_id", "name", "category", "labels", "preview_url", "description")})
        token = page.get("next_page_token")
        if not page.get("has_more") or not token:
            break
    return out


def subscription():
    """Plan and usage: tier, character_count (credits used this period), character_limit, ..."""
    return _call("GET", "/v1/user/subscription", timeout=30)


def credits_used():
    """Credits used so far this billing period, or None if it can't be read."""
    try:
        return subscription().get("character_count")
    except Exception:
        return None


def transcribe(audio_file):
    """Speech-to-text with speaker labels and word timings:
    {"text", "language_code", "words": [{"text", "type", "start", "end", "speaker_id"}, ...]}."""
    with open(audio_file, "rb") as f:
        return _call("POST", "/v1/speech-to-text",
                     files={"file": (Path(audio_file).name, f)},
                     data={"model_id": STT_MODEL, "diarize": "true", "timestamps_granularity": "word",
                           "tag_audio_events": "false"})


def isolate(audio_file):
    """The speech in the file with background removed (audio bytes; ffmpeg reads the format)."""
    with open(audio_file, "rb") as f:
        return _call("POST", "/v1/audio-isolation", raw=True, files={"audio": (Path(audio_file).name, f)})


def change_voice(audio_file, voice_id, settings=None):
    """Re-voices the speech in the file with voice_id, keeping its timing and delivery (WAV bytes...
    or MP3 if the plan doesn't allow WAV output)."""
    data = {"model_id": STS_MODEL, "remove_background_noise": "false"}
    if settings:
        data["voice_settings"] = json.dumps(settings)
    for fmt in ("wav_44100", "mp3_44100_128"):  # 44.1 kHz WAV needs a Pro plan; fall back to MP3
        try:
            with open(audio_file, "rb") as f:
                return _call("POST", f"/v1/voice-changer/{voice_id}", raw=True, params={"output_format": fmt},
                             files={"audio": (Path(audio_file).name, f)}, data=data)
        except ElevenLabsError as e:
            if fmt == "wav_44100" and e.status in (400, 403, 422) and "format" in str(e).lower():
                continue
            raise
