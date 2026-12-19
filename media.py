"""Reads and writes videos through ffmpeg.

The video is never loaded into memory, so a 10 GB file costs about the same RAM
as a small one. Only the standard library is imported here, because the web
process uses this file and has to stay small.
"""
import json
import os
import subprocess


class MediaError(Exception):
    """The video can't be translated. The message is safe to show to the user."""


def run(args, timeout, data=None):
    stdin = {"input": data} if data is not None else {"stdin": subprocess.DEVNULL}
    try:
        return subprocess.run(args, capture_output=True, timeout=timeout, **stdin)
    except subprocess.TimeoutExpired:
        raise MediaError("The video took too long to read. Try a shorter or smaller video.")


def probe(path):
    """Return the duration, size and whether there's sound, or raise MediaError."""
    out = run(["ffprobe", "-v", "error", "-show_entries",
               "format=duration:stream=codec_type,duration:stream_disposition=attached_pic",
               "-of", "json", path], 60)
    try:
        data = json.loads(out.stdout)
        streams = data.get("streams", [])
        durations = [data.get("format", {}).get("duration")] + [s.get("duration") for s in streams]
        duration = next(float(d) for d in durations if d not in (None, "N/A"))
    except (ValueError, StopIteration):
        raise MediaError("This file couldn't be read as a video. It may be damaged or incomplete.")

    if not any(s.get("codec_type") == "video" and not s.get("disposition", {}).get("attached_pic") for s in streams):
        raise MediaError("This file has no video in it.")
    if duration <= 0:
        raise MediaError("This video is empty.")
    if not any(s.get("codec_type") == "audio" for s in streams):
        raise MediaError("This video has no sound, so there's nothing to translate.")
    return {"duration": duration, "size": os.path.getsize(path)}


def save_outputs(folder, voice, source=None):
    """Write audio.mp3, and the video with its sound replaced by `voice` (a .wav).

    The picture is copied as it is, which takes seconds and loses no quality.
    Returns the video's file name, or None when there's no source video.
    """
    audio = ["-c:a", "libmp3lame", "-b:a", "64k", os.path.join(folder, "audio.mp3")]
    if source is None:
        out = run(["ffmpeg", "-v", "error", "-y", "-i", voice, *audio], 1800)
        if out.returncode:
            raise MediaError("The translated audio couldn't be saved.")
        return None
    # MP4 plays everywhere. The others are for the few picture formats MP4 doesn't accept.
    for name, codec in (("video.mp4", "aac"), ("video.webm", "libopus"), ("video.mkv", "aac")):
        path = os.path.join(folder, name)
        out = run(["ffmpeg", "-v", "error", "-y", "-i", source, "-i", voice,
                   "-map", "0:V:0", "-map", "1:a:0", "-c:v", "copy", "-c:a", codec, "-b:a", "96k", path,
                   "-map", "1:a:0", *audio], 1800)
        if out.returncode == 0:
            return name
        print(f"[media] {name} failed: {out.stderr.decode(errors='replace')[-300:]}")
        if os.path.exists(path):
            os.remove(path)
    raise MediaError("The translated video couldn't be saved. Try converting it to MP4 first.")
