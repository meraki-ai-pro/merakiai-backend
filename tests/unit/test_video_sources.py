"""Lecture videos: transcript -> timed sections -> the chunker, and watch links."""

import asyncio
from types import SimpleNamespace

from app.ai.ingestion.math_parser import HEADING, PARAGRAPH
from app.ai.ingestion.structured_chunker import build_chunks
from app.ai.ingestion.video import caption_words, clock, transcribe, transcript_blocks, watch_url, youtube_video_id
from app.core.celery_app import celery_app
from app.api.v1.render import _lecture_title


def _words(n: int, step: float = 1.0):
    out = []
    for i in range(n):
        text = f"word{i}." if i % 12 == 11 else f"word{i}"
        out.append({"text": text, "start": i * step, "end": i * step + 0.8, "type": "word"})
        out.append({"text": " ", "start": i * step + 0.8, "end": i * step + 1, "type": "spacing"})
    return out


def test_clock():
    assert clock(0) == "0:00"
    assert clock(725) == "12:05"
    assert clock(3725) == "1:02:05"


def test_sections_are_two_minutes_and_titled_with_their_span():
    blocks = transcript_blocks(_words(300))  # five minutes of speech
    headings = [b["text"] for b in blocks if b["type"] == HEADING]
    assert headings == ["Video 0:00 – 1:59", "Video 2:00 – 3:59", "Video 4:00 – 4:59"]
    paragraphs = [b for b in blocks if b["type"] == PARAGRAPH]
    assert len(paragraphs) > len(headings)  # sections are split into paragraphs
    assert sum(len(b["text"].split()) for b in paragraphs) == 300  # every word kept once


def test_spacing_and_audio_events_are_dropped():
    words = [{"text": "(laughs)", "start": 0, "end": 1, "type": "audio_event"}, *_words(3)]
    text = " ".join(b["text"] for b in transcript_blocks(words) if b["type"] == PARAGRAPH)
    assert "laughs" not in text and text.startswith("word0")


def test_the_chunker_carries_the_time_span_as_the_section_title():
    chunks = build_chunks(transcript_blocks(_words(300)), document_id="d", source_filename="lecture.mp4", mode="learn")
    assert chunks and all(c["section_title"].startswith("Video ") for c in chunks)


def test_watch_links():
    assert watch_url("https://www.youtube.com/watch?v=abcdefghijk&t=10s", 125) == "https://www.youtube.com/watch?v=abcdefghijk&t=125s"
    assert watch_url("https://youtu.be/abcdefghijk", 5) == "https://www.youtube.com/watch?v=abcdefghijk&t=5s"
    assert watch_url("https://x.supabase.co/storage/v1/object/sign/v.mp4?token=t", 60).endswith("token=t#t=60")


def test_youtube_recognizes_video_links_but_not_playlists_or_lookalike_hosts():
    for url in (
        "https://youtu.be/abcdefghijk?si=value",
        "https://m.youtube.com/shorts/abcdefghijk",
        "https://www.youtube.com/live/abcdefghijk",
        "https://www.youtube-nocookie.com/embed/abcdefghijk",
    ):
        assert youtube_video_id(url) == "abcdefghijk"
    for url in (
        "https://www.youtube.com/playlist?v=abcdefghijk",
        "https://www.youtube.com.example/watch?v=abcdefghijk",
        "https://www.youtube.com:8080/watch?v=abcdefghijk",
        "https://example@www.youtube.com/watch?v=abcdefghijk",
    ):
        assert youtube_video_id(url) is None


def test_caption_formats_preserve_times_for_video_citations():
    assert caption_words("1\r\n00:00:04,100 --> 00:00:07,200\r\nA <i>limit</i>.") == [
        {"text": "A limit.", "start": 4.1, "end": 7.2},
    ]
    blocks = transcript_blocks(caption_words(
        "WEBVTT\n\nNOTE ignore me\n\ncue\n02:00.000 --> 02:04.000 align:start\nA &lt; B."
    ))
    assert [(block["type"], block["text"]) for block in blocks] == [
        (HEADING, "Video 2:00 – 2:04"),
        (PARAGRAPH, "A < B."),
    ]


def test_lecture_title_never_exposes_a_hosted_url():
    assert _lecture_title({"title": "Limits lecture"}) == "Limits lecture"
    assert _lecture_title({"title": "https://youtube.com/watch?v=abc", "topic": "Limits"}) == "Limits"
    assert _lecture_title({"source_filename": "https://youtu.be/abc"}) == "Lecture video"


def test_video_ingestion_is_routed_to_the_dedicated_worker():
    route = celery_app.conf.task_routes["app.ai.tasks.process_video_ingestion_task"]
    assert route["queue"] == "ingestion_tasks"


def test_transcribe_uses_source_url_for_signed_uploads(monkeypatch):
    captured = {}

    class SpeechToText:
        def convert(self, **kwargs):
            captured.update(kwargs)
            return SimpleNamespace(words=[SimpleNamespace(model_dump=lambda: {"text": "hello"})])

    client = SimpleNamespace(speech_to_text=SpeechToText())
    monkeypatch.setattr("app.media.tts_service._get_eleven", lambda: client)

    words = asyncio.run(transcribe(file_url="https://storage.example/video.mp4?token=one"))

    assert words == [{"text": "hello"}]
    assert captured["source_url"].startswith("https://storage.example/")
    assert "cloud_storage_url" not in captured
    assert captured["model_id"] == "scribe_v2"


def test_transcribe_rejects_an_empty_transcript(monkeypatch):
    client = SimpleNamespace(
        speech_to_text=SimpleNamespace(convert=lambda **_kwargs: SimpleNamespace(words=[]))
    )
    monkeypatch.setattr("app.media.tts_service._get_eleven", lambda: client)

    try:
        asyncio.run(transcribe(link="https://youtube.com/watch?v=abc"))
    except RuntimeError as exc:
        assert "no spoken words" in str(exc)
    else:
        raise AssertionError("empty transcripts must fail instead of leaving unusable documents")
