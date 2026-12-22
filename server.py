#!/usr/bin/env python3
"""Storyboard: a web storyboard for making AI videos, one tile per scene.

Each project (one video) lives in projects/<slug>/:
    project.json            title, aspect ratio, scene order and every scene's data
    scenes/<scene id>/      that scene's files: uploaded reference images and generated seed images

A scene has a text description and a seed image. Seed images are made with Gemini from a prompt
plus optional reference images (uploads, or any image already in the project, such as the
previous scene's seed, for continuity). Every generated image is kept; one is chosen as the seed.
A seed image then becomes a video clip with PixVerse (image-to-video); every clip is kept too, and
one is chosen as the scene's video. Gemini and PixVerse costs are estimated and totalled per video.

    ./run.sh                          # makes .venv on first use, then serves http://localhost:8100
    .venv/bin/python server.py --port 9000 --host 0.0.0.0

Needs GEMINI_API_KEY (or GOOGLE_API_KEY), from the environment or gemini_key.txt in this folder,
and for video PIXVERSE_API_KEY or pixverse_key.txt.
GEMINI_IMAGE_MODEL picks the image model (default gemini-3.1-flash-image).
"""

import argparse
import asyncio
import hashlib
import io
import json
import logging
import os
import re
import secrets
import shutil
import subprocess
import threading
import time
from pathlib import Path

from fastapi import FastAPI, File, Form, HTTPException, UploadFile
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import FileResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from PIL import Image
from pydantic import BaseModel

import elevenlabs
import firstframe
import lumen
import music
import pixverse
import redub

ROOT = Path(__file__).resolve().parent
PROJECTS = ROOT / "projects"
STATIC = ROOT / "static"

IMAGE_MODEL = os.environ.get("GEMINI_IMAGE_MODEL", "gemini-3.1-flash-image")
ASPECTS = ["16:9", "9:16", "1:1", "4:3", "3:4", "21:9"]
# USD per 1M tokens: (input, text + thinking output, image output). Paid-tier standard rates from
# https://ai.google.dev/gemini-api/docs/pricing (Nov 2026), same table as UNK/add_character.py.
# Models not listed still report tokens, just no dollar figure.
PRICES = {
    "gemini-3.1-flash-image": (0.50, 3.00, 60.00),
    "gemini-3-pro-image": (2.00, 12.00, 120.00),
}

log = logging.getLogger("storyboard")
lock = threading.RLock()  # project.json read-modify-write

PROJECTS.mkdir(exist_ok=True)
app = FastAPI(title="Storyboard")


# --------------------------------------------------------------------------- storage

def slugify(text):
    s = re.sub(r"[^a-z0-9]+", "-", text.lower()).strip("-")
    return s or "project"


def project_dir(slug):
    if not re.fullmatch(r"[a-z0-9-]+", slug or ""):
        raise HTTPException(400, "bad project name")
    d = PROJECTS / slug
    if not (d / "project.json").exists():
        raise HTTPException(404, "no such project")
    return d


def load(slug):
    return json.loads((project_dir(slug) / "project.json").read_text())


def save(slug, proj):
    path = project_dir(slug) / "project.json"
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(proj, indent=2))
    tmp.replace(path)


def find_scene(proj, sid):
    for s in proj["scenes"]:
        if s["id"] == sid:
            return s
    raise HTTPException(404, "no such scene")


def new_id(prefix):
    return f"{prefix}{time.strftime('%Y%m%d%H%M%S')}{secrets.token_hex(2)}"


def scene_dir(slug, sid):
    d = project_dir(slug) / "scenes" / sid
    d.mkdir(parents=True, exist_ok=True)
    return d


def image_path(slug, ref):
    """ref is '<scene id>/<file name>' within the project."""
    m = re.fullmatch(r"([A-Za-z0-9]+)/([A-Za-z0-9_.-]+)", ref or "")
    if not m:
        raise HTTPException(400, f"bad image reference {ref!r}")
    p = project_dir(slug) / "scenes" / m[1] / m[2]
    if not p.is_file():
        raise HTTPException(404, f"no image {ref}")
    return p


def save_upload(slug, sid, data, stem):
    """Store an uploaded image as PNG in the scene's folder; returns its ref."""
    try:
        img = Image.open(io.BytesIO(data))
        img.load()
    except Exception:
        raise HTTPException(400, "that file isn't an image")
    if img.mode not in ("RGB", "RGBA"):
        img = img.convert("RGBA" if "A" in img.getbands() else "RGB")
    name = f"{stem}_{secrets.token_hex(3)}.png"
    img.save(scene_dir(slug, sid) / name)
    return f"{sid}/{name}"


# --------------------------------------------------------------------------- Gemini

_client = None


def api_key():
    key = os.environ.get("GEMINI_API_KEY") or os.environ.get("GOOGLE_API_KEY")
    if not key and (ROOT / "gemini_key.txt").exists():
        key = (ROOT / "gemini_key.txt").read_text().strip()
    return key


def gemini():
    global _client
    if _client is None:
        key = api_key()
        if not key:
            raise HTTPException(503, "No Gemini key: set GEMINI_API_KEY or put it in storyBoard/gemini_key.txt")
        from google import genai
        _client = genai.Client(api_key=key)
    return _client


class Usage:
    """Tokens and estimated cost of one request, summed over its attempts (a failed attempt
    that got a response is still billed)."""

    def __init__(self, model):
        self.model, self.calls = model, 0
        self.input = self.text = self.image = 0

    def add(self, resp):
        self.calls += 1
        meta = getattr(resp, "usage_metadata", None)
        if meta is None:
            return
        image = sum(d.token_count or 0 for d in meta.candidates_tokens_details or []
                    if "IMAGE" in str(d.modality))
        self.input += meta.prompt_token_count or 0
        self.image += image
        self.text += (meta.candidates_token_count or 0) - image + (meta.thoughts_token_count or 0)

    def report(self):
        """What the API returns: tokens by kind, and dollars by kind where the model is priced."""
        out = {"model": self.model, "calls": self.calls, "input_tokens": self.input,
               "text_tokens": self.text, "image_tokens": self.image, "usd": None}
        rates = PRICES.get(self.model)
        if rates:
            parts = [self.input * rates[0] / 1e6, self.text * rates[1] / 1e6, self.image * rates[2] / 1e6]
            out.update(input_usd=round(parts[0], 5), text_usd=round(parts[1], 5),
                       image_usd=round(parts[2], 5), usd=round(sum(parts), 5))
        return out

    def describe(self):
        r = self.report()
        cost = f"~${r['usd']:.3f}" if r["usd"] is not None else "(no price for this model)"
        return (f"{r['input_tokens']:,} in, {r['text_tokens']:,} text/thinking out, "
                f"{r['image_tokens']:,} image out  {cost}")


def generate_image(prompt, refs, aspect, usage, attempts=2):
    """Returns (PIL image, model text if any). Adds each response's tokens to usage."""
    from google.genai import types
    contents = [prompt] + [Image.open(p) for p in refs]
    config = types.GenerateContentConfig(
        response_modalities=["IMAGE"], image_config=types.ImageConfig(aspect_ratio=aspect))
    last = "no image returned"
    for attempt in range(1, attempts + 1):
        try:
            resp = gemini().models.generate_content(model=IMAGE_MODEL, contents=contents, config=config)
        except HTTPException:
            raise
        except Exception as e:  # network errors, rate limits, safety blocks
            msg = str(e)
            if "RESOURCE_EXHAUSTED" in msg and "limit: 0" in msg:
                raise HTTPException(402, f"{IMAGE_MODEL} has no quota for this key (free tier keys can't "
                                         "make images). Enable billing on the key's Google Cloud project.")
            last = msg[:300]
            log.warning("gemini error (attempt %d): %s", attempt, last)
            time.sleep(3 * attempt)
            continue
        usage.add(resp)
        text = []
        for part in (resp.candidates[0].content.parts if resp.candidates else []) or []:
            if part.inline_data and part.inline_data.data:
                return Image.open(io.BytesIO(part.inline_data.data)), " ".join(text)
            if part.text:
                text.append(part.text)
        cand = resp.candidates[0] if resp.candidates else None
        why = getattr(cand, "finish_reason", None) or getattr(resp.prompt_feedback, "block_reason", None)
        last = f"no image returned: {why} {' '.join(text)}".strip()
        log.warning("%s (attempt %d)", last, attempt)
    raise HTTPException(502, last)


# --------------------------------------------------------------------------- API: projects

class NewProject(BaseModel):
    title: str
    aspect: str = "16:9"


class ProjectPatch(BaseModel):
    title: str | None = None
    aspect: str | None = None
    style: str | None = None  # appended to every seed prompt: the look shared by all scenes


@app.get("/api/projects")
def list_projects():
    out = []
    for p in sorted(PROJECTS.glob("*/project.json"), key=lambda p: p.stat().st_mtime, reverse=True):
        d = json.loads(p.read_text())
        out.append({"slug": p.parent.name, "title": d["title"], "scenes": len(d["scenes"])})
    return out


@app.post("/api/projects")
def create_project(body: NewProject):
    base = slug = slugify(body.title)
    n = 2
    while (PROJECTS / slug).exists():
        slug, n = f"{base}-{n}", n + 1
    (PROJECTS / slug / "scenes").mkdir(parents=True)
    proj = {"title": body.title.strip() or slug, "aspect": body.aspect if body.aspect in ASPECTS else "16:9",
            "style": "", "scenes": [], "spent": 0.0}
    (PROJECTS / slug / "project.json").write_text(json.dumps(proj, indent=2))
    return {"slug": slug, **proj}


