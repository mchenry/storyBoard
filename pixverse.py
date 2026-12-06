"""PixVerse API client: image and media upload, image-to-video, lip sync, task status, balance,
and credit pricing.

Docs: https://docs.platform.pixverse.ai/ (index: /llms.txt). Every call sends the API-KEY header
and a fresh Ai-trace-id UUID; replies are {"ErrCode": 0, "ErrMsg": ..., "Resp": {...}}, and a
non-zero ErrCode is an error even when the HTTP status is 200.

Key: PIXVERSE_API_KEY, or pixverse_key.txt next to this file.
"""

import os
import uuid
from pathlib import Path

import requests

BASE = "https://app-api.pixverse.ai/openapi/v2"
ROOT = Path(__file__).resolve().parent

# Status codes from GET /video/result/{id}
DONE, GENERATING, MODERATION_FAILED, FAILED = 1, 5, 7, 8

USD_PER_CREDIT = 1 / 225  # "225 Credits = USD 1" (pricing page, Dec 2026)

QUALITIES = ["360p", "540p", "720p", "1080p"]

# Models offered in the UI, with the durations each accepts (from the image-to-video docs).
MODELS = {
    "v6": {"label": "V6", "durations": list(range(1, 16)), "audio": True},
    "c1": {"label": "C1", "durations": list(range(1, 16)), "audio": True},
    "v5.6": {"label": "V5.6", "durations": [5, 8, 10], "audio": True},
    "v5.5": {"label": "V5.5", "durations": [5, 8, 10], "audio": True},
    "v5": {"label": "V5", "durations": [5, 8], "audio": False},
}

# Credits, from https://docs.platform.pixverse.ai/pixverse-api-pricing-2394995m0.md (Dec 2026).
# Per second for C1/V6: {audio: [360p, 540p, 720p, 1080p]}
PER_SECOND = {
    "c1": {False: [6, 8, 10, 19], True: [8, 10, 13, 24]},
    "v6": {False: [5, 7, 9, 18], True: [7, 9, 12, 23]},
}
# Fixed per request for the others: {(duration, audio): [360p, 540p, 720p, 1080p]}; None = not offered.
PER_REQUEST = {
    "v5.6": {(5, False): [35, 35, 45, 75], (5, True): [80, 80, 90, 120],
             (8, False): [70, 70, 90, 150], (8, True): [115, 115, 135, 195],
             (10, False): [77, 77, 99, None], (10, True): [122, 122, 144, None]},
    "v5.5": {(5, False): [45, 45, 60, 120], (5, True): [55, 55, 70, 130],
             (8, False): [90, 90, 120, 240], (8, True): [100, 100, 130, 250],
             (10, False): [99, 99, 132, None], (10, True): [109, 109, 142, None]},
    "v5": {(5, False): [45, 45, 60, 120], (8, False): [90, 90, 120, 240]},
}


# Lip sync ("Speech (Lip Sync)", uploaded audio): 4 credits per second of audio, rounded up.
LIPSYNC_CREDITS_PER_SECOND = 4


def lipsync_estimate(audio_seconds):
    import math
    return LIPSYNC_CREDITS_PER_SECOND * math.ceil(max(audio_seconds, 0.01) - 1e-6)


def estimate(model, quality, duration, audio):
    """Credits PixVerse should charge, from the pricing table, or None if this combination isn't
    in it (PixVerse may still accept it; the real charge comes back from the API)."""
    if quality not in QUALITIES:
        return None
    q = QUALITIES.index(quality)
    if model in PER_SECOND:
        return PER_SECOND[model][bool(audio)][q] * int(duration)
    row = PER_REQUEST.get(model, {}).get((int(duration), bool(audio)))
    return row[q] if row else None


def usd(credits):
    return None if credits is None else round(credits * USD_PER_CREDIT, 4)


