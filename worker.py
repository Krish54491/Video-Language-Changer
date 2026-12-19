"""Translates one video, then exits. jobs.py starts one of these for every video.

Being a separate process is what keeps the server cheap and steady: the speech
model's memory is given back when the video is done, and a crash or running out
of memory only loses this video.

Reads the job as JSON from stdin, and writes one JSON message per line to stdout.
"""
import json
import os
import sys
import time
import traceback

messages = sys.stdout
sys.stdout = sys.stderr     # so a library's print can't end up in the messages


def send(**message):
    print(json.dumps(message), file=messages, flush=True)


import media
import speech
import translate
import youtube
from languages import is_spoken_in


def work(job):
    folder, language = job["folder"], job["language"]
    lines = None
    source = job.get("source")
    started = time.monotonic()

    def stage(text):
        print(f"[worker] {time.monotonic() - started:.1f}s {text}", flush=True)
        send(stage=text)

    if job.get("video_id"):
        stage("Downloading the video from YouTube")
        source = youtube.download(job["video_id"], folder, job["max_duration"], job["max_size"])
        if source is None:
            stage("Listening to the video on YouTube")
            lines, texts = youtube.listen(job["video_id"], language)
            # Whoever speaks last may need a little longer than the original did.
            duration, services = lines[-1]["end"] + 5, ["Gemini"]
    if source:
        info = media.probe(source)
        duration = info["duration"]
        send(info=info)
        stage("Listening to the speech")
        lines, heard = speech.transcribe(source, job["accurate"])
        if is_spoken_in(language, heard):
            raise media.MediaError(f"This video is already in {language}. Pick a different language.")
        stage("Translating")
        texts, services = translate.translate([line["text"] for line in lines], language)

    stage(f"Recording the {language} voice")
    clips = speech.speak(texts, language)
    stage("Putting the new voice on the video" if source else "Saving the audio")
    voice = os.path.join(folder, "voice.wav")
    speech.build_voice(lines, clips, duration, voice)
    video = media.save_outputs(folder, voice, source)
    os.remove(voice)
    print(f"[worker] {time.monotonic() - started:.1f}s done")
    send(result={"transcript": "\n".join(line["text"] for line in lines), "translated": "\n".join(texts),
                 "language": language, "video": video, "translated_by": ", ".join(services)})


if __name__ == "__main__":
    try:
        work(json.load(sys.stdin))
    except (media.MediaError, translate.TranslationError) as e:
        send(error=str(e))
    except Exception:
        traceback.print_exc()
        send(error="Something went wrong on our side while translating this video. Please try again.")