@app.get("/api/projects/{slug}")
def get_project(slug: str):
    proj = load(slug)
    return {"slug": slug, "aspects": ASPECTS, "model": IMAGE_MODEL, "has_key": bool(api_key()),
            "has_video_key": bool(pixverse.api_key()), "has_voice_key": bool(elevenlabs.api_key()),
            "has_lumen_key": bool(lumen.api_key()), "lumen_model": lumen.MODEL,
            "seed_usd": seed_estimate(proj), **proj}


def seed_estimate(proj):
    """Rough cost of one seed image: this video's average so far, else the price table's
    figure for a typical one (a short prompt and one 1K image)."""
    costs = [im["cost"] for s in proj["scenes"] for im in s["images"] if im.get("cost")]
    if costs:
        return round(sum(costs) / len(costs), 4)
    rates = PRICES.get(IMAGE_MODEL)
    return round((500 * rates[0] + 1290 * rates[2]) / 1e6, 4) if rates else None


@app.patch("/api/projects/{slug}")
def patch_project(slug: str, body: ProjectPatch):
    with lock:
        proj = load(slug)
        if body.title is not None:
            proj["title"] = body.title
        if body.aspect is not None and body.aspect in ASPECTS:
            proj["aspect"] = body.aspect
        if body.style is not None:
            proj["style"] = body.style
        save(slug, proj)
    return get_project(slug)


@app.delete("/api/projects/{slug}")
def delete_project(slug: str):
    """Takes the project off the list by moving its folder to projects/.trash/<slug>-<time>/.
    Nothing is deleted: move the folder back into projects/ to restore it. Clips still
    generating stop being watched (PixVerse finishes them and keeps the charge)."""
    with lock:
        src = project_dir(slug)
        trash = PROJECTS / ".trash"
        trash.mkdir(exist_ok=True)
        dest = trash / f"{slug}-{time.strftime('%Y%m%d-%H%M%S')}"
        src.rename(dest)
    log.info("project %s moved to %s", slug, dest)
    return {"ok": True, "trash": str(dest.relative_to(ROOT))}


# --------------------------------------------------------------------------- API: scenes

class NewScene(BaseModel):
    after: str | None = None  # insert after this scene id; default at the end


class ScenePatch(BaseModel):
    title: str | None = None
    description: str | None = None
    seed_prompt: str | None = None
    seed: str | None = None  # ref of the chosen seed image ('' to clear)
    video_prompt: str | None = None
    video: str | None = None  # id of the chosen video ('' to clear)


class Order(BaseModel):
    order: list[str]


@app.post("/api/projects/{slug}/scenes")
def add_scene(slug: str, body: NewScene):
    with lock:
        proj = load(slug)
        scene = {"id": new_id("s"), "title": "", "description": "", "seed_prompt": "",
                 "refs": [], "images": [], "seed": None, "video_prompt": "", "videos": [], "video": None}
        idx = len(proj["scenes"])
        if body.after:
            idx = next((i + 1 for i, s in enumerate(proj["scenes"]) if s["id"] == body.after), idx)
        proj["scenes"].insert(idx, scene)
        save(slug, proj)
    scene_dir(slug, scene["id"])
    return scene


@app.patch("/api/projects/{slug}/scenes/{sid}")
def patch_scene(slug: str, sid: str, body: ScenePatch):
    with lock:
        proj = load(slug)
        s = find_scene(proj, sid)
        for k in ("title", "description", "seed_prompt", "video_prompt"):
            v = getattr(body, k)
            if v is not None:
                s[k] = v
        if body.seed is not None:
            if body.seed and body.seed not in [i["ref"] for i in s["images"]]:
                raise HTTPException(400, "not one of this scene's images")
            s["seed"] = body.seed or None
        if body.video is not None:
            if body.video and not any(v["id"] == body.video and v.get("ref") for v in s.get("videos", [])):
                raise HTTPException(400, "not one of this scene's finished videos")
            s["video"] = body.video or None
        save(slug, proj)
    return s


@app.delete("/api/projects/{slug}/scenes/{sid}")
def delete_scene(slug: str, sid: str):
    """Takes the scene off the board. Its files are moved to projects/<slug>/trash/, not deleted."""
    with lock:
        proj = load(slug)
        find_scene(proj, sid)
        proj["scenes"] = [s for s in proj["scenes"] if s["id"] != sid]
        save(slug, proj)
    src = project_dir(slug) / "scenes" / sid
    if src.exists():
        trash = project_dir(slug) / "trash"
        trash.mkdir(exist_ok=True)
        src.rename(trash / sid)
    return {"ok": True}


@app.put("/api/projects/{slug}/order")
def reorder(slug: str, body: Order):
    with lock:
        proj = load(slug)
        by_id = {s["id"]: s for s in proj["scenes"]}
        if sorted(body.order) != sorted(by_id):
            raise HTTPException(400, "order must list every scene once")
        proj["scenes"] = [by_id[i] for i in body.order]
        save(slug, proj)
    return {"ok": True}


@app.post("/api/projects/{slug}/scenes/{sid}/refs")
async def upload_ref(slug: str, sid: str, file: UploadFile = File(...)):
    data = await file.read()
    with lock:
        proj = load(slug)
        s = find_scene(proj, sid)
        ref = save_upload(slug, sid, data, "ref")
        s["refs"].append(ref)
        save(slug, proj)
    return s


class RefLink(BaseModel):
    ref: str


@app.post("/api/projects/{slug}/scenes/{sid}/refs/link")
def link_ref(slug: str, sid: str, body: RefLink):
    """Use an image already in the project (e.g. another scene's seed) as a reference."""
    image_path(slug, body.ref)
    with lock:
        proj = load(slug)
        s = find_scene(proj, sid)
        if body.ref not in s["refs"]:
            s["refs"].append(body.ref)
        save(slug, proj)
    return s


@app.delete("/api/projects/{slug}/scenes/{sid}/refs")
def remove_ref(slug: str, sid: str, ref: str):
    with lock:
        proj = load(slug)
        s = find_scene(proj, sid)
        s["refs"] = [r for r in s["refs"] if r != ref]
        save(slug, proj)
    return s


@app.delete("/api/projects/{slug}/scenes/{sid}/images")
def remove_image(slug: str, sid: str, ref: str):
    """Drops a generated image from the scene's list (the file stays on disk)."""
    with lock:
        proj = load(slug)
        s = find_scene(proj, sid)
        s["images"] = [i for i in s["images"] if i["ref"] != ref]
        if s["seed"] == ref:
            s["seed"] = s["images"][-1]["ref"] if s["images"] else None
        save(slug, proj)
    return s


@app.post("/api/projects/{slug}/scenes/{sid}/seed")
async def make_seed(slug: str, sid: str, prompt: str = Form(...)):
    """Generates a seed image from the prompt and the scene's reference images."""
    with lock:
        proj = load(slug)
        s = find_scene(proj, sid)
        s["seed_prompt"] = prompt
        save(slug, proj)
        refs = [image_path(slug, r) for r in s["refs"]]
        aspect, style = proj["aspect"], proj.get("style", "").strip()
    full = prompt.strip()
    if style:
        full += f"\n\nVisual style for the whole video: {style}"
    if refs:
        full += ("\n\nUse the attached image(s) as reference for the characters, setting and look; "
                 "keep them consistent with the reference.")
    full += f"\n\nThis is a single still frame ({aspect}), the opening shot of a video scene. No text or captions."
    t0 = time.time()
    usage = Usage(IMAGE_MODEL)
    try:
        img, text = await run_in_threadpool(generate_image, full, refs, aspect, usage)
    except HTTPException as e:
        # Attempts that got a response but no image are still billed: count them, and say so.
        cost = usage.report()
        if cost["usd"]:
            spent = add_spend(slug, cost["usd"])
            log.info("failed seed for %s/%s: %s", slug, sid, usage.describe())
            e.detail = f"{e.detail} (still billed ~${cost['usd']:.3f}; video total ~${spent:.2f})"
        raise
    name = f"seed_{time.strftime('%Y%m%d-%H%M%S')}_{secrets.token_hex(2)}.png"
    img.save(scene_dir(slug, sid) / name)
    cost = usage.report()
    entry = {"ref": f"{sid}/{name}", "prompt": prompt, "refs": [r for r in s["refs"]], "model": IMAGE_MODEL,
             "aspect": aspect, "cost": cost["usd"], "usage": cost,
             "seconds": round(time.time() - t0, 1), "created": time.time()}
    with lock:
        proj = load(slug)
        s = find_scene(proj, sid)
        s["images"].append(entry)
        s["seed"] = entry["ref"]
        save(slug, proj)
    spent = add_spend(slug, cost["usd"] or 0)
    log.info("seed for %s/%s in %.1fs: %s", slug, sid, entry["seconds"], usage.describe())
    return {"scene": s, "cost": cost, "seconds": entry["seconds"], "spent": spent, "note": text}


def add_spend(slug, usd, service="gemini"):
    """Adds to the video's running total (and to that service's share); returns the new total."""
    with lock:
        proj = load(slug)
        if "spent_by" not in proj:  # spending before this field existed was all Gemini
            proj["spent_by"] = {"gemini": proj.get("spent", 0)}
        proj["spent_by"][service] = round(proj["spent_by"].get(service, 0) + usd, 5)
        proj["spent"] = round(proj.get("spent", 0) + usd, 5)
        save(slug, proj)
        return proj["spent"]


# --------------------------------------------------------------------------- API: writing (Lumen)

