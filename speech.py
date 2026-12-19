"""Speech to text, and text back to speech that lines up with the video."""
import asyncio
import os
import wave

import edge_tts
import httpx
import numpy as np

from languages import LANGUAGES
from media import MediaError, run

HEAR_RATE = 16000       # what Whisper listens at
SPEAK_RATE = 24000      # what the voices are made at
FAST_MODEL = "base"
ACCURATE_MODEL = "small"
CPU_THREADS = int(os.getenv("WHISPER_THREADS", "2"))
GROQ_MODEL = os.getenv("GROQ_MODEL", "whisper-large-v3-turbo")

MAX_LINE_SECONDS = 12
MAX_PAUSE = 0.7         # a longer silence than this starts a new line
MAX_SPEEDUP = 1.5       # faster than this is hard to follow
VOICES_AT_ONCE = 16


# ---------- speech to text ----------

def transcribe(path, accurate):
    """Return (lines, language). Each line is {"start", "end", "text"} in seconds."""
    segments = None
    if os.getenv("GROQ_API_KEY"):
        try:
            segments, language = _groq(path)
        except (httpx.HTTPError, KeyError, ValueError) as e:
            print(f"[speech] Groq failed, transcribing here instead: {type(e).__name__}: {e}")
    if segments is None:
        segments, language = _whisper(path, accurate)
    lines = join_lines(segments)
    if not lines:
        raise MediaError("No speech was found in this video.")
    return lines, language


def _groq(path):
    """Whisper on Groq's servers: free, and done in a second or two. Opus keeps 2 hours under its 25 MB limit."""
    sound = run(["ffmpeg", "-v", "error", "-nostdin", "-i", path, "-vn", "-ac", "1", "-ar", str(HEAR_RATE),
                 "-c:a", "libopus", "-b:a", "24k", "-f", "ogg", "-"], 1800).stdout
    if not sound:
        raise MediaError("The audio couldn't be read.")
    response = httpx.post("https://api.groq.com/openai/v1/audio/transcriptions",
                          headers={"Authorization": f"Bearer {os.environ['GROQ_API_KEY']}"},
                          data={"model": GROQ_MODEL, "response_format": "verbose_json"},
                          files={"file": ("speech.ogg", sound)}, timeout=120)
    response.raise_for_status()
    data = response.json()
    segments = [(s["start"], s["end"], s["text"]) for s in data["segments"] if s.get("no_speech_prob", 0) < 0.8]
    return segments, data.get("language") or ""


def _whisper(path, accurate):
    from faster_whisper import BatchedInferencePipeline, WhisperModel   # slow to import, so only when needed

    sound = run(["ffmpeg", "-v", "error", "-nostdin", "-i", path, "-vn", "-ac", "1",
                 "-ar", str(HEAR_RATE), "-f", "s16le", "-"], 1800).stdout
    if not sound:
        raise MediaError("The audio couldn't be read.")
    sound = np.frombuffer(sound, np.int16).astype(np.float32) / 32768.0
    model = WhisperModel(ACCURATE_MODEL if accurate else FAST_MODEL, device="cpu", compute_type="int8",
                         cpu_threads=CPU_THREADS)
    segments, info = BatchedInferencePipeline(model).transcribe(sound, beam_size=1, batch_size=8,
                                                                without_timestamps=False)
    return [(s.start, s.end, s.text) for s in segments], info.language


def join_lines(segments):
    """Join pieces of a sentence, so it's translated and spoken as a whole."""
    lines = []
    for start, end, text in segments:
        text = text.strip()
        if not any(c.isalnum() for c in text):
            continue
        last = lines[-1] if lines else None
        if (last and not last["text"].endswith((".", "!", "?", "。", "！", "？", "।"))
                and start - last["end"] < MAX_PAUSE and end - last["start"] < MAX_LINE_SECONDS):
            last["text"] += " " + text
            last["end"] = end
        else:
            lines.append({"start": start, "end": end, "text": text})
    return lines


# ---------- text to speech ----------

