"""Makes a PixVerse clip start exactly on the image it was made from.

PixVerse redraws its input image a little as it animates it: the clip's first frame comes out with
slightly different colour and detail. Where a clip was made from the previous clip's last frame,
that shows as a "pop" at the join. This fixes it on this computer, free:

  1. Colour: a per-channel gain and offset that maps the clip's first frame onto the seed image's
     colours. Applied in full at the start and eased out over `ramp` seconds, so the clip's end is
     untouched (it still matches the next scene's seed, if that was taken from it).
  2. Detail: the seed image itself is blended over the first `blend` seconds, fully at frame one
     and gone by `blend`, so the clip starts on the exact seed.

The sound is copied unchanged.
"""

import os
import subprocess

import numpy as np


def _frame(ffmpeg, args, w, h):
    """One RGB frame, w x h, as a float array, from ffmpeg input args."""
    r = subprocess.run([ffmpeg, "-v", "error", *args, "-frames:v", "1", "-vf", f"scale={w}:{h}:flags=area",
                        "-f", "rawvideo", "-pix_fmt", "rgb24", "-"], capture_output=True, timeout=120)
    if r.returncode != 0 or len(r.stdout) < w * h * 3:
        raise RuntimeError(f"couldn't read a frame: {r.stderr.decode(errors='replace').strip()[:300]}")
    return np.frombuffer(r.stdout[: w * h * 3], np.uint8).reshape(h, w, 3).astype(np.float64)


def difference(a, b):
    """Mean absolute difference per pixel and channel, 0-255."""
    return float(np.abs(a - b).mean())


def colour_fit(frame, seed):
    """Per-channel (gain, offset) that maps frame's colour distribution onto seed's."""
    fit = []
    for c in range(3):
        f, s = frame[..., c], seed[..., c]
        gain = s.std() / f.std() if f.std() > 1 else 1.0
        gain = float(np.clip(gain, 0.7, 1.4))
        fit.append((gain, float(s.mean() - gain * f.mean())))
    return fit


def match_first_frame(ffmpeg, clip, seed, dest, w, h, fps, duration, blend=0.3, ramp=1.5):
    """Writes dest: clip, starting exactly on seed. Returns before/after differences of the
    first frame from the seed, and the colour fit used."""
    blend = min(blend, duration / 2)
    ramp = max(blend, min(ramp, duration))
    first = _frame(ffmpeg, ["-i", str(clip)], w, h)
    target = _frame(ffmpeg, ["-i", str(seed)], w, h)
    fit = colour_fit(first, target)
    lut = ":".join(f"{ch}='clip(val*{g:.5f}+{o:.3f},0,255)'" for ch, (g, o) in zip("rgb", fit))
    def fade_out_a(seconds):
        """blend expression: all A on the first frame, all B after `seconds`. Uses the frame
        number (blend counts it from 1); its T variable doesn't advance with these inputs."""
        k = f"clip((N-1)/{fps * seconds:.3f}\\,0\\,1)"
        return f"all_expr='A*(1-{k})+B*{k}'"

    graph = (
        f"[0:v]setpts=PTS-STARTPTS,format=gbrp,split[o][c];"
        f"[c]lutrgb={lut},format=gbrp[k];"
        # full correction at the start, none from `ramp` on (A = corrected, B = original)
        f"[k][o]blend={fade_out_a(ramp)}[m];"
        f"[1:v]scale={w}:{h}:flags=lanczos,setsar=1,format=gbrp,setpts=PTS-STARTPTS[s];"
        # the seed itself over the first `blend` seconds (A = seed, B = clip)
        f"[s][m]blend={fade_out_a(blend)}:shortest=1,format=yuv420p[v]"
    )
    tmp = f"{dest}.part.mp4"
    cmd = [ffmpeg, "-v", "error", "-y", "-i", str(clip),
           "-loop", "1", "-framerate", f"{fps}", "-t", f"{duration + 1:.3f}", "-i", str(seed),
           "-filter_complex", graph, "-map", "[v]", "-map", "0:a?", "-c:a", "copy",
           "-c:v", "libx264", "-preset", "medium", "-crf", "16", "-r", f"{fps}",
           "-t", f"{duration:.3f}", "-movflags", "+faststart", tmp]
    r = subprocess.run(cmd, capture_output=True, text=True, timeout=900)
    if r.returncode != 0:
        raise RuntimeError(f"ffmpeg couldn't match the first frame: {r.stderr.strip()[-300:]}")
    os.replace(tmp, dest)
    after = _frame(ffmpeg, ["-i", str(dest)], w, h)
    return {"before": round(difference(first, target), 2), "after": round(difference(after, target), 2),
            "fit": [[round(g, 4), round(o, 2)] for g, o in fit], "blend": blend, "ramp": ramp}