WRITER = """You write short videos made with AI, and plan them as storyboards.

How the video gets made: every scene is ONE continuous shot, a single clip about {seconds} seconds
long. An image model draws the scene's first frame from its seed_prompt alone (plus a shared
style line added to every scene; it does not see the other scenes or the script). A video model
then animates that frame for {seconds} seconds following the video_prompt. The clips are joined
in order.

So:
- seed_prompt: a self-contained description of the opening frame: who and what is in it, what
  each character looks like (repeat the same identifying details in every scene they appear in,
  word for word where you can), the setting, framing and camera angle, lighting, mood. One still
  moment. No text, captions or logos in the picture. Don't describe the overall art style; that
  is added separately.
- video_prompt: what happens during the {seconds} seconds: the action, how the camera moves, and
  any spoken line written as  Name says: "..."  Keep dialogue short enough to say in the time
  (about 2.5 words a second) and the action small enough to fit one shot.
- description: one or two plain sentences for the storyboard tile.
- title: a few words.
- script: the whole script as plain text, screenplay style: a heading per scene (numbered to
  match the scenes), action lines, and dialogue with the speaker's name.
- style: one line suggesting the visual style for the whole video (medium, look, lighting).

Reply with only a JSON object, no other text:
{{"title": "...", "logline": "...", "style": "...",
  "characters": [{{"name": "...", "look": "..."}}],
  "script": "...",
  "scenes": [{{"title": "...", "description": "...", "seed_prompt": "...", "video_prompt": "..."}}]}}"""


class WriteRequest(BaseModel):
    topic: str
    notes: str = ""      # audience, tone, length, must-haves
    scenes: int = 0      # 0: Lumen chooses
    seconds: int = 5     # length of each clip
    revise: str = ""     # changes to make to the last draft


class DraftScene(BaseModel):
    title: str = ""
    description: str = ""
    seed_prompt: str = ""
    video_prompt: str = ""


class ApplyDraft(BaseModel):
    scenes: list[DraftScene]
    style: str | None = None  # set as the video's style


def clean_draft(d):
    """Keeps the fields the UI uses, as strings."""
    st = lambda v: v.strip() if isinstance(v, str) else ""
    scenes = [{k: st(x.get(k)) for k in ("title", "description", "seed_prompt", "video_prompt")}
              for x in d.get("scenes") or [] if isinstance(x, dict)]
    if not scenes:
        raise HTTPException(502, "Lumen's draft had no scenes; try again")
    chars = [{"name": st(c.get("name")), "look": st(c.get("look"))}
             for c in d.get("characters") or [] if isinstance(c, dict) and st(c.get("name"))]
    return {"title": st(d.get("title")), "logline": st(d.get("logline")), "style": st(d.get("style")),
            "characters": chars, "script": st(d.get("script")), "scenes": scenes}


@app.post("/api/projects/{slug}/write")
async def write_script(slug: str, body: WriteRequest):
    """Lumen writes a script on the topic and breaks it into scenes (title, description, seed and
    video prompts). The draft is saved with the project; nothing is added to the board yet."""
    topic = body.topic.strip()
    if not topic:
        raise HTTPException(400, "Give a topic first")
    seconds = max(1, min(body.seconds, 15))
    with lock:
        proj = load(slug)
        last = (proj.get("script") or {}).get("draft")
        style = proj.get("style", "").strip()
        cast = [c["name"] for c in proj.get("cast", [])]
    ask = [f"Topic: {topic}"]
    if body.notes.strip():
        ask.append(f"Notes: {body.notes.strip()}")
    ask.append(f"Number of scenes: exactly {body.scenes}." if body.scenes > 0
               else "Number of scenes: your choice, usually 4 to 8.")
    ask.append(f"Frame shape: {proj['aspect']}.")
    if style:
        ask.append(f"The video's visual style is already set: {style}")
    if cast:
        ask.append("These characters exist already; use them where they fit, by these names: " + ", ".join(cast))
    messages = [{"role": "system", "content": WRITER.format(seconds=seconds)},
                {"role": "user", "content": "\n".join(ask)}]
    if body.revise.strip() and last:
        messages += [{"role": "assistant", "content": json.dumps(last)},
                     {"role": "user", "content": "Revise that draft: " + body.revise.strip() +
                      "\nReply with the whole revised draft as the same JSON object."}]
    t0 = time.time()
    try:
        text, usage = await run_in_threadpool(lumen.chat, messages)
    except lumen.LumenError as e:
        raise HTTPException(502, str(e))
    spent = add_spend(slug, usage["usd"] or 0, "lumen")  # billed even if the reply can't be used
    try:
        draft = clean_draft(lumen.parse_json(text))
    except lumen.LumenError as e:
        raise HTTPException(502, str(e))
    script = {"topic": topic, "notes": body.notes.strip(), "scenes": body.scenes, "seconds": seconds,
              "draft": draft, "model": usage["model"], "usage": usage, "created": time.time(),
              "seconds_taken": round(time.time() - t0, 1)}
    with lock:
        proj = load(slug)
        proj["script"] = script
        save(slug, proj)
    log.info("script for %s in %.1fs: %d scenes, %s", slug, script["seconds_taken"], len(draft["scenes"]), usage)
    return {"script": script, "spent": spent}


@app.post("/api/projects/{slug}/write/apply")
def apply_draft(slug: str, body: ApplyDraft):
    """Adds the draft's scenes to the end of the board (and sets the style, if given)."""
    with lock:
        proj = load(slug)
        added = []
        for d in body.scenes:
            sc = {"id": new_id("s"), "title": d.title, "description": d.description,
                  "seed_prompt": d.seed_prompt, "refs": [], "images": [], "seed": None,
                  "video_prompt": d.video_prompt, "videos": [], "video": None}
            proj["scenes"].append(sc)
            added.append(sc["id"])
        if body.style is not None:
            proj["style"] = body.style.strip()
        save(slug, proj)
    for sid in added:
        scene_dir(slug, sid)
    return {"added": added, "project": get_project(slug)}


# --------------------------------------------------------------------------- API: video (PixVerse)

class VideoRequest(BaseModel):
    prompt: str
    model: str = "v6"
    duration: int = 5
    quality: str = "540p"
    audio: bool = False
    seed: int | None = None
    image: str | None = None  # ref of the start image; default the scene's seed


@app.get("/api/video/options")
def video_options():
    return {**pixverse.options(), "has_key": bool(pixverse.api_key())}


@app.get("/api/video/balance")
async def video_balance():
    """Remaining PixVerse credits (a free call)."""
    try:
        b = await run_in_threadpool(pixverse.balance)
    except pixverse.PixVerseError as e:
        raise HTTPException(502, str(e))
    except Exception as e:
        raise HTTPException(502, f"couldn't reach PixVerse: {str(e)[:200]}")
    credits = (b.get("credit_monthly") or 0) + (b.get("credit_package") or 0)
    return {**b, "credits": credits, "usd": pixverse.usd(credits)}


def find_video(s, vid):
    for v in s.get("videos", []):
        if v["id"] == vid:
            return v
    return None


def update_video(slug, sid, vid, **fields):
    """Sets fields on a video entry; returns (scene, entry), or (None, None) if either is gone."""
    with lock:
        try:
            proj = load(slug)
            s = find_scene(proj, sid)
        except HTTPException:
            return None, None
        v = find_video(s, vid)
        if v is None:
            return None, None
        v.update(fields)
        if fields.get("status") == "done" and not s.get("video"):
            s["video"] = vid
        save(slug, proj)
        return s, v


def start_video(slug, sid, req, image_ref, image_file):
    """Uploads the start image (once per image) and submits the job. Runs in a worker thread."""
    with lock:
        cache = dict(find_scene(load(slug), sid).get("pixverse_imgs", {}))
    img_id = cache.get(image_ref)
    for attempt in (1, 2):
        if img_id is None:
            img_id = pixverse.upload_image(image_file)
            with lock:
                proj = load(slug)
                find_scene(proj, sid).setdefault("pixverse_imgs", {})[image_ref] = img_id
                save(slug, proj)
        try:
            return pixverse.image_to_video(img_id, req.prompt, req.model, req.duration, req.quality,
                                           req.audio, req.seed)
        except pixverse.PixVerseError as e:
            if e.code == 400032 and attempt == 1:  # uploaded image expired: upload it again
                img_id = None
                continue
            raise


def poll_video(slug, sid, vid, video_id, limit=45 * 60):
    """Waits for PixVerse to finish (polling every 5 s, as the docs ask), then downloads the clip."""
    t0, errors = time.time(), 0
    while time.time() - t0 < limit:
        time.sleep(5)
        with lock:
            try:
                s = find_scene(load(slug), sid)
            except HTTPException:
                return  # project or scene deleted
            if find_video(s, vid) is None:
                return  # take removed
        try:
            r = pixverse.result(video_id)
            errors = 0
        except Exception as e:  # network trouble: keep trying for a while
            errors += 1
            log.warning("pixverse status for %s failed (%d): %s", video_id, errors, str(e)[:200])
            if errors >= 12:
                update_video(slug, sid, vid, status="failed", error=f"lost contact with PixVerse: {str(e)[:200]}")
                return
            continue
        status = r.get("status")
        if status == pixverse.GENERATING:
            continue
        if status == pixverse.DONE and r.get("url"):
            name = f"video_{time.strftime('%Y%m%d-%H%M%S')}_{secrets.token_hex(2)}.mp4"
            try:
                pixverse.download(r["url"], scene_dir(slug, sid) / name)
            except Exception as e:
                update_video(slug, sid, vid, status="failed", url=r["url"],
                             error=f"finished, but the download failed: {str(e)[:200]} (the url is kept)")
                return
            fields = {"status": "done", "ref": f"{sid}/{name}", "seconds": round(time.time() - t0),
                      "width": r.get("outputWidth"), "height": r.get("outputHeight"),
                      "has_audio": r.get("has_audio"), "finished": time.time()}
            s, v = update_video(slug, sid, vid, **fields)
            # The final record says what was really charged; correct the estimate if it differs.
            final = r.get("credits")
            if v is not None and final is not None and final != v.get("credits"):
                diff = final - (v.get("credits") or 0)
                update_video(slug, sid, vid, credits=final, usd=pixverse.usd(final))
                add_spend(slug, pixverse.usd(diff), "pixverse")
            log.info("video %s for %s/%s done in %ds (%s credits)", video_id, slug, sid, fields["seconds"], final)
            return
        why = {pixverse.MODERATION_FAILED: "failed content moderation",
               pixverse.FAILED: "generation failed"}.get(status, f"ended with status {status}")
        update_video(slug, sid, vid, status="failed",
                     error=f"PixVerse: {why}. Credits may be refunded; check the PixVerse account ledger.")
        log.info("video %s for %s/%s: %s", video_id, slug, sid, why)
        return
    update_video(slug, sid, vid, status="failed",
                 error=f"still not finished after {limit // 60} minutes; PixVerse video id {video_id}")