def options():
    """What the UI needs to build its form and price it."""
    return {"models": MODELS, "qualities": QUALITIES, "usd_per_credit": USD_PER_CREDIT,
            "lipsync_credits_per_second": LIPSYNC_CREDITS_PER_SECOND,
            "per_second": {m: {str(a).lower(): v for a, v in t.items()} for m, t in PER_SECOND.items()},
            "per_request": {m: {f"{d}-{str(a).lower()}": v for (d, a), v in t.items()}
                            for m, t in PER_REQUEST.items()}}


class PixVerseError(Exception):
    def __init__(self, code, msg):
        super().__init__(f"PixVerse error {code}: {msg}")
        self.code = code


HINTS = {
    10004: "no API key was sent",
    10005: "the API key isn't recognized",
    500090: "not enough PixVerse credits",
    500044: "too many videos generating at once for this account; wait for one to finish",
    712008: "requests too fast; try again shortly",
    500052: "the prompt or image failed content moderation",
    500054: "the prompt or image failed content moderation",
    500063: "the prompt or image failed content moderation",
}


def api_key():
    key = os.environ.get("PIXVERSE_API_KEY")
    if not key and (ROOT / "pixverse_key.txt").exists():
        key = (ROOT / "pixverse_key.txt").read_text().strip()
    return key


def _headers():
    key = api_key()
    if not key:
        raise PixVerseError(10004, "no PixVerse key: set PIXVERSE_API_KEY or add storyBoard/pixverse_key.txt")
    return {"API-KEY": key, "Ai-trace-id": str(uuid.uuid4())}


def _call(method, path, **kw):
    r = requests.request(method, BASE + path, headers=_headers(), timeout=kw.pop("timeout", 60), **kw)
    try:
        data = r.json()
    except ValueError:
        raise PixVerseError(r.status_code, r.text[:300] or r.reason)
    code = data.get("ErrCode")
    if code != 0:
        msg = data.get("ErrMsg") or "unknown error"
        detail = (data.get("Error") or {}).get("Message")
        hint = HINTS.get(code)
        raise PixVerseError(code, "; ".join(x for x in (msg, detail, hint) if x))
    return data.get("Resp") or {}


def upload_image(path):
    """Uploads a local image; returns its img_id."""
    with open(path, "rb") as f:
        resp = _call("POST", "/image/upload", files={"image": (Path(path).name, f, "image/png")}, timeout=120)
    return resp["img_id"]


def image_to_video(img_id, prompt, model, duration, quality, audio=False, seed=None):
    """Starts a generation; returns (video_id, credits charged)."""
    body = {"img_id": img_id, "prompt": prompt, "model": model, "duration": int(duration), "quality": quality}
    if MODELS.get(model, {}).get("audio"):
        body["generate_audio_switch"] = bool(audio)
    if seed not in (None, ""):
        body["seed"] = int(seed)
    resp = _call("POST", "/video/img/generate", json=body)
    return resp["video_id"], resp.get("credits")


def upload_media(path, mime):
    """Uploads a local video or audio file (POST /media/upload); returns its media_id."""
    with open(path, "rb") as f:
        resp = _call("POST", "/media/upload", files={"file": (Path(path).name, f, mime)}, timeout=300)
    return resp["media_id"]


def lip_sync(video_media_id, audio_media_id):
    """Re-animates the mouth in an uploaded video to match an uploaded audio file
    (POST /video/lip_sync/generate). Returns (video_id, credits charged); poll result(video_id)."""
    resp = _call("POST", "/video/lip_sync/generate",
                 json={"video_media_id": int(video_media_id), "audio_media_id": int(audio_media_id)})
    return resp["video_id"], resp.get("credits")


def result(video_id):
    """The task's status record: status, url (when status is DONE), credits, size, ..."""
    return _call("GET", f"/video/result/{video_id}", timeout=30)


def balance():
    """Remaining credits: {"credit_monthly": n, "credit_package": n, ...}."""
    return _call("GET", "/account/balance", timeout=30)


def download(url, dest):
    with requests.get(url, stream=True, timeout=300) as r:
        r.raise_for_status()
        tmp = Path(str(dest) + ".part")
        with open(tmp, "wb") as f:
            for chunk in r.iter_content(1 << 16):
                f.write(chunk)
        tmp.replace(dest)
