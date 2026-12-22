# Storyboard

A web storyboard for making AI videos. Each video is a board of scene tiles; each scene has a
description and a seed image (the first frame), made with Gemini from a prompt plus optional
reference images.

```bash
./run.sh            # first run builds .venv; then open http://localhost:8100
```

**On a Mac, double-click `Storyboard.app`** (in this folder; drag it to the Dock to keep it
there). It starts the server (via `run.sh`, so keys and venv load as usual; output goes to
`storyboard.log`), shows the page in its own maximized window with its own Dock icon, and stops
the server when you close the window or quit. If a server is already running on 8100, it opens
that one and leaves it running when you quit. The app is built from `app/Storyboard.swift` (needs
Xcode or its Command Line Tools): `app/build.sh` builds it, and `./run.sh --app` builds it when
missing or out of date. It's a small native window using WebKit (Safari's engine): dialogs, file
uploads, drag and drop, and downloads (a save dialog) work as in a browser; right-click > Inspect
Element opens the developer tools. If the project folder moves, rebuild it, or keep the app in
the folder (it looks for `run.sh` beside itself first).

From a terminal, the same window, with the server's log in the terminal:

```bash
./run.sh --app      # also works with --port 9000 etc.; --app=chrome for a Chrome-style window
```

Without the Mac app (elsewhere, or if it can't be built) `--app` uses Chrome, Edge, Brave or
Chromium in app mode (no tabs or address bar, a separate profile in `~/.storyboard-app`).
Settings kept in the browser (e.g. stitch options) are separate from your normal browser's.

Or, to have the keys and venv in your own shell (for scripts, a Python prompt, etc.):

```bash
source setup.sh     # loads the *_key.txt files and activates .venv
./server.py
```

Keys live in `*_key.txt` files in this folder, kept out of git: `gemini_key.txt` →
`GEMINI_API_KEY` (used for images), `elevenlabs_key.txt` → `ELEVENLABS_API_KEY` (redubs) and
`lumen_key.txt` → `LUMEN_API_KEY` (writing scripts and scenes, via NCSA's Lumen gateway;
`STORYBOARD_LUMEN_MODEL` picks the model, default `glm-5.3`). `GEMINI_IMAGE_MODEL` picks
the image model (default `gemini-3.1-flash-image`, about $0.10 an image).

## Using it

- **+ New video** makes a project. Set its aspect ratio and an optional *style* line that is
  added to every scene's prompt, so all scenes share a look.
- **✨ Write** has Lumen write a script on a topic (with optional notes, a number of scenes and
  the clip length) and break it into scenes, each with a title, description, seed prompt (the
  first frame, written to stand on its own, with characters described the same way every time)
  and video prompt (the action, camera and any dialogue for that clip). Look it over, edit or
  untick scenes, ask for changes (**Revise**), then **Add scenes to the board**; it can also set
  the video's style. The last draft is kept with the project. A draft costs about a cent; it's
  counted in the video's total under Lumen.
- **Make N seeds** (shown when scenes have a seed prompt but no seed image) draws all of them
  with Gemini, three at a time, after showing the estimated cost.
- **+ Add scene** adds a tile. Click a tile to edit it: title, description, image prompt
  ("copy from description" fills it in), reference images, generate.
- Reference images keep characters and places consistent from scene to scene. Ways to add one:
  - drop image files anywhere on the open editor, or straight onto any tile on the board
  - drag a board tile into the editor to use that scene's seed
  - drag a take, reference or seed from the editor onto another tile
  - paste, **upload…**, or pick **from this video…**
- Every generation is kept as a *take*; click one to make it the seed. Double-click to enlarge.
- Costs: each Gemini call returns its tokens (input, image out, text/thinking out) and an
  estimated cost, from the `PRICES` table in `server.py`. After generating, a message shows the
  cost and the video's running total. Each take shows its cost; hover for the breakdown.
  The editor shows the scene's total and the header shows the video's. Failed attempts that
  Gemini still billed are counted too. These are estimates: Google's billing page is the truth.
- **Video** (PixVerse image-to-video, from the scene's seed image): write a motion prompt,
  pick model (V6, C1, V5.6, V5.5, V5), length, quality, audio and an optional seed. The
  estimated credits and dollars show before you generate (from PixVerse's price table, 225
  credits = $1). The charge PixVerse reports is what's recorded. Clips take a few minutes; the
  page checks every 5 s, and the server keeps watching (also across restarts). Every clip is
  kept; click a finished one to make it the scene's video. Hover a tile to play its video.
  The header shows remaining PixVerse credits (click to refresh). A failed clip may be refunded
  by PixVerse; check the ledger on platform.pixverse.ai.
- **Continue from the previous clip:** when the scene before has a finished clip, the editor
  offers **Use scene N's last frame** (that clip's final frame becomes a new take and the seed)
  and **last frame of scene N** (adds it as a reference). **From this video…** also lists the
  end frame of every other scene's clips. Frames come out at the clip's resolution (e.g. 640×360
  for a 360p clip). Uses the system `ffmpeg`, or the one bundled with `imageio-ffmpeg`.
- **Stitch video** joins each scene's chosen clip (or its newest finished one), in board order,
  into one MP4 in `projects/<video>/exports/`; scenes without a clip are left out and named.
  Clips are scaled to the largest clip's size and the first clip's frame rate, and silent clips
  get silence so the sound stays in step. Free: it runs ffmpeg on this computer.
  The picker beside it chooses how clips meet, with a length of 0.1–2 s:
  - **Smart** (default): picks each join. Where a scene's clip was made from the previous
    clip's last frame: a seamless plain cut when first frames are matched (below), else a
    crossfade of the chosen length (also used when the seed's face was retouched by Fix
    likeness). Between separate shots: a clean cut with smooth sound.
  - **Cut**: end to end.
  - **Cut + smooth sound**: the picture cuts cleanly; the sound eases out and back in.
  - **Dip to black**: fade out to black and back in, sound too; never a double image.
  - **Crossfade**: the shots blend, sound too. Each one overlaps two clips, so the video gets
    shorter by the fade length per join.
  A length longer than half the shortest clip is shortened to fit.
  **Match first frames** (on by default): PixVerse redraws its input image a little, so a clip
  doesn't start exactly on its seed (at a last-frame join that shows as a "pop"). Stitching
  corrects each clip's colour toward its seed (fully at the start, easing out over 1.5 s, so the
  clip's end is untouched) and blends the real seed over the first 0.3 s, so frame one is the
  seed. Measured on the bse633 clips: first frame vs seed went from about 9 to about 1.7 (0-255
  scale; ~1.7 is re-encoding noise), and the joins became smaller than an ordinary frame step.
  The corrected copies are kept as `scenes/<id>/matched_*.mp4` and reused; the original clips
  are not changed. See `firstframe.py`.
  **♪ Music** (beside the stitch options): a music track laid under every stitched video. Drop or
  choose an audio file (MP3, WAV, M4A, AAC, OGG, FLAC), then set its volume, where in the track to
  start, fade in and out, **Loop if shorter than the video** (else it fades out where the track
  ends) and **Lower the music under the clips' sound** (ducking: it dips about 10 dB while speech or
  effects are loud and comes back up in the gaps). Untick **Add to stitched videos** to stitch
  without it. Settings apply on the next stitch; videos already stitched keep theirs. The track is
  kept in `projects/<video>/music/`; replacing or removing it moves the old one to the trash.
  See `music.py`.
  **Stitched (N)** opens a player with every stitched version, a Download link and Delete
  (moves the file to `projects/<video>/trash/`).
