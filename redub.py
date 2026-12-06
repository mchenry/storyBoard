"""Redub: replace the main character's voice in a clip with an ElevenLabs voice.

Steps (redub_clip):
  1. take the clip's sound as audio
  2. words: from dialogue written in the scene's prompts if there is any (no charge), else
     ElevenLabs speech-to-text, which also says who speaks when
  3. ElevenLabs voice isolator: the speech without the background
  4. line the isolated speech up with the original sound, sample-exact
  5. find when the main character speaks: their words' timings when transcribed (the speaker
     who talks most, unless one is named), else every stretch of speech
  6. ElevenLabs voice changer on just those stretches: same timing and delivery, new voice
  7. background: the original with the old voice lowered under the new one ("duck"), or with
     the isolated voice subtracted ("remove"); other speakers stay as they were
  8. mix, and put the new sound on the clip's unchanged picture

ElevenLabs is reached only through the `el` module passed in, so tests can stand in for it.
"""

import re
import subprocess
import tempfile
from pathlib import Path

import numpy as np

RATE = 44100


# --------------------------------------------------------------------------- audio helpers

def decode(ffmpeg, src, channels=2):
    """Any audio (or a video's sound) as float32 samples at RATE: shape (n, channels)."""
    r = subprocess.run([ffmpeg, "-v", "error", "-i", str(src), "-vn", "-f", "f32le", "-ac", str(channels),
                        "-ar", str(RATE), "-"], capture_output=True, timeout=300)
    if r.returncode != 0:
        raise RuntimeError(f"couldn't read the audio: {r.stderr.decode(errors='replace')[-300:]}")
    return np.frombuffer(r.stdout, dtype=np.float32).reshape(-1, channels).copy()


def write_wav(ffmpeg, samples, dest):
    """Writes float samples (n, channels) as 16-bit WAV."""
    ch = samples.shape[1]
    r = subprocess.run([ffmpeg, "-v", "error", "-y", "-f", "f32le", "-ac", str(ch), "-ar", str(RATE), "-i", "-",
                        "-c:a", "pcm_s16le", str(dest)], input=np.ascontiguousarray(samples, dtype=np.float32).tobytes(),
                       capture_output=True, timeout=300)
    if r.returncode != 0:
        raise RuntimeError(f"couldn't write audio: {r.stderr.decode(errors='replace')[-300:]}")


def fit(x, n):
    """Pads with silence or trims to n samples."""
    if len(x) >= n:
        return x[:n]
    return np.concatenate([x, np.zeros((n - len(x),) + x.shape[1:], dtype=x.dtype)])


def lateness(ref, sig, max_lag):
    """How many samples sig lags behind ref (negative if it's ahead), within +-max_lag, found by
    cross-correlation. shift(sig, lateness(ref, sig, ...)) lines sig up with ref."""
    n = len(ref) + len(sig)
    size = 1 << (n - 1).bit_length()
    # corr[k] = sum over t of sig[t + k] * ref[t]: peaks at k = how late sig is.
    corr = np.fft.irfft(np.fft.rfft(sig, size) * np.conj(np.fft.rfft(ref, size)), size)
    m = int(max_lag)
    window = np.concatenate([corr[-m:], corr[: m + 1]])  # k = -m .. m
    return int(np.argmax(window)) - m


def shift(x, lag):
    """Moves x earlier by lag samples (later if negative), keeping its length."""
    if lag > 0:
        return np.concatenate([x[lag:], np.zeros((lag,) + x.shape[1:], dtype=x.dtype)])
    if lag < 0:
        return np.concatenate([np.zeros((-lag,) + x.shape[1:], dtype=x.dtype), x[:lag]])
    return x


def envelope(x, hop=441):
    """RMS level every 10 ms (mono input)."""
    frames = len(x) // hop
    return np.sqrt(np.mean(x[: frames * hop].reshape(frames, hop) ** 2, axis=1) + 1e-12)


