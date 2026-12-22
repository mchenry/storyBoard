"""NCSA Lumen (an OpenAI-compatible model gateway): writes scripts and scenes.

Key: LUMEN_API_KEY, or lumen_key.txt next to this file. Model: STORYBOARD_LUMEN_MODEL, default
glm-5.3. Prices come from the gateway's own model list (per million tokens), read once.
"""

import json
import os
import re
from pathlib import Path

import requests

BASE_URL = "https://lumen.ncsa.illinois.edu/v1"
MODEL = os.environ.get("STORYBOARD_LUMEN_MODEL", "glm-5.3")
ROOT = Path(__file__).resolve().parent
_prices = {}


class LumenError(Exception):
    pass


def api_key():
    key = os.environ.get("LUMEN_API_KEY")
    if not key and (ROOT / "lumen_key.txt").exists():
        key = (ROOT / "lumen_key.txt").read_text().strip()
    return key or None


def _headers():
    key = api_key()
    if not key:
        raise LumenError("no Lumen key: set LUMEN_API_KEY or add storyBoard/lumen_key.txt")
    return {"Authorization": f"Bearer {key}"}


def prices(model):
    """(input, output) USD per million tokens, from /models; None if it doesn't say."""
    if model not in _prices:
        try:
            r = requests.get(f"{BASE_URL}/models", headers=_headers(), timeout=20)
            r.raise_for_status()
            for m in r.json().get("data", []):
                i, o = m.get("input_cost_per_million"), m.get("output_cost_per_million")
                _prices[m["id"]] = (i, o) if i is not None and o is not None else None
        except Exception:
            return None
    return _prices.get(model)


def chat(messages, model=None, timeout=600):
    """Returns (reply text, usage {model, input_tokens, output_tokens, usd})."""
    model = model or MODEL
    try:
        r = requests.post(f"{BASE_URL}/chat/completions", headers=_headers(), timeout=timeout,
                          json={"model": model, "messages": messages})
    except requests.RequestException as e:
        raise LumenError(f"couldn't reach Lumen: {str(e)[:200]}")
    if r.status_code != 200:
        try:
            msg = r.json().get("error", {}).get("message") or r.text
        except ValueError:
            msg = r.text
        raise LumenError(f"Lumen error {r.status_code}: {str(msg)[:300]}")
    data = r.json()
    text = (data.get("choices") or [{}])[0].get("message", {}).get("content") or ""
    u = data.get("usage") or {}
    usage = {"model": model, "input_tokens": u.get("prompt_tokens", 0),
             "output_tokens": u.get("completion_tokens", 0), "usd": None}
    p = prices(model)
    if p:
        usage["usd"] = round(usage["input_tokens"] * p[0] / 1e6 + usage["output_tokens"] * p[1] / 1e6, 6)
    return text, usage


def parse_json(text):
    """The JSON object in a reply, tolerating thinking blocks and ``` fences around it."""
    text = re.sub(r"<think>.*?</think>", "", text, flags=re.S)
    m = re.search(r"```(?:json)?\s*(\{.*\})\s*```", text, re.S)
    body = m.group(1) if m else text[text.find("{"): text.rfind("}") + 1]
    try:
        return json.loads(body)
    except ValueError:
        raise LumenError("Lumen's reply wasn't the expected JSON; try again")
