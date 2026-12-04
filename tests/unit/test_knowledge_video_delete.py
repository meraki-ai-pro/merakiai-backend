"""Deleting a lecture video removes it for real; a live link cannot be added twice."""

import asyncio
from io import BytesIO

import pytest
from fastapi import HTTPException, UploadFile

from app.api.v1.lecturer import knowledge
from app.api.v1 import render
from app.ai.ingestion import service


class Table:
    def __init__(self, db, name):
        self.db, self.name, self.filters, self.op, self.payload = db, name, [], "select", None

    def select(self, *_):
        return self

    def update(self, payload):
        self.op, self.payload = "update", payload
        return self

    def delete(self):
        self.op = "delete"
        return self

    def eq(self, col, val):
        self.filters.append((col, val))
        return self

    def is_(self, col, val):
        assert val == "null"
        return self.eq(col, None)

    def order(self, *_args, **_kwargs):
        return self

    def or_(self, _conditions):
        return self

    def execute(self):
        rows = [r for r in self.db.tables.setdefault(self.name, []) if all(r.get(c) == v for c, v in self.filters)]
        if self.op == "update":
            for r in rows:
                r.update(self.payload)
        elif self.op == "delete":
            self.db.tables[self.name] = [r for r in self.db.tables[self.name] if r not in rows]
        return type("R", (), {"data": rows})()


class Bucket:
    def __init__(self, db):
        self.db = db

    def remove(self, paths):
        self.db.removed.extend(paths)


class DB:
    def __init__(self, **tables):
        self.tables, self.removed = tables, []
        self.storage = type("S", (), {"from_": lambda _s, _b: Bucket(self)})()

    def table(self, name):
        return Table(self, name)


@pytest.fixture
def env(monkeypatch):
    purged = []
    monkeypatch.setattr(knowledge, "assert_course_owner", lambda *_: None)
    monkeypatch.setattr(knowledge, "invalidate_visibility", lambda *_: None)
    monkeypatch.setattr(knowledge.audit, "record", lambda **_: None)
    monkeypatch.setattr("app.ai.ingestion.pinecone.delete_vectors", lambda ids, ns: purged.append((ns, sorted(ids))))

    def install(db):
        monkeypatch.setattr(knowledge, "get_supabase", lambda: db)
        return db

    return install, purged


LINK = "https://www.youtube.com/watch?v=abcdefghijk"


def test_deleting_a_youtube_link_clears_it_and_purges_its_vectors(env):
    install, purged = env
    db = install(DB(
        documents=[{"id": "d1", "course_id": "c1", "title": "Limits", "is_published": True, "media_url": LINK}],
        document_chunks=[{"document_id": "d1", "pinecone_id": "v1", "pinecone_namespace": "ns"},
                         {"document_id": "d1", "pinecone_id": "v2", "pinecone_namespace": "ns"}],
    ))
    knowledge.delete_knowledge("c1", "d1", None, {"id": "u"})
    doc = db.tables["documents"][0]
    assert doc["media_url"] is None and doc["is_published"] is False and doc["deleted_at"]
    assert purged == [("ns", ["v1", "v2"])]
    assert db.tables["document_chunks"] == []
    assert db.removed == []  # nothing in storage for a link


def test_deleting_an_uploaded_video_removes_the_file(env):
    install, _ = env
    db = install(DB(documents=[{"id": "d2", "course_id": "c1", "title": "Lecture", "is_published": True,
                                "source_filename": "week1.mp4", "storage_path": "c1/d2/week1.mp4"}],
                    document_chunks=[]))
    knowledge.delete_knowledge("c1", "d2", None, {"id": "u"})
    assert db.removed == ["c1/d2/week1.mp4"]


def test_deleting_a_pdf_stays_a_soft_delete(env):
    install, purged = env
    db = install(DB(documents=[{"id": "d3", "course_id": "c1", "title": "Notes", "is_published": True,
                                "source_filename": "notes.pdf", "storage_path": "c1/d3/notes.pdf"}],
                    document_chunks=[{"document_id": "d3", "pinecone_id": "v9", "pinecone_namespace": "ns"}]))
    knowledge.delete_knowledge("c1", "d3", None, {"id": "u"})
    assert purged == [] and len(db.tables["document_chunks"]) == 1 and db.removed == []