def mask_from_segments(segments, n, ramp=0.03):
    """1 inside the (start, end) second ranges, 0 outside, with short ramps so nothing clicks."""
    m = np.zeros(n, dtype=np.float32)
    for a, b in segments:
        m[max(0, int(a * RATE)): min(n, int(b * RATE))] = 1.0
    k = max(1, int(ramp * RATE))
    kernel = np.ones(k, dtype=np.float32) / k
    return np.clip(np.convolve(m, kernel, mode="same"), 0, 1)


def merge(segments, gap=0.35, pad=0.12, total=None):
    """Joins ranges closer than gap seconds, and widens each by pad."""
    out = []
    for a, b in sorted(segments):
        a, b = max(0.0, a - pad), b + pad if total is None else min(total, b + pad)
        if out and a - out[-1][1] <= gap:
            out[-1][1] = max(out[-1][1], b)
        else:
            out.append([a, b])
    return [tuple(s) for s in out]


def speech_segments(voice, total):
    """Stretches where the (isolated) voice is speaking, from its loudness."""
    env = envelope(voice)
    if env.max() < 1e-4:
        return []
    thr = max(0.08 * np.percentile(env, 95), 1e-3)
    on = env > thr
    segs, start = [], None
    for i, v in enumerate(on):
        if v and start is None:
            start = i
        elif not v and start is not None:
            segs.append((start / 100, i / 100))
            start = None
    if start is not None:
        segs.append((start / 100, len(on) / 100))
    return merge([s for s in segs if s[1] - s[0] >= 0.08], total=total)


# --------------------------------------------------------------------------- words

QUOTE = re.compile(r'"([^"]{2,})"|“([^”]{2,})”')


def dialogue_from_prompts(*texts):
    """Lines of dialogue written in quotes in the scene's prompts, in order, without repeats."""
    lines = []
    for t in texts:
        for m in QUOTE.finditer(t or ""):
            line = (m.group(1) or m.group(2)).strip()
            if line and line not in lines:
                lines.append(line)
    return lines


def speakers_from(transcript):
    """{speaker_id: {"text", "seconds", "segments"}} from a speech-to-text result."""
    out = {}
    for w in transcript.get("words", []):
        if w.get("type") != "word" or w.get("start") is None or w.get("end") is None:
            continue
        sp = w.get("speaker_id") or "speaker_0"
        d = out.setdefault(sp, {"words": [], "seconds": 0.0, "segments": []})
        d["words"].append(w["text"])
        d["seconds"] += max(0.0, w["end"] - w["start"])
        d["segments"].append((w["start"], w["end"]))
    return {sp: {"text": " ".join(d["words"]), "seconds": round(d["seconds"], 2), "segments": d["segments"]}
            for sp, d in out.items()}


# --------------------------------------------------------------------------- the pipeline