- **Cast** (project bar): the video's characters. Each can have a **face photo** (click or drop
  an image on the face slot), used to keep their likeness, and a **voice** from your ElevenLabs
  account, used for redubbing (▶ plays the voice's sample). A name plus either one is enough.
- **Fix likeness** (seed section): Gemini redraws the chosen character's face in the seed image
  to match their face photo, keeping the rest of the frame (one Gemini image, about $0.08). The
  result is a new take made the seed; the old seed stays in the takes. Tick **also when using a
  previous clip's last frame** to do it automatically after **Use scene N's last frame**, so
  small face changes don't build up from scene to scene. Smart stitching still treats the next
  clip as a continuation.
- **Redub voice** (under a scene's clips, on the chosen clip): re-voices the main character
  with their cast voice, so a character sounds the same in every scene. Words come from quoted
  dialogue in the scene's prompts, or ElevenLabs speech-to-text, which also separates speakers
  (the one who talks most is the main character, or pick one). ElevenLabs isolates the voice;
  only the main character's lines go through the voice changer, which keeps their timing (so
  lip sync holds); the result is mixed back over the background and put on the unchanged
  picture. **Lower old voice** keeps the original faintly under the new one;
  **Remove old voice (experimental)** subtracts it. Each redub is a version of the clip: click
  one (or Original sound) to choose what plays and what Stitch video uses. The estimate shows
  before you run it (330 credits/min transcribing, 1,000/min each for isolation and voice
  change); afterwards the credits really used are read from your ElevenLabs balance.
- **Lip sync** (on a redub, in the clip's versions): the redub keeps the original timing (measured
  within about 10 ms), but the mouth was drawn for the old voice. Lip sync sends the clip's
  picture and the redub's new voice alone (no background) to PixVerse's Lipsync, which redraws
  the mouth to match; the redub's full sound is then put back on the new picture. It's a new
  version under its redub (↳ Lip-synced), chosen automatically when ready if that redub was
  playing. 4 PixVerse credits per second of sound, rounded up (about 20–24 credits, ~$0.10, for a
  5 s clip); the server keeps watching across restarts. Redubs made before this feature have no
  separate voice track, so their full sound is sent instead. Smart stitching crossfades after a
  lip-synced clip, since its last frame was redrawn too.
- **Total ~$…** (top right): the video's estimated cost so far. Click it for the breakdown:
  by service (Gemini, PixVerse, ElevenLabs) and by scene, plus what went on takes, clips and
  scenes since removed. Click a scene row to open it. **In use** columns count only what the
  video uses now: each scene's seed image (plus the take a likeness fix started from), the clip
  Stitch video uses, and that clip's chosen redub.
- **Delete project** (right of the style box) moves the whole project to `projects/.trash/`;
  move its folder back into `projects/` to restore it.
- Drag tiles to reorder. Deleting a scene moves its files to `projects/<video>/trash/`.

## Files

```
projects/<video>/project.json        title, aspect, style, scenes in order, spend estimate
projects/<video>/scenes/<id>/        reference uploads (ref_*.png) and takes (seed_*.png)
server.py                            FastAPI server + Gemini calls
firstframe.py                        makes a clip start exactly on its seed image (used by Stitch)
lumen.py                             Lumen client (scripts and scenes)
music.py                             mixes the music track under a stitched video
app/                                 source of Storyboard.app (Storyboard.swift, icon, build.sh)
static/                              the UI (index.html, app.js, style.css)
```