def speak(texts, language):
    """Return one recording (int16 samples) per text. A line that can't be spoken is None."""
    code, voice = LANGUAGES[language]
    clips = asyncio.run(_speak_all(texts, code, voice))
    failed = sum(1 for clip in clips if clip is None)
    if failed:
        print(f"[speech] {failed} of {len(clips)} lines couldn't be spoken")
    if failed > len(clips) * 0.1 or not any(clip is not None and len(clip) for clip in clips):
        raise MediaError("The voice service isn't working right now. Please try again in a few minutes.")
    return clips


async def _speak_all(texts, code, voice):
    limit = asyncio.Semaphore(VOICES_AT_ONCE)
    state = {"microsoft": voice is not None, "failures": 0}

    async def one(text, client):
        # In a thread, so a clip is decoded while the others are still downloading.
        return await asyncio.to_thread(_decode, await record(text, client))

    async def record(text, client):
        async with limit:
            for _ in range(2):
                if not state["microsoft"]:
                    break
                try:
                    return await asyncio.wait_for(_microsoft(text, voice), 30)
                except Exception as e:      # edge-tts raises many kinds, and Google can still do the line
                    print(f"[speech] Microsoft voice failed: {type(e).__name__}: {e}")
                    state["failures"] += 1
                    if state["failures"] >= 5:
                        state["microsoft"] = False
            try:
                return await _google(text, code, client)
            except httpx.HTTPError as e:
                print(f"[speech] Google voice failed: {type(e).__name__}")
                return None

    async with httpx.AsyncClient(timeout=20) as client:
        return await asyncio.gather(*(one(text, client) for text in texts))


async def _microsoft(text, voice):
    return b"".join([part["data"] async for part in edge_tts.Communicate(text, voice).stream()
                     if part["type"] == "audio"])


async def _google(text, code, client):
    """Google only speaks 200 characters at a time."""
    parts, sound = [""], b""
    for word in text.split():
        if len(parts[-1]) + len(word) > 180:
            parts.append("")
        parts[-1] += word[:180] + " "
    for part in parts:
        response = await client.get("https://translate.google.com/translate_tts",
                                    params={"ie": "UTF-8", "client": "tw-ob", "tl": code, "q": part.strip()})
        response.raise_for_status()
        sound += response.content
    return sound


def _ffmpeg_samples(args, data):
    out = run(["ffmpeg", "-v", "error", *args, "-ac", "1", "-ar", str(SPEAK_RATE), "-f", "s16le", "-"], 120, data)
    return np.frombuffer(out.stdout, np.int16)


def _decode(sound):
    """Turn an MP3 into samples, without the silence at both ends. Some voices say nothing for lines like "Oh!"."""
    if sound is None:
        return None
    samples = _ffmpeg_samples(["-i", "-"], sound)
    loud = np.flatnonzero(np.abs(samples.astype(np.int32)) > 300)
    return samples[loud[0]:loud[-1] + 1] if len(loud) else samples[:0]


def build_voice(lines, clips, duration, path):
    """Put every clip where its line starts, and save one track as long as the video.

    A translation that's longer than the original is sped up a little. If that isn't
    enough it runs over, and the next lines catch up in the pauses.
    """
    track = np.zeros(int(duration * SPEAK_RATE), np.int16)
    free_from = 0       # the first sample nothing is speaking over
    for i, clip in enumerate(clips):
        if clip is None or not len(clip):
            continue
        start = max(int(lines[i]["start"] * SPEAK_RATE), free_from)
        limit = int(lines[i + 1]["start"] * SPEAK_RATE) if i + 1 < len(lines) else len(track)
        speedup = min(len(clip) / max(limit - start, 1), MAX_SPEEDUP)
        if speedup > 1.02:
            clip = _ffmpeg_samples(["-f", "s16le", "-ar", str(SPEAK_RATE), "-ac", "1", "-i", "-",
                                    "-af", f"atempo={speedup:.3f}"], clip.tobytes())
        clip = clip[:max(len(track) - start, 0)]
        track[start:start + len(clip)] = clip
        free_from = start + len(clip)
    with wave.open(path, "wb") as file:
        file.setnchannels(1)
        file.setsampwidth(2)
        file.setframerate(SPEAK_RATE)
        file.writeframes(track.tobytes())