def redub_clip(el, ffmpeg, clip_file, dest, voice_id, prompts=(), transcribe=None,
               main_speaker=None, background="duck", duck_db=-20.0, log=print):
    """Writes dest: clip_file's picture with the main character re-voiced by voice_id.

    transcribe: True/False forces speech-to-text on/off; None transcribes only when the prompts
    hold no quoted dialogue. Returns a report (words, speakers, steps run, timings)."""
    with tempfile.TemporaryDirectory() as tmp:
        tmp = Path(tmp)
        original = decode(ffmpeg, clip_file)
        n = len(original)
        if n == 0 or np.abs(original).max() < 1e-4:
            raise ValueError("this clip has no sound to redub")
        total = n / RATE
        orig_wav = tmp / "original.wav"
        write_wav(ffmpeg, original, orig_wav)

        lines = dialogue_from_prompts(*prompts)
        if transcribe is None:
            transcribe = not lines
        steps = (["transcribe"] if transcribe else []) + ["isolate", "voice_change"]

        report = {"words_from": "speech-to-text" if transcribe else "prompt", "lines": lines,
                  "speakers": {}, "main_speaker": None, "steps": steps, "background": background,
                  "seconds": round(total, 2)}
        speakers = {}
        if transcribe:
            log("redub: transcribing")
            t = el.transcribe(orig_wav)
            speakers = speakers_from(t)
            report["text"] = t.get("text", "")
            report["language"] = t.get("language_code")
            report["speakers"] = {sp: {"text": d["text"], "seconds": d["seconds"]} for sp, d in speakers.items()}
            if not speakers:
                raise ValueError("no speech was found in this clip")

        log("redub: isolating the voice")
        iso_file = tmp / "isolated"
        iso_file.write_bytes(el.isolate(orig_wav))
        iso = fit(decode(ffmpeg, iso_file), n)
        # Line it up with the original and match its level, so it can be subtracted cleanly.
        mono_o, mono_i = original.mean(axis=1), iso.mean(axis=1)
        lag = lateness(mono_o, mono_i, 0.5 * RATE)
        iso = shift(iso, lag)
        mono_i = iso.mean(axis=1)
        gain = float(np.dot(mono_o, mono_i) / max(np.dot(mono_i, mono_i), 1e-12))
        voice = iso * float(np.clip(gain, 0.0, 4.0))
        report["alignment_ms"] = round(lag / RATE * 1000, 1)

        speech = speech_segments(voice.mean(axis=1), total)
        if speakers:
            main = main_speaker if main_speaker in speakers else max(speakers, key=lambda s: speakers[s]["seconds"])
            report["main_speaker"] = main
            main_segs = merge(speakers[main]["segments"], total=total)
        else:
            main_segs = speech
        if not main_segs:
            raise ValueError("no speech was found in this clip")
        report["main_segments"] = [(round(a, 2), round(b, 2)) for a, b in main_segs]
        main_mask = mask_from_segments(main_segs, n)[:, None]
        speech_mask = np.maximum(mask_from_segments(speech, n)[:, None], main_mask)

        main_voice = voice * main_mask
        other_voices = voice * np.clip(speech_mask - main_mask, 0, 1)

        log("redub: changing the voice")
        main_wav = tmp / "main.wav"
        write_wav(ffmpeg, main_voice, main_wav)
        new_file = tmp / "new_voice"
        new_file.write_bytes(el.change_voice(main_wav, voice_id))
        new = fit(decode(ffmpeg, new_file), n)
        # The converted speech can come back slightly delayed (MP3); line it up by loudness.
        late = lateness(envelope(main_voice.mean(axis=1)), envelope(new.mean(axis=1)), 30)  # 10 ms steps, +-0.3 s
        new = shift(new, late * 441)
        report["voice_change_delay_ms"] = late * 10
        new = new * mask_from_segments(merge(main_segs, pad=0.05, total=total), n)[:, None]
        # Match loudness to the voice it replaces.
        level_old = np.sqrt(np.mean(main_voice ** 2) + 1e-12)
        level_new = np.sqrt(np.mean(new ** 2) + 1e-12)
        new = new * float(np.clip(level_old / level_new, 0.1, 10.0))
        # Keep the new voice on its own (same length and timing as the clip): lip sync uses it,
        # so the mouth follows the speech alone, not the background.
        voice_file = Path(dest).with_name(Path(dest).stem + "_voice.wav")
        write_wav(ffmpeg, new, voice_file)
        report["voice_file"] = voice_file.name

        if background == "remove":
            bed = original - voice                      # everything but the speech
            bed = bed + other_voices                    # other speakers stay as they were
        else:
            duck = 10 ** (duck_db / 20)
            bed = original * (1 - main_mask * (1 - duck))  # old voice lowered under the new one
        mix = bed + new
        peak = float(np.abs(mix).max())
        if peak > 0.99:
            mix = mix * (0.99 / peak)

        mix_wav = tmp / "mix.wav"
        write_wav(ffmpeg, mix, mix_wav)
        part = Path(str(dest) + ".part.mp4")
        r = subprocess.run([ffmpeg, "-v", "error", "-y", "-i", str(clip_file), "-i", str(mix_wav),
                            "-map", "0:v:0", "-map", "1:a:0", "-c:v", "copy", "-af", "apad", "-c:a", "aac", "-b:a", "192k",
                            "-shortest", "-movflags", "+faststart", str(part)], capture_output=True, timeout=300)
        # (apad + shortest: the sound is padded to the picture's length, so no frame is lost)
        if r.returncode != 0:
            part.unlink(missing_ok=True)
            raise RuntimeError(f"couldn't write the redubbed clip: {r.stderr.decode(errors='replace')[-300:]}")
        part.replace(dest)
        return report