def watch(slug, sid, vid, video_id):
    threading.Thread(target=poll_video, args=(slug, sid, vid, video_id), daemon=True).start()


@app.post("/api/projects/{slug}/scenes/{sid}/video")
async def make_video(slug: str, sid: str, req: VideoRequest):
    """Starts a PixVerse image-to-video job from the scene's seed image. Returns right away; the
    clip arrives in the scene's videos when PixVerse finishes (the page polls the project)."""
    if req.model not in pixverse.MODELS:
        raise HTTPException(400, f"unknown model {req.model}")
    if req.quality not in pixverse.QUALITIES:
        raise HTTPException(400, f"unknown quality {req.quality}")
    if req.duration not in pixverse.MODELS[req.model]["durations"]:
        raise HTTPException(400, f"{req.model} can't make {req.duration} s clips")
    if not req.prompt.strip():
        raise HTTPException(400, "describe the motion for the video")
    with lock:
        proj = load(slug)
        s = find_scene(proj, sid)
        image_ref = req.image or s.get("seed")
        if not image_ref:
            raise HTTPException(400, "this scene has no seed image yet")
        image_file = image_path(slug, image_ref)
        s["video_prompt"] = req.prompt
        save(slug, proj)
    estimate = pixverse.estimate(req.model, req.quality, req.duration, req.audio)
    try:
        video_id, credits = await run_in_threadpool(start_video, slug, sid, req, image_ref, image_file)
    except pixverse.PixVerseError as e:
        raise HTTPException(402 if e.code == 500090 else 502, str(e))
    except Exception as e:
        raise HTTPException(502, f"couldn't reach PixVerse: {str(e)[:200]}")
    if credits is None:
        credits = estimate
    entry = {"id": new_id("v"), "video_id": video_id, "status": "generating", "ref": None,
             "image": image_ref, "prompt": req.prompt, "model": req.model, "duration": req.duration,
             "quality": req.quality, "audio": req.audio, "seed": req.seed,
             "credits": credits, "estimate": estimate, "usd": pixverse.usd(credits),
             "created": time.time(), "error": None}
    with lock:
        proj = load(slug)
        s = find_scene(proj, sid)
        s.setdefault("videos", []).append(entry)
        save(slug, proj)
    spent = add_spend(slug, pixverse.usd(credits) or 0, "pixverse")
    watch(slug, sid, entry["id"], video_id)
    log.info("video %s started for %s/%s: %s %ss %s, %s credits", video_id, slug, sid, req.model,
             req.duration, req.quality, credits)
    return {"scene": s, "video": entry, "spent": spent}


# --------------------------------------------------------------------------- last frame of a clip

def ffmpeg_exe():
    """The system ffmpeg if there is one, else the copy bundled with imageio-ffmpeg."""
    exe = shutil.which("ffmpeg")
    if exe:
        return exe
    try:
        import imageio_ffmpeg
        return imageio_ffmpeg.get_ffmpeg_exe()
    except Exception:
        raise HTTPException(500, "ffmpeg isn't available: install it, or pip install imageio-ffmpeg")


def extract_last_frame(video_file, dest):
    """Writes the clip's final frame to dest as PNG. Seeks to the last second and keeps
    overwriting the output, so what's left is the last frame decoded."""
    r = subprocess.run([ffmpeg_exe(), "-v", "error", "-sseof", "-1", "-i", str(video_file),
                        "-update", "1", "-y", str(dest)], capture_output=True, text=True, timeout=120)
    if r.returncode != 0 or not Path(dest).exists():
        raise HTTPException(500, f"couldn't read the clip's last frame: {r.stderr.strip()[:300]}")


class LastFrame(BaseModel):
    use: str = "seed"                # "seed": a new take, made the seed; "ref": a reference image
    source_scene: str | None = None  # default: the scene before this one
    video: str | None = None         # clip id; default: that scene's chosen clip, else its newest finished one


@app.post("/api/projects/{slug}/scenes/{sid}/lastframe")
async def last_frame(slug: str, sid: str, body: LastFrame):
    """Takes the last frame of an earlier scene's clip, so this scene picks up where it ended."""
    if body.use not in ("seed", "ref"):
        raise HTTPException(400, "use must be 'seed' or 'ref'")
    with lock:
        proj = load(slug)
        scenes = proj["scenes"]
        target = find_scene(proj, sid)
        idx = scenes.index(target)
        if body.source_scene:
            src = find_scene(proj, body.source_scene)
        elif idx > 0:
            src = scenes[idx - 1]
        else:
            raise HTTPException(400, "this is the first scene; there's no previous clip")
        n = scenes.index(src) + 1
        finished = [v for v in src.get("videos", []) if v.get("ref")]
        if body.video:
            clip = next((v for v in finished if v["id"] == body.video), None)
        else:
            clip = next((v for v in finished if v["id"] == src.get("video")), None) or (finished[-1] if finished else None)
        if clip is None:
            raise HTTPException(400, f"scene {n} has no finished video clip")
        video_file = image_path(slug, clip["ref"])
        aspect = proj["aspect"]
    name = f"lastframe_{time.strftime('%Y%m%d-%H%M%S')}_{secrets.token_hex(2)}.png"
    await run_in_threadpool(extract_last_frame, video_file, scene_dir(slug, sid) / name)
    ref = f"{sid}/{name}"
    source = {"scene": src["id"], "video": clip["id"], "clip": clip["ref"]}
    with lock:
        proj = load(slug)
        s = find_scene(proj, sid)
        if body.use == "seed":
            s["images"].append({"ref": ref, "prompt": f"Last frame of scene {n}'s clip", "refs": [],
                                "model": "last frame", "aspect": aspect, "cost": 0, "usage": None,
                                "source": source, "seconds": 0, "created": time.time()})
            s["seed"] = ref
        else:
            s["refs"].append(ref)
        save(slug, proj)
    log.info("last frame of %s -> %s/%s as %s", clip["ref"], slug, sid, body.use)
    return {"scene": s, "ref": ref, "from_scene": n}


# --------------------------------------------------------------------------- redub (ElevenLabs)

def clip_ref(clip):
    """The file a clip plays as: its chosen redub, else the original."""
    rd = next((r for r in clip.get("redubs", []) if r["id"] == clip.get("redub")), None)
    return rd["ref"] if rd else clip["ref"]


class CastMember(BaseModel):
    name: str
    voice_id: str = ""     # ElevenLabs voice, for redubbing
    voice_name: str = ""
    face: str = ""         # ref of a face image (cast/face_*.png), for keeping their likeness


class Cast(BaseModel):
    cast: list[CastMember]


@app.put("/api/projects/{slug}/cast")
def set_cast(slug: str, body: Cast):
    """The video's characters: the ElevenLabs voice each one speaks with, and a face image used
    to keep their likeness from scene to scene. Each needs a name and a voice, a face, or both."""
    names = [c.name.strip() for c in body.cast]
    if any(not n for n in names) or len(set(n.lower() for n in names)) != len(names):
        raise HTTPException(400, "every character needs a different name")
    for c in body.cast:
        if not c.voice_id and not c.face:
            raise HTTPException(400, f"{c.name} needs a voice, a face image, or both")
        if c.face:
            image_path(slug, c.face)
    with lock:
        proj = load(slug)
        proj["cast"] = [{"name": c.name.strip(), "voice_id": c.voice_id, "voice_name": c.voice_name,
                         "face": c.face} for c in body.cast]
        save(slug, proj)
    return proj["cast"]


@app.post("/api/projects/{slug}/cast/face")
async def upload_face(slug: str, file: UploadFile = File(...)):
    """Stores a face image for a cast member (saved with the cast); returns its ref."""
    project_dir(slug)
    return {"ref": save_upload(slug, "cast", await file.read(), "face")}


# --------------------------------------------------------------------------- likeness (Gemini)

LIKENESS_PROMPT = """The first image is a frame from a video. Return that same frame, unchanged: keep the
composition, framing, camera angle, lighting, colours, background, clothing, every other person, and
{name}'s pose, head angle and expression exactly as they are.

Change only one thing: make {name}'s face match the person in the second image (a reference photo of
{name}), so it is clearly the same person: face shape, features, skin tone, hair and age.

If several people are in the frame, {name} is the one who looks most like the reference.
Output one image the same shape as the first image. No text or captions."""


class LikenessRequest(BaseModel):
    character: str            # a cast member with a face image
    image: str | None = None  # the take to fix; default the scene's seed


