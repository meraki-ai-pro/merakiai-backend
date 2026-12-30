"""Structured courses (sql/033): what the tutor teaches from, and whose module it is."""

import asyncio
import uuid

import pytest
from fastapi import HTTPException

from app.ai.rag import retriever, visibility as vis
from app.ai.rag.prompt_builder import build_system_and_user
from app.api.v1 import assessments as exams
from app.core import course_modules

M1, M2, OTHER = (str(uuid.uuid4()) for _ in range(3))


def chunk(cid, score):
    c = retriever.RetrievedChunk(id=cid, text=f"text of {cid}", dense_score=score, score=score)
    return c


@pytest.fixture
def course(monkeypatch):
    """Two modules' notes and one course-wide file; ``scores`` maps file → match."""
    rows = [
        {"id": "limits", "module_id": M1, "status": "ready", "is_published": True, "target_modes": ["learn", "review"]},
        {"id": "integrals", "module_id": M2, "status": "ready", "is_published": True, "target_modes": ["learn", "review"]},
        {"id": "draft", "module_id": M1, "status": "ready", "is_published": False, "target_modes": ["learn"]},
        {"id": "syllabus", "module_id": None, "status": "ready", "is_published": True, "target_modes": ["learn"]},
    ]

    class Q:
        def __getattr__(self, _): return lambda *a, **k: self
        def execute(self): return type("R", (), {"data": rows})()

    scores = {"limits": 0.5, "integrals": 0.55, "syllabus": 0.2}

    async def query(_e, namespace, _m, _k, ids=None):
        return [chunk(d, scores[d]) for d in ids] if namespace.endswith("v2") else []

    async def embed(_): return [0.0]
    async def no_rerank(_q, chunks, k): return chunks[:k]

    monkeypatch.setattr(vis, "get_supabase", lambda: Q())
    monkeypatch.setattr(vis, "_current_generation", lambda _: "0")
    vis._cache.clear()
    monkeypatch.setattr(retriever, "_query_namespace", query)
    monkeypatch.setattr(retriever, "embed_query", embed)
    monkeypatch.setattr(retriever, "_maybe_rerank", no_rerank)
    yield scores
    vis._cache.clear()


def found(mode, module_id):
    return {c.id for c in asyncio.run(retriever.retrieve("q", mode, "c", module_id=module_id))}


class TestWhatTheTutorTeachesFrom:
    def test_the_chosen_module_wins_a_close_match(self, course):
        assert found("learn", M1) == {"limits"}

    def test_a_question_about_another_module_is_still_answered(self, course):
        course["integrals"] = 0.8
        assert "integrals" in found("learn", M1)

    def test_review_never_leaves_the_module(self, course):
        course["integrals"] = 0.9
        assert found("review", M1) == {"limits"}

    def test_a_module_with_no_files_falls_back_to_the_course(self, course):
        assert found("learn", OTHER) == {"limits", "integrals", "syllabus"}

    def test_no_module_means_the_whole_course_without_drafts(self, course):
        assert found("learn", None) == {"limits", "integrals", "syllabus"}

    def test_the_tutor_is_told_which_module(self):
        _, user = build_system_and_user("teach me this", [], "learn", module_title="Limits")
        assert "CURRENT MODULE: Limits" in user
        assert "CURRENT MODULE" not in build_system_and_user("teach me this", [], "learn")[1]


class TestWhoseModule:
    def test_another_courses_module_is_refused(self, monkeypatch):
        monkeypatch.setattr(course_modules, "list_modules", lambda _: [{"id": M1, "title": "A", "position": 1}])
        course_modules.require_module("c", M1)
        with pytest.raises(HTTPException) as exc:
            course_modules.require_module("c", OTHER)
        assert exc.value.status_code == 400

    def test_an_assessment_cannot_be_put_in_one(self, monkeypatch):
        monkeypatch.setattr(course_modules, "list_modules", lambda _: [])
        monkeypatch.setattr(exams, "assert_course_owner", lambda *_: None)
        with pytest.raises(HTTPException) as exc:
            exams.create_assessment(
                exams.AssessmentCreate(course_id="c", kind="quiz", title="Q", module_id=OTHER), None, {"id": "t"})
        assert exc.value.status_code == 400

    def test_new_modules_follow_the_existing_ones(self, monkeypatch):
        saved = []
        monkeypatch.setattr(course_modules, "list_modules",
                            lambda _: [{"id": M1, "title": "Limits", "position": 4}])

        class Table:
            def insert(self, rows): saved.extend(rows); return self
            def execute(self): return None
        monkeypatch.setattr(course_modules, "get_supabase", lambda: type("S", (), {"table": lambda *_: Table()})())
        course_modules.add_modules("c", 2)
        assert [(r["title"], r["position"]) for r in saved] == [("Module 2", 5), ("Module 3", 6)]
        with pytest.raises(HTTPException):
            course_modules.add_modules("c", 60)
