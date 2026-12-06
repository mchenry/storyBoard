"""Lays a music track under a stitched video (ffmpeg, on this computer, free).

The music is trimmed (or looped) to the video's length, set to `volume`, faded in and out, and
mixed under the video's own sound. With `duck`, the music dips automatically while the video's
sound is loud (speech, effects) and comes back up in the gaps. The picture is copied unchanged.
"""

import os
import subprocess


def add_music(ffmpeg, video, music, dest, duration, video_has_audio, music_seconds,
              volume=0.3, duck=True, loop=True, start=0.0, fade_in=1.0, fade_out=2.0):
    """Writes dest: video with the music mixed under its sound. Returns what was done."""
    start = max(0.0, min(start, max(music_seconds - 0.5, 0.0)))
    available = music_seconds - start
    looped = loop and available < duration
    # Where the music stops: the video's end, or the track's end if it's shorter and not looped.
    end = duration if looped or available >= duration else available
    fade_in = max(0.0, min(fade_in, end / 2))
    fade_out = max(0.0, min(fade_out, end / 2))
    cmd = [ffmpeg, "-v", "error", "-y", "-i", str(video), "-i", str(music)]
    # Trim and loop inside the filter, on sample counts: seeking the input leaves a few silent
    # milliseconds at the start (a gap at every repeat), and -stream_loop makes the timestamps
    # jump back at each repeat, which throws off the fades.
    m = (f"[1:a]aresample=48000,aformat=sample_fmts=fltp:channel_layouts=stereo,"
         f"atrim=start={start:.3f},asetpts=N/SR/TB")
    if looped:
        m += f",aloop=loop=-1:size={int(available * 48000) + 48000},asetpts=N/SR/TB"
    m += f",atrim=0:{end:.3f},volume={volume:.3f}"
    if fade_in:
        m += f",afade=t=in:st=0:d={fade_in:.3f}:curve=qsin"
    if fade_out:
        m += f",afade=t=out:st={end - fade_out:.3f}:d={fade_out:.3f}:curve=qsin"
    m += f",apad,atrim=0:{duration:.3f}"
    graph = [m + "[m]"]
    if video_has_audio:
        graph.append("[0:a]aresample=48000,aformat=sample_fmts=fltp:channel_layouts=stereo[v0]")
        if duck:
            # The video's own sound drives a compressor on the music: loud sound, quieter music.
            graph.append("[v0]asplit=2[vs][key]")
            graph.append("[m][key]sidechaincompress=threshold=0.02:ratio=6:attack=40:release=500[md]")
            graph.append("[vs][md]amix=inputs=2:duration=first:normalize=0,alimiter=limit=0.97[a]")
        else:
            graph.append("[v0][m]amix=inputs=2:duration=first:normalize=0,alimiter=limit=0.97[a]")
    else:
        graph.append("[m]anull[a]")
    tmp = f"{dest}.part.mp4"
    cmd += ["-filter_complex", ";".join(graph), "-map", "0:v:0", "-map", "[a]", "-c:v", "copy",
            "-c:a", "aac", "-b:a", "192k", "-t", f"{duration:.3f}", "-movflags", "+faststart", tmp]
    r = subprocess.run(cmd, capture_output=True, text=True, timeout=1800)
    if r.returncode != 0:
        if os.path.exists(tmp):
            os.remove(tmp)
        raise RuntimeError(f"ffmpeg couldn't add the music: {r.stderr.strip()[-400:]}")
    os.replace(tmp, dest)
    return {"looped": looped, "music_ends": round(end, 2), "ducked": bool(duck and video_has_audio)}