@app.post("/api/projects/{slug}/scenes/{sid}/likeness")
async def fix_likeness(slug: str, sid: str, body: LikenessRequest):
    """Gemini redraws the character's face in the seed image to match their cast face image,
    leaving the rest of the frame as it is. The result is a new take, made the seed; it keeps the
    original take's link to the clip it came from, so Smart stitching still treats the next clip
    as a continuation."""
    with lock:
        proj = load(slug)
        s = find_scene(proj, sid)
        member = next((c for c in proj.get("cast", []) if c["name"].lower() == body.character.lower()), None)
        if member is None:
            raise HTTPException(400, f"{body.character} isn't in this video's cast")
        if not member.get("face"):
            raise HTTPException(400, f"{member['name']} has no face image yet: add one in Cast")
        src_ref = body.image or s.get("seed")
        if not src_ref:
            raise HTTPException(400, "this scene has no seed image yet")
        original = next((i for i in s["images"] if i["ref"] == src_ref), None)
        files = [image_path(slug, src_ref), image_path(slug, member["face"])]
        aspect = proj["aspect"]
    t0 = time.time()
    usage = Usage(IMAGE_MODEL)
    try:
        img, text = await run_in_threadpool(generate_image, LIKENESS_PROMPT.format(name=member["name"]),
                                            files, aspect, usage)
    except HTTPException as e:
        cost = usage.report()
        if cost["usd"]:
            spent = add_spend(slug, cost["usd"])
            e.detail = f"{e.detail} (still billed ~${cost['usd']:.3f}; video total ~${spent:.2f})"
        raise
    name = f"likeness_{time.strftime('%Y%m%d-%H%M%S')}_{secrets.token_hex(2)}.png"
    img.save(scene_dir(slug, sid) / name)
    cost = usage.report()
    entry = {"ref": f"{sid}/{name}", "prompt": f"Likeness of {member['name']} fixed (from {src_ref.split('/')[-1]})",
             "refs": [member["face"]], "model": IMAGE_MODEL, "aspect": aspect, "cost": cost["usd"], "usage": cost,
             "likeness": {"character": member["name"], "from": src_ref, "face": member["face"]},
             "source": (original or {}).get("source"),  # still "continues from" the same clip
             "seconds": round(time.time() - t0, 1), "created": time.time()}
    with lock:
        proj = load(slug)
        s = find_scene(proj, sid)
        s["images"].append(entry)
        s["seed"] = entry["ref"]
        s["likeness_character"] = member["name"]
        save(slug, proj)
    spent = add_spend(slug, cost["usd"] or 0)
    log.info("likeness of %s fixed in %s/%s in %.1fs: %s", member["name"], slug, sid, entry["seconds"], usage.describe())
    return {"scene": s, "cost": cost, "seconds": entry["seconds"], "spent": spent, "note": text}


def _el(fn, *a):
    try:
        return fn(*a)
    except elevenlabs.ElevenLabsError as e:
        raise HTTPException(402 if e.code == "insufficient_credits" else 502, str(e))
    except Exception as e:  # network trouble
        raise HTTPException(502, f"couldn't reach ElevenLabs: {str(e)[:200]}")


@app.get("/api/voices")
async def list_voices():
    """The voices on the ElevenLabs account (a free call)."""
    return await run_in_threadpool(_el, elevenlabs.voices)


@app.get("/api/voices/balance")
async def voice_balance():
    """ElevenLabs credits used and left this billing period (a free call)."""
    sub = await run_in_threadpool(_el, elevenlabs.subscription)
    used, limit = sub.get("character_count") or 0, sub.get("character_limit") or 0
    return {"tier": sub.get("tier"), "used": used, "limit": limit, "left": max(limit - used, 0),
            "resets": sub.get("next_character_count_reset_unix")}


def redub_plan(proj, s, clip, transcribe):
    """What a redub of this clip would do and cost: which steps, the dialogue found in the
    prompts, and the estimate."""
    lines = redub.dialogue_from_prompts(s.get("description"), s.get("video_prompt"), clip.get("prompt"))
    do_transcribe = (not lines) if transcribe is None else transcribe
    steps = (["transcribe"] if do_transcribe else []) + ["isolate", "voice_change"]
    seconds = clip.get("duration") or 5
    return lines, do_transcribe, elevenlabs.estimate(seconds, steps)


def find_clip(slug, sid, vid):
    proj = load(slug)
    s = find_scene(proj, sid)
    clip = find_video(s, vid)
    if clip is None or not clip.get("ref"):
        raise HTTPException(404, "no such finished clip")
    return proj, s, clip


@app.get("/api/projects/{slug}/scenes/{sid}/videos/{vid}/redub/estimate")
def redub_estimate(slug: str, sid: str, vid: str, transcribe: str = ""):
    """Free: what a redub would cost, before running it."""
    proj, s, clip = find_clip(slug, sid, vid)
    t = {"true": True, "false": False}.get(transcribe)
    lines, do_t, est = redub_plan(proj, s, clip, t)
    return {"lines": lines, "transcribe": do_t, **est}


class RedubRequest(BaseModel):
    character: str                 # a name from the video's cast
    background: str = "duck"       # "duck": lower the old voice under the new; "remove": subtract it
    transcribe: bool | None = None  # None: only when the prompts hold no quoted dialogue
    main_speaker: str | None = None  # e.g. "speaker_1", from an earlier transcript


@app.post("/api/projects/{slug}/scenes/{sid}/videos/{vid}/redub")
async def redub_video(slug: str, sid: str, vid: str, body: RedubRequest):
    """Re-voices the clip's main character with their cast voice (ElevenLabs). The redub is kept as
    a version of the clip and made the one it plays as; the original stays."""
    if body.background not in ("duck", "remove"):
        raise HTTPException(400, "background must be 'duck' or 'remove'")
    with lock:
        proj, s, clip = find_clip(slug, sid, vid)
        member = next((c for c in proj.get("cast", []) if c["name"].lower() == body.character.lower()), None)
        if member is None:
            raise HTTPException(400, f"{body.character} isn't in this video's cast")
        if not member.get("voice_id"):
            raise HTTPException(400, f"{member['name']} has no voice yet: choose one in Cast")
        lines, do_t, est = redub_plan(proj, s, clip, body.transcribe)
        src = image_path(slug, clip["ref"])  # always redub the original, not an earlier redub
        prompts = (s.get("description"), s.get("video_prompt"), clip.get("prompt"))
    name = f"redub_{time.strftime('%Y%m%d-%H%M%S')}_{secrets.token_hex(2)}.mp4"
    before = await run_in_threadpool(elevenlabs.credits_used)
    t0 = time.time()
    error = None
    try:
        report = await run_in_threadpool(
            lambda: redub.redub_clip(elevenlabs, ffmpeg_exe(), src, scene_dir(slug, sid) / name, member["voice_id"],
                                     prompts=prompts, transcribe=do_t, main_speaker=body.main_speaker,
                                     background=body.background, log=log.info))
    except elevenlabs.ElevenLabsError as e:
        error = HTTPException(402 if e.code == "insufficient_credits" else 502, str(e))
    except ValueError as e:
        error = HTTPException(400, str(e))
    except Exception as e:
        error = HTTPException(500, f"redub failed: {str(e)[:300]}")
    after = await run_in_threadpool(elevenlabs.credits_used)
    used = after - before if before is not None and after is not None and after >= before else None
    # Dollars: ElevenLabs' list price for what ran, scaled by the credits really used when known.
    usd = est["usd"] if used is None or not est["credits"] else round(est["usd"] * used / est["credits"], 4)
    if error:
        if used:
            spent = add_spend(slug, usd, "elevenlabs")
            error.detail = f"{error.detail} (ElevenLabs still used {used} credits, ~${usd:.3f}; video total ~${spent:.2f})"
        raise error
    entry = {"id": new_id("r"), "ref": f"{sid}/{name}", "character": member["name"], "voice_id": member["voice_id"],
             "voice_ref": f"{sid}/{report['voice_file']}" if report.get("voice_file") else None,
             "voice_name": member["voice_name"], "background": body.background, "report": report,
             "estimate": est, "credits": used, "usd": usd, "seconds": round(time.time() - t0, 1), "created": time.time()}
    with lock:
        proj = load(slug)
        s = find_scene(proj, sid)
        clip = find_video(s, vid)
        clip.setdefault("redubs", []).append(entry)
        clip["redub"] = entry["id"]
        s["redub_character"] = member["name"]
        save(slug, proj)
    spent = add_spend(slug, usd, "elevenlabs")
    log.info("redub of %s as %s in %.1fs: %s credits (estimated %s)", clip["ref"], member["name"],
             entry["seconds"], used, est["credits"])
    return {"scene": s, "redub": entry, "spent": spent}


class RedubChoice(BaseModel):
    id: str = ""  # a redub's id, or "" for the original sound


@app.patch("/api/projects/{slug}/scenes/{sid}/videos/{vid}/redub")
def choose_redub(slug: str, sid: str, vid: str, body: RedubChoice):
    with lock:
        proj, s, clip = find_clip(slug, sid, vid)
        if body.id and not any(r["id"] == body.id for r in clip.get("redubs", [])):
            raise HTTPException(400, "not one of this clip's redubs")
        if body.id and not next(r for r in clip["redubs"] if r["id"] == body.id).get("ref"):
            raise HTTPException(400, "that version isn't finished yet")
        clip["redub"] = body.id or None
        save(slug, proj)
    return s


@app.delete("/api/projects/{slug}/scenes/{sid}/videos/{vid}/redubs")
def remove_redub(slug: str, sid: str, vid: str, id: str):
    """Drops a redub from the list (its file stays on disk); the clip falls back to the original."""
    with lock:
        proj, s, clip = find_clip(slug, sid, vid)
        clip["redubs"] = [r for r in clip.get("redubs", []) if r["id"] != id]
        if clip.get("redub") == id:
            clip["redub"] = None
        save(slug, proj)
    return s


# --------------------------------------------------------------------------- lip sync (PixVerse)

def update_redub(slug, sid, vid, rid, **fields):
    """Sets fields on a redub entry; returns it, or None if the scene, clip or redub is gone."""
    with lock:
        try:
            proj = load(slug)
            s = find_scene(proj, sid)
        except HTTPException:
            return None
        clip = find_video(s, vid)
        r = next((x for x in (clip or {}).get("redubs", []) if x["id"] == rid), None)
        if r is None:
            return None
        r.update(fields)
        if fields.get("status") == "done" and clip.get("redub") == r.get("lipsync_of"):
            clip["redub"] = rid  # it was playing the redub this was made from: play the synced one
        save(slug, proj)
        return r


