import os
import sys
import wave

import httpx
import numpy as np
import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
pytest.importorskip("edge_tts")
import speech
import translate
import youtube
from languages import is_spoken_in
from media import MediaError

RATE = speech.SPEAK_RATE


def test_sentences_are_joined_but_pauses_are_kept():
    lines = speech.join_lines([(0, 1, " I made"), (1.1, 2, "the backend."), (2, 3, "And"), (5, 6, "tests"), (6, 7, "...")])
    assert [line["text"] for line in lines] == ["I made the backend.", "And", "tests"]
    assert (lines[0]["start"], lines[0]["end"]) == (0, 2)


def test_lines_start_on_time_and_long_ones_are_sped_up(tmp_path):
    lines = [{"start": 1.0}, {"start": 3.0}]
    tone = (np.sin(np.arange(int(2.6 * RATE)) / 10) * 9000).astype(np.int16)
    speech.build_voice(lines, [tone, tone[:RATE]], 5, str(tmp_path / "v.wav"))
    with wave.open(str(tmp_path / "v.wav")) as file:
        track = np.frombuffer(file.readframes(file.getnframes()), np.int16)
    assert len(track) == 5 * RATE
    assert not track[:RATE].any() and track[RATE:RATE + 500].any()
    assert track[3 * RATE:4 * RATE].any() and not track[int(4.1 * RATE):].any()     # the 2.6s line fit in 2s


def test_a_silent_line_is_fine_but_a_broken_service_is_not(monkeypatch):
    async def spoken(clips):
        return clips
    good, silent = np.ones(5, np.int16), np.zeros(0, np.int16)
    monkeypatch.setattr(speech, "_speak_all", lambda *a: spoken([good, silent]))
    assert len(speech.speak(["a", "b"], "French")) == 2
    monkeypatch.setattr(speech, "_speak_all", lambda *a: spoken([good, None]))
    with pytest.raises(MediaError):
        speech.speak(["a", "b"], "French")


def test_translation_moves_on_when_a_service_fails(monkeypatch):
    monkeypatch.setenv("OPENROUTER_API_KEY", "x")
    monkeypatch.setenv("GEMINI_API_KEY", "x")

    def down(*a):
        raise httpx.ReadTimeout("slow")
    monkeypatch.setattr(translate, "_openrouter", down)
    monkeypatch.setattr(translate, "ask_gemini", lambda *a: ["only one"])
    monkeypatch.setattr(translate, "_google", lambda texts, *a: [t.upper() for t in texts])
    texts = [f"line {i}" for i in range(95)]
    assert translate.translate(texts, "French") == ([t.upper() for t in texts], ["Google Translate"])
    monkeypatch.setattr(translate, "_google", down)
    with pytest.raises(translate.TranslationError):
        translate.translate(texts, "French")


def test_model_replies_are_found_inside_prose():
    assert translate.parse_lines('<think>{"lines": []}</think>Sure!\n```json\n{"lines": ["a", "b"]}\n```') == ["a", "b"]
    with pytest.raises(translate.BadReply):
        translate.parse_lines("no")


def test_groq_failure_falls_back_to_the_local_model(monkeypatch):
    monkeypatch.setenv("GROQ_API_KEY", "x")

    def down(path):
        raise httpx.ConnectError("no")
    monkeypatch.setattr(speech, "_groq", down)
    monkeypatch.setattr(speech, "_whisper", lambda *a: ([(0, 1, "Hello.")], "en"))
    assert speech.transcribe("x", False)[1] == "en"


def test_gemini_listens_when_youtube_blocks_the_download(monkeypatch):
    monkeypatch.setenv("GEMINI_API_KEY", "x")
    monkeypatch.setattr(translate, "ask_gemini", lambda *a: [
        {"start": "1:02:03", "end": "1:02:05", "text": "b", "translation": "B"},
        {"start": "00:01.5", "end": "00:03", "text": "a", "translation": "A"}])
    lines, texts = youtube.listen("jNQXAC9IVRw", "French")
    assert texts == ["A", "B"] and [line["start"] for line in lines] == [1.5, 3723]


def test_already_in_that_language():
    assert is_spoken_in("Chinese (Simplified)", "zh") and is_spoken_in("Hebrew", "he")
    assert is_spoken_in("French", "French") and not is_spoken_in("French", "en")