def test_a_live_link_cannot_be_added_twice(env):
    install, _ = env
    install(DB(documents=[{"id": "d1", "course_id": "c1", "media_url": LINK, "deleted_at": None}]))
    with pytest.raises(HTTPException) as e:
        knowledge.add_video("c1", knowledge.VideoAdd(link=LINK), None, {"id": "u"})
    assert e.value.status_code == 409


def test_youtube_link_is_a_playable_draft_without_queueing_transcription(env, monkeypatch):
    install, _ = env
    install(DB())
    calls = []
    monkeypatch.setattr(knowledge, "register_document", lambda *a, **kw: calls.append(kw) or {"id": "draft"})
    monkeypatch.setattr(knowledge, "_queue_video", lambda *_: pytest.fail("YouTube playback must not wait on transcription"))
    response = knowledge.add_video("c1", knowledge.VideoAdd(link=LINK), None, {"id": "u"})
    assert response == {"document_id": "draft", "status": "ready"}
    assert calls[0]["initial_status"] == "ready"
    assert calls[0]["is_published"] is False
    assert calls[0]["extra"] == {"media_url": LINK}


def test_caption_upload_claims_the_document_once(env, monkeypatch):
    install, _ = env
    db = install(DB(documents=[{
        "id": "d1", "course_id": "c1", "media_url": LINK, "status": "ready", "total_chunks": 0,
    }]))
    queued = []
    monkeypatch.setattr(knowledge, "_queue_video", lambda doc, captions=None: queued.append((doc["id"], captions)))
    captions = "WEBVTT\n\n00:01.000 --> 00:02.000\nAn example."
    upload = UploadFile(BytesIO(captions.encode()), filename="sample.vtt")
    assert knowledge.add_video_captions("c1", "d1", upload, {"id": "u"})["status"] == "processing"
    assert queued == [("d1", captions)]
    assert db.tables["documents"][0]["media_url"] == LINK
    with pytest.raises(HTTPException) as error:
        knowledge.add_video_captions("c1", "d1", upload, {"id": "u"})
    assert error.value.status_code == 409


def test_removed_video_is_hidden_from_the_instructor_list(env):
    install, _ = env
    install(DB(documents=[
        {"id": "d1", "course_id": "c1", "media_url": LINK, "deleted_at": None},
        {"id": "deleted", "course_id": "c1", "deleted_at": "2026-12-04T00:00:00Z"},
    ]))
    assert [doc["id"] for doc in knowledge.list_knowledge("c1", {"id": "u"})["documents"]] == ["d1"]


def test_library_keeps_published_youtube_playable_without_transcript(env, monkeypatch):
    install, _ = env
    db = install(DB(documents=[
        {"id": "public", "course_id": "c1", "is_published": True, "status": "failed", "media_url": LINK},
        {"id": "draft", "course_id": "c1", "is_published": False, "status": "ready", "media_url": LINK},
        {"id": "direct", "course_id": "c1", "is_published": True, "status": "failed", "media_url": "https://example.org/video.mp4"},
        {"id": "deleted", "course_id": "c1", "is_published": True, "status": "ready", "media_url": LINK, "deleted_at": "past"},
    ]))
    monkeypatch.setattr(render, "get_supabase", lambda: db)
    monkeypatch.setattr(render, "require_enrolment", lambda *_: None)
    monkeypatch.setattr(render, "video_library", lambda *_: [])
    assert render.get_video_library("c1", {"id": "u"})["lectures"] == [
        {"document_id": "public", "title": "Lecture video"},
    ]


def test_worker_indexes_uploaded_captions_without_contacting_elevenlabs(env, monkeypatch):
    install, _ = env
    db = install(DB(documents=[{"id": "d1", "course_id": "c1", "media_url": LINK, "total_chunks": 0}]))
    monkeypatch.setattr(service, "get_supabase", lambda: db)

    async def unexpected_provider_call(**_kwargs):
        pytest.fail("Caption imports must not call ElevenLabs")

    async def index(_db, blocks, *_args):
        assert [block["text"] for block in blocks] == ["Video 0:01 – 0:02", "An example."]
        return True

    monkeypatch.setattr("app.ai.ingestion.video.transcribe", unexpected_provider_call)
    monkeypatch.setattr(service, "_index_blocks", index)
    result = asyncio.run(service.process_video_background(
        "d1", "Lecture", "c1", "learn", "basic", "WEBVTT\n\n00:01.000 --> 00:02.000\nAn example.",
    ))
    assert result == "ready"