def audio_seconds(f):
    return probe(f)[0]


def start_lipsync(slug, sid, clip_file, audio_file):
    """Uploads the clip's picture (without its sound) and the new voice, and starts PixVerse's
    lip sync. Runs in a worker thread; returns (video_id, credits)."""
    work = scene_dir(slug, sid) / f"lipsync_upload_{secrets.token_hex(3)}"
    work.mkdir()
    try:
        picture = work / "picture.mp4"
        r = subprocess.run([ffmpeg_exe(), "-v", "error", "-y", "-i", str(clip_file), "-map", "0:v:0", "-c:v", "copy",
                            "-an", "-movflags", "+faststart", str(picture)], capture_output=True, text=True, timeout=120)
        if r.returncode != 0:
            raise RuntimeError(f"couldn't prepare the picture: {r.stderr.strip()[-300:]}")
        voice = Path(audio_file)
        if voice.suffix.lower() != ".wav":  # e.g. the sound of a redubbed clip
            voice = work / "voice.wav"
            r = subprocess.run([ffmpeg_exe(), "-v", "error", "-y", "-i", str(audio_file), "-map", "0:a:0", "-vn",
                                str(voice)], capture_output=True, text=True, timeout=120)
            if r.returncode != 0:
                raise RuntimeError(f"couldn't prepare the sound: {r.stderr.strip()[-300:]}")
        video_media = pixverse.upload_media(picture, "video/mp4")
        audio_media = pixverse.upload_media(voice, "audio/wav")
        return pixverse.lip_sync(video_media, audio_media)
    finally:
        shutil.rmtree(work, ignore_errors=True)


def poll_lipsync(slug, sid, vid, rid, video_id, sound_ref, limit=45 * 60):
    """Waits for the lip sync, downloads it and puts the redub's full sound (voice and background)
    back on the new picture."""
    t0, errors = time.time(), 0
    while time.time() - t0 < limit:
        time.sleep(5)
        with lock:
            try:
                clip = find_video(find_scene(load(slug), sid), vid)
            except HTTPException:
                return
            if clip is None or not any(x["id"] == rid for x in clip.get("redubs", [])):
                return  # removed
        try:
            res = pixverse.result(video_id)
            errors = 0
        except Exception as e:
            errors += 1
            log.warning("pixverse lip sync status for %s failed (%d): %s", video_id, errors, str(e)[:200])
            if errors >= 12:
                update_redub(slug, sid, vid, rid, status="failed", error=f"lost contact with PixVerse: {str(e)[:200]}")
                return
            continue
        status = res.get("status")
        if status == pixverse.GENERATING:
            continue
        if status == pixverse.DONE and res.get("url"):
            stamp = f"{time.strftime('%Y%m%d-%H%M%S')}_{secrets.token_hex(2)}"
            raw = scene_dir(slug, sid) / f"lipsync_raw_{stamp}.mp4"
            out = scene_dir(slug, sid) / f"lipsync_{stamp}.mp4"
            try:
                pixverse.download(res["url"], raw)
                r = subprocess.run([ffmpeg_exe(), "-v", "error", "-y", "-i", str(raw), "-i", str(image_path(slug, sound_ref)),
                                    "-map", "0:v:0", "-map", "1:a:0", "-c:v", "copy", "-af", "apad", "-c:a", "aac",
                                    "-b:a", "192k", "-shortest", "-movflags", "+faststart", str(out)],
                                   capture_output=True, text=True, timeout=300)
                if r.returncode != 0:
                    raise RuntimeError(r.stderr.strip()[-300:])
            except Exception as e:
                update_redub(slug, sid, vid, rid, status="failed", url=res["url"],
                             error=f"finished, but saving it failed: {str(e)[:200]} (the url is kept)")
                return
            fields = {"status": "done", "ref": f"{sid}/{out.name}", "raw_ref": f"{sid}/{raw.name}",
                      "seconds": round(time.time() - t0), "width": res.get("outputWidth"),
                      "height": res.get("outputHeight"), "finished": time.time()}
            r = update_redub(slug, sid, vid, rid, **fields)
            final = res.get("credits")
            if r is not None and final is not None and final != r.get("credits"):
                update_redub(slug, sid, vid, rid, credits=final, usd=pixverse.usd(final))
                add_spend(slug, pixverse.usd(final - (r.get("credits") or 0)), "pixverse")
            log.info("lip sync %s for %s/%s done in %ds (%s credits)", video_id, slug, sid, fields["seconds"], final)
            return
        why = {pixverse.MODERATION_FAILED: "failed content moderation",
               pixverse.FAILED: "lip sync failed"}.get(status, f"ended with status {status}")
        update_redub(slug, sid, vid, rid, status="failed",
                     error=f"PixVerse: {why}. Credits may be refunded; check the PixVerse account ledger.")
        return
    update_redub(slug, sid, vid, rid, status="failed",
                 error=f"still not finished after {limit // 60} minutes; PixVerse video id {video_id}")


def watch_lipsync(slug, sid, vid, rid, video_id, sound_ref):
    threading.Thread(target=poll_lipsync, args=(slug, sid, vid, rid, video_id, sound_ref), daemon=True).start()


@app.post("/api/projects/{slug}/scenes/{sid}/videos/{vid}/redubs/{rid}/lipsync")
async def lipsync_redub(slug: str, sid: str, vid: str, rid: str):
    """PixVerse re-animates the mouth in the clip to match a redub's new voice. The result is a
    new version of the clip (with the redub's full sound), made the one it plays as when ready."""
    with lock:
        proj, s, clip = find_clip(slug, sid, vid)
        src = next((r for r in clip.get("redubs", []) if r["id"] == rid), None)
        if src is None or not src.get("ref"):
            raise HTTPException(404, "no such finished redub")
        if src.get("lipsync_of"):
            raise HTTPException(400, "this version is already lip-synced; lip sync the redub it came from")
        clip_file = image_path(slug, clip["ref"])
        voice = src.get("voice_ref")
        audio_file = image_path(slug, voice) if voice and image_path(slug, voice).exists() else image_path(slug, src["ref"])
    seconds = await run_in_threadpool(audio_seconds, audio_file)
    estimate = pixverse.lipsync_estimate(seconds)
    try:
        video_id, credits = await run_in_threadpool(start_lipsync, slug, sid, clip_file, audio_file)
    except pixverse.PixVerseError as e:
        raise HTTPException(402 if e.code == 500090 else 502, str(e))
    except Exception as e:
        raise HTTPException(502, f"couldn't start the lip sync: {str(e)[:300]}")
    if credits is None:
        credits = estimate
    entry = {"id": new_id("r"), "ref": None, "status": "generating", "kind": "lipsync", "service": "pixverse",
             "lipsync_of": rid, "video_id": video_id, "character": src.get("character"),
             "voice_name": src.get("voice_name"), "background": src.get("background"),
             "voice_ref": src.get("voice_ref"), "audio_seconds": round(seconds, 2),
             "used_voice_only": audio_file.suffix.lower() == ".wav",
             "credits": credits, "estimate": estimate, "usd": pixverse.usd(credits),
             "created": time.time(), "error": None}
    with lock:
        proj = load(slug)
        s = find_scene(proj, sid)
        find_video(s, vid).setdefault("redubs", []).append(entry)
        save(slug, proj)
    spent = add_spend(slug, pixverse.usd(credits) or 0, "pixverse")
    watch_lipsync(slug, sid, vid, entry["id"], video_id, src["ref"])
    log.info("lip sync of %s started: %s (%s credits)", src["ref"], video_id, credits)
    return {"scene": s, "redub": entry, "spent": spent}


# --------------------------------------------------------------------------- stitching

def probe(video_file):
    """(duration s, width, height, fps, has audio) read from ffmpeg's description of the file."""
    r = subprocess.run([ffmpeg_exe(), "-hide_banner", "-i", str(video_file)], capture_output=True, text=True, timeout=60)
    info = r.stderr
    m = re.search(r"Duration: (\d+):(\d+):(\d+(?:\.\d+)?)", info)
    if not m:
        raise HTTPException(500, f"couldn't read {Path(video_file).name}")
    duration = int(m[1]) * 3600 + int(m[2]) * 60 + float(m[3])
    v = re.search(r"Video: .*?(\d{2,5})x(\d{2,5})", info)
    fps = re.search(r"(\d+(?:\.\d+)?) fps", info)
    return (duration, int(v[1]) if v else 0, int(v[2]) if v else 0,
            float(fps[1]) if fps else 24.0, "Audio:" in info)


JOINS = {
    "cut": "cut",
    "sound": "cut + smooth sound",  # picture cuts; the sound eases out and back in
    "dip": "dip to black",          # fade out to black, fade in from black (sound too)
    "crossfade": "crossfade",       # the two shots blend (sound too); overlaps the clips
}
# What the picker offers: every join type for all joins, or "smart", which picks per join.
TRANSITIONS = [*JOINS, "smart"]


def stitch(clips, dest, joins, fade=0.0):
    """Joins the clips into dest (H.264/AAC MP4). joins[k] says how clip k meets clip k+1:

      "cut"        straight cut
      "sound"      the picture cuts; the sound fades out over the last fade/2 s and back in over
                   the first fade/2 s, so it never jumps or clicks
      "dip"        the picture fades to black and back in over the same halves, sound with it
      "crossfade"  the shots blend for fade s, sound too; overlaps the two clips, so the result
                   is shorter by fade for each crossfade

    Note: a clip made from the previous clip's last frame doesn't start exactly on that frame;
    PixVerse's first frame differs slightly in colour and detail, so a plain cut "pops". A short
    crossfade (about 0.3 s) hides that without a visible double image, since both sides show
    nearly the same picture. That's what "smart" stitching uses for those joins.

    Every clip is scaled and padded to the largest clip's size and the first clip's frame rate,
    and trimmed to its exact length; clips without sound get silence, so the audio stays in step.
    Returns the output's description."""
    info = [probe(c) for c in clips]
    durs = [i[0] for i in info]
    joins = list(joins)[: len(clips) - 1]
    if fade and any(j != "cut" for j in joins):
        # A fade can't be longer than half the shortest clip (it would run into the next fade).
        fade = round(min(fade, min(durs) / 2 - 0.05), 2)
    if fade < 0.04:
        joins, fade = ["cut"] * (len(clips) - 1), 0.0
    half = fade / 2
    width = max(i[1] for i in info) // 2 * 2
    height = max(i[2] for i in info) // 2 * 2
    fps = info[0][3]
    audio = any(i[4] for i in info)
    cmd = [ffmpeg_exe(), "-v", "error", "-y"]
    for c in clips:
        cmd += ["-i", str(c)]
    filters, extra = [], len(clips)
    for k, (_, _, _, _, has_audio) in enumerate(info):
        dur = durs[k]
        before = joins[k - 1] if k > 0 else None      # how this clip is entered
        after = joins[k] if k < len(joins) else None  # how it's left
        v = (f"[{k}:v]scale={width}:{height}:force_original_aspect_ratio=decrease,"
             f"pad={width}:{height}:(ow-iw)/2:(oh-ih)/2,setsar=1,fps={fps},format=yuv420p,"
             f"tpad=stop_mode=clone:stop_duration=1,trim=duration={dur:.3f},setpts=PTS-STARTPTS")
        if before == "dip":
            v += f",fade=t=in:st=0:d={half:.3f}"
        if after == "dip":
            v += f",fade=t=out:st={dur - half:.3f}:d={half:.3f}"
        filters.append(v + f",settb=AVTB[v{k}]")  # one time base everywhere, or xfade refuses mixed joins
        if audio:
            if has_audio:
                src = f"{k}:a"
            else:  # a silent track of the clip's length
                cmd += ["-f", "lavfi", "-t", f"{dur:.3f}", "-i", "anullsrc=r=48000:cl=stereo"]
                src, extra = f"{extra}:a", extra + 1
            a = (f"[{src}]aresample=48000,"
                 f"aformat=sample_fmts=fltp:channel_layouts=stereo,apad,atrim=0:{dur:.3f},asetpts=PTS-STARTPTS")
            if before in ("sound", "dip"):
                a += f",afade=t=in:st=0:d={half:.3f}:curve=qsin"
            if after in ("sound", "dip"):
                a += f",afade=t=out:st={dur - half:.3f}:d={half:.3f}:curve=qsin"
            filters.append(a + f"[a{k}]")
    # Join pairwise, left to right: a crossfade overlaps what's joined so far with the next clip;
    # anything else simply appends it (its fades were applied to the clips above).
    vacc, aacc, length = "v0", "a0", durs[0]
    for k in range(1, len(clips)):
        vout = "v" if k == len(clips) - 1 else f"vj{k}"
        aout = "a" if k == len(clips) - 1 else f"aj{k}"
        if joins[k - 1] == "crossfade":
            filters.append(f"[{vacc}][v{k}]xfade=transition=fade:duration={fade}:offset={length - fade:.3f}[{vout}]")
            if audio:
                filters.append(f"[{aacc}][a{k}]acrossfade=d={fade}:c1=tri:c2=tri[{aout}]")
            length += durs[k] - fade
        else:
            if audio:
                filters.append(f"[{vacc}][{aacc}][v{k}][a{k}]concat=n=2:v=1:a=1[{vout}c][{aout}]")
            else:
                filters.append(f"[{vacc}][v{k}]concat=n=2:v=1:a=0[{vout}c]")
            filters.append(f"[{vout}c]settb=AVTB[{vout}]")  # concat changes the time base; put it back
            length += durs[k]
        vacc, aacc = vout, aout
    if len(clips) == 1:  # nothing to join
        filters.append("[v0]null[v]" + (";[a0]anull[a]" if audio else ""))
    cmd += ["-filter_complex", ";".join(filters), "-map", "[v]"]
    if audio:
        cmd += ["-map", "[a]", "-c:a", "aac", "-b:a", "192k"]
    tmp = Path(str(dest) + ".part.mp4")
    cmd += ["-c:v", "libx264", "-preset", "medium", "-crf", "18", "-movflags", "+faststart", str(tmp)]
    r = subprocess.run(cmd, capture_output=True, text=True, timeout=1800)
    if r.returncode != 0 or not tmp.exists():
        tmp.unlink(missing_ok=True)
        raise HTTPException(500, f"ffmpeg couldn't join the clips: {r.stderr.strip()[-400:]}")
    tmp.replace(dest)
    return {"width": width, "height": height, "fps": fps, "audio": audio,
            "joins": joins, "fade": fade, "duration": round(length, 2)}


# --------------------------------------------------------------------------- music

MUSIC_TYPES = (".mp3", ".wav", ".m4a", ".aac", ".ogg", ".oga", ".flac", ".opus", ".aif", ".aiff")
MUSIC_DEFAULTS = {"enabled": True, "volume": 0.3, "duck": True, "loop": True, "start": 0.0,
                  "fade_in": 1.0, "fade_out": 2.0}


class MusicSettings(BaseModel):
    enabled: bool | None = None   # add it to stitched videos
    volume: float | None = None   # 0-1.5, gain on the track
    duck: bool | None = None      # dip under the video's own sound
    loop: bool | None = None      # repeat if shorter than the video
    start: float | None = None    # seconds into the track to start from
    fade_in: float | None = None
    fade_out: float | None = None


def music_file(slug, proj):
    m = proj.get("music")
    if not m:
        return None
    f = project_dir(slug) / "music" / m["file"]
    return f if f.is_file() else None


def trash_music(slug, m):
    f = project_dir(slug) / "music" / m["file"]
    if f.is_file():
        trash = project_dir(slug) / "trash"
        trash.mkdir(exist_ok=True)
        f.rename(trash / f.name)


@app.post("/api/projects/{slug}/music")
async def upload_music(slug: str, file: UploadFile = File(...)):
    """Sets the video's music track (replacing any earlier one, which goes to the trash)."""
    d = project_dir(slug) / "music"
    original = Path(file.filename or "music").name
    ext = Path(original).suffix.lower()
    if ext not in MUSIC_TYPES:
        raise HTTPException(400, f"use an audio file ({', '.join(MUSIC_TYPES)})")
    d.mkdir(exist_ok=True)
    stem = re.sub(r"[^A-Za-z0-9_-]+", "_", Path(original).stem)[:40].strip("_") or "music"
    dest = d / f"{stem}_{secrets.token_hex(3)}{ext}"
    dest.write_bytes(await file.read())
    try:
        seconds, _, _, _, has_audio = await run_in_threadpool(probe, dest)
    except HTTPException:
        seconds, has_audio = 0, False
    if not has_audio or seconds <= 0:
        dest.unlink(missing_ok=True)
        raise HTTPException(400, "couldn't read any sound in that file")
    with lock:
        proj = load(slug)
        old = proj.get("music")
        settings = {k: (old or {}).get(k, v) for k, v in MUSIC_DEFAULTS.items()}
        settings["start"] = 0.0
        proj["music"] = {"file": dest.name, "name": original, "seconds": round(seconds, 2), **settings}
        save(slug, proj)
    if old:
        trash_music(slug, old)
    return proj["music"]


@app.patch("/api/projects/{slug}/music")
def patch_music(slug: str, body: MusicSettings):
    with lock:
        proj = load(slug)
        m = proj.get("music")
        if not m:
            raise HTTPException(404, "no music track")
        for k, v in body.model_dump(exclude_none=True).items():
            if k == "volume":
                v = min(max(v, 0.0), 1.5)
            elif k == "start":
                v = min(max(v, 0.0), max(m["seconds"] - 0.5, 0.0))
            elif k in ("fade_in", "fade_out"):
                v = min(max(v, 0.0), 10.0)
            m[k] = v
        save(slug, proj)
    return m


@app.delete("/api/projects/{slug}/music")
def remove_music(slug: str):
    with lock:
        proj = load(slug)
        m = proj.pop("music", None)
        save(slug, proj)
    if m:
        trash_music(slug, m)
    return {"ok": True}


@app.get("/music/{slug}/{name}")
def music_track(slug: str, name: str):
    if not re.fullmatch(r"[A-Za-z0-9_.-]+", name):
        raise HTTPException(400, "bad file name")
    f = project_dir(slug) / "music" / name
    if not f.is_file():
        raise HTTPException(404, "no such track")
    return FileResponse(f)


class StitchRequest(BaseModel):
    transition: str = "smart"  # one of TRANSITIONS
    fade: float = 0.3          # transition length in seconds (not used for "cut")
    match_first: bool = True   # start each clip exactly on the image it was made from


def matched_clip(slug, sid, clip_file, seed_file):
    """The clip corrected to start exactly on its seed image (see firstframe.py), made once and
    kept in the scene folder; returns (file, report). Remade if the clip or seed changes."""
    key = hashlib.sha1(f"{clip_file}|{seed_file}|{clip_file.stat().st_mtime}|{seed_file.stat().st_mtime}|v2"
                       .encode()).hexdigest()[:10]
    dest = scene_dir(slug, sid) / f"matched_{clip_file.stem}_{key}.mp4"
    report_file = dest.with_suffix(".json")
    if dest.exists() and report_file.exists():
        return dest, json.loads(report_file.read_text())
    d, w, h, fps, _ = probe(clip_file)
    report = firstframe.match_first_frame(ffmpeg_exe(), clip_file, seed_file, dest, w, h, fps, d)
    report_file.write_text(json.dumps(report))
    return dest, report


def continues_from(prev_used, clip, scene):
    """True when the clip was made from a seed image taken from prev_used's last frame."""
    if not prev_used:
        return False
    take = next((i for i in scene.get("images", []) if i["ref"] == clip.get("image")), None)
    return ((take or {}).get("source") or {}).get("video") == prev_used["video"]


@app.post("/api/projects/{slug}/stitch")
async def stitch_project(slug: str, body: StitchRequest | None = None):
    """Joins every scene's chosen clip, in board order, into one MP4 in projects/<slug>/exports/.
    Scenes without a finished clip are left out (and listed in the reply).

    "smart" picks each join: a crossfade where the clip continues from the previous clip's last
    frame (it hides PixVerse's small jump with no visible double image), and a clean cut with
    smoothed sound between separate shots."""
    body = body or StitchRequest()
    if body.transition not in TRANSITIONS:
        raise HTTPException(400, f"transition must be one of {', '.join(TRANSITIONS)}")
    with lock:
        proj = load(slug)
        track = proj.get("music") if proj.get("music", {}).get("enabled") else None
        track_file = music_file(slug, proj) if track else None
        clips, used, skipped, continues, retouched, seeds = [], [], [], [], [], []
        for n, s in enumerate(proj["scenes"], 1):
            done = [v for v in s.get("videos", []) if v.get("ref")]
            clip = next((v for v in done if v["id"] == s.get("video")), None) or (done[-1] if done else None)
            if clip is None:
                skipped.append(n)
                continue
            take = next((i for i in s.get("images", []) if i["ref"] == clip.get("image")), None)
            if used:
                continues.append(continues_from(used[-1], clip, s))
                # a likeness fix changed the face, so that join can't be seamless
                retouched.append(bool((take or {}).get("likeness")))
            clips.append(image_path(slug, clip_ref(clip)))
            seed = None
            if clip.get("image"):
                try:
                    seed = image_path(slug, clip["image"])
                except HTTPException:
                    seed = None
            seeds.append(seed if seed and seed.exists() else None)
            chosen = next((r for r in clip.get("redubs", []) if r["id"] == clip.get("redub")), None)
            used.append({"scene": n, "scene_id": s["id"], "video": clip["id"], "clip": clip["ref"],
                         "lipsync": bool(chosen and chosen.get("kind") == "lipsync")})
    if not clips:
        raise HTTPException(400, "no scene has a finished video clip yet")
    t0 = time.time()
    # Start each clip exactly on its seed image (free, on this computer; cached per clip).
    matched = [None] * len(clips)
    if body.match_first:
        for k, seed in enumerate(seeds):
            if seed is None:
                continue
            try:
                f, rep_ = await run_in_threadpool(matched_clip, slug, used[k]["scene_id"], clips[k], seed)
                clips[k], matched[k] = f, rep_
            except Exception as e:
                log.warning("couldn't match the first frame of %s: %s", clips[k], e)
    if body.transition == "smart":
        # A continuation whose clips were both matched now meets exactly, so a plain cut is
        # seamless; otherwise (not matched, or the seed's face was retouched) a crossfade.
        joins = []
        for k, c in enumerate(continues):
            if not c:
                joins.append("sound")
            elif matched[k] and matched[k + 1] and not retouched[k] and not used[k]["lipsync"]:
                # (a lip-synced clip's end was redrawn, so it may not be the next seed exactly)
                joins.append("cut")
            else:
                joins.append("crossfade")
    else:
        joins = [body.transition] * len(continues)
    out_dir = project_dir(slug) / "exports"
    out_dir.mkdir(exist_ok=True)
    name = f"{slug}_{time.strftime('%Y%m%d-%H%M%S')}.mp4"
    fade = 0.0 if body.transition == "cut" else min(max(body.fade, 0.05), 3.0)
    mixed = None
    if track_file:
        plain = out_dir / f"{name}.nomusic.mp4"
        meta = await run_in_threadpool(stitch, clips, plain, joins, fade)
        try:
            mixed = await run_in_threadpool(
                music.add_music, ffmpeg_exe(), plain, track_file, out_dir / name, meta["duration"], meta["audio"],
                track["seconds"], track["volume"], track["duck"], track["loop"], track["start"],
                track["fade_in"], track["fade_out"])
        except Exception as e:
            raise HTTPException(500, str(e)[:500])
        finally:
            plain.unlink(missing_ok=True)
        mixed = {"name": track["name"], "volume": track["volume"], "duck": track["duck"], **mixed}
        meta["audio"] = True
    else:
        meta = await run_in_threadpool(stitch, clips, out_dir / name, joins, fade)
    entry = {"name": name, "scenes": used, "skipped": skipped, "transition": body.transition, **meta,
             "music": mixed,
             "requested": {"transition": body.transition, "fade": fade, "match_first": body.match_first},
             "matched": [{"scene": u["scene"], **m} for u, m in zip(used, matched) if m],
             "size": (out_dir / name).stat().st_size, "seconds": round(time.time() - t0, 1), "created": time.time()}
    with lock:
        proj = load(slug)
        proj.setdefault("exports", []).append(entry)
        save(slug, proj)
    log.info("stitched %d clips of %s into %s (%s: %s, %ss) in %.1fs", len(clips), slug, name,
             body.transition, ",".join(meta["joins"]) or "-", meta["fade"], entry["seconds"])
    return entry


@app.delete("/api/projects/{slug}/exports")
def remove_export(slug: str, name: str):
    """Drops a stitched video from the list and moves its file to projects/<slug>/trash/."""
    with lock:
        proj = load(slug)
        proj["exports"] = [e for e in proj.get("exports", []) if e["name"] != name]
        save(slug, proj)
    f = project_dir(slug) / "exports" / name
    if re.fullmatch(r"[A-Za-z0-9_.-]+\.mp4", name) and f.is_file():
        trash = project_dir(slug) / "trash"
        trash.mkdir(exist_ok=True)
        f.rename(trash / name)
    return {"ok": True}


@app.get("/exports/{slug}/{name}")
def export_file(slug: str, name: str, download: int = 0):
    if not re.fullmatch(r"[A-Za-z0-9_.-]+\.mp4", name):
        raise HTTPException(400, "bad file name")
    f = project_dir(slug) / "exports" / name
    if not f.is_file():
        raise HTTPException(404, "no such export")
    return FileResponse(f, media_type="video/mp4", filename=name if download else None)


@app.delete("/api/projects/{slug}/scenes/{sid}/videos")
def remove_video(slug: str, sid: str, id: str):
    """Drops a clip from the scene's list (its file stays on disk). A clip still generating stops
    being watched; PixVerse finishes it anyway and keeps the charge."""
    with lock:
        proj = load(slug)
        s = find_scene(proj, sid)
        s["videos"] = [v for v in s.get("videos", []) if v["id"] != id]
        if s.get("video") == id:
            done = [v for v in s["videos"] if v.get("ref")]
            s["video"] = done[-1]["id"] if done else None
        save(slug, proj)
    return s


@app.on_event("startup")
def resume_watching():
    """Clips that were generating when the server stopped: pick them up again."""
    for pj in PROJECTS.glob("*/project.json"):
        for s in json.loads(pj.read_text())["scenes"]:
            for v in s.get("videos", []):
                if v.get("status") == "generating" and v.get("video_id"):
                    log.info("resuming watch on video %s", v["video_id"])
                    watch(pj.parent.name, s["id"], v["id"], v["video_id"])
                for r in v.get("redubs", []):
                    if r.get("status") == "generating" and r.get("video_id"):
                        src = next((x for x in v["redubs"] if x["id"] == r.get("lipsync_of")), None)
                        if src and src.get("ref"):
                            log.info("resuming watch on lip sync %s", r["video_id"])
                            watch_lipsync(pj.parent.name, s["id"], v["id"], r["id"], r["video_id"], src["ref"])


@app.get("/media/{slug}/{sid}/{name}")
def media(slug: str, sid: str, name: str, download: str | None = None):
    """A project file. With ?download=<file name>, it's sent as a download under that name."""
    f = image_path(slug, f"{sid}/{name}")
    if download:
        stem = re.sub(r"[^A-Za-z0-9_-]+", "_", Path(download).stem).strip("_")[:80] or Path(name).stem
        return FileResponse(f, filename=stem + f.suffix)
    return FileResponse(f, headers={"Cache-Control": "max-age=31536000, immutable"})


@app.get("/")
def index():
    return FileResponse(STATIC / "index.html", headers={"Cache-Control": "no-cache"})


# Open pages. Each page holds one of these streams open; `./run.sh --app` watches the count and
# stops the server (and its window's browser) once the app window has closed.
live_pages = 0


@app.get("/api/app/live")
async def app_live():
    async def stream():
        global live_pages
        live_pages += 1
        try:
            while True:
                yield ": still here\n\n"
                await asyncio.sleep(15)
        finally:
            live_pages -= 1
    return StreamingResponse(stream(), media_type="text/event-stream", headers={"Cache-Control": "no-cache"})


@app.get("/api/app/pages")
def app_pages():
    return {"open": live_pages}


class NoCacheStatic(StaticFiles):
    """The UI files are small; always revalidate so edits show up on reload."""

    def file_response(self, *args, **kwargs):
        resp = super().file_response(*args, **kwargs)
        resp.headers["Cache-Control"] = "no-cache"
        return resp


app.mount("/static", NoCacheStatic(directory=STATIC), name="static")


if __name__ == "__main__":
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--host", default="127.0.0.1")
    ap.add_argument("--port", type=int, default=8100)
    a = ap.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(message)s")
    PROJECTS.mkdir(exist_ok=True)
    import uvicorn
    # Open pages hold a stream open (/api/app/live); don't wait for them when stopping.
    uvicorn.run(app, host=a.host, port=a.port, timeout_graceful_shutdown=1)
