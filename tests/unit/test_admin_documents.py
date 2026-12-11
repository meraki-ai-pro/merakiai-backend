from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from fastapi import HTTPException

from app.api.v1.admin import documents


def test_admin_document_pagination_counts_only_active_files(monkeypatch):
    table = Mock()
    active = table.select.return_value.is_.return_value
    active.eq.return_value.order.return_value.range.return_value.execute.return_value = SimpleNamespace(
        data=[{"id": "active"}], count=1
    )
    monkeypatch.setattr(documents, "get_supabase", lambda: SimpleNamespace(table=lambda _: table))

    result = documents.list_documents(page=1, page_size=20, course_id="course")

    table.select.return_value.is_.assert_called_once_with("deleted_at", "null")
    active.eq.assert_called_once_with("course_id", "course")
    assert result == {"documents": [{"id": "active"}], "total": 1, "page": 1, "page_size": 20}


def test_admin_cannot_open_or_edit_a_soft_deleted_document(monkeypatch):
    table = Mock()
    view = table.select.return_value.eq.return_value.is_
    edit = table.update.return_value.eq.return_value.is_
    view.return_value.maybe_single.return_value.execute.return_value = None
    edit.return_value.execute.return_value = SimpleNamespace(data=[])
    monkeypatch.setattr(documents, "get_supabase", lambda: SimpleNamespace(table=lambda _: table))

    with pytest.raises(HTTPException) as read_error:
        documents.get_document("removed")
    with pytest.raises(HTTPException) as edit_error:
        documents.update_document("removed", documents.DocumentUpdatePayload(title="New title"))

    assert read_error.value.status_code == edit_error.value.status_code == 404
    view.assert_called_once_with("deleted_at", "null")
    edit.assert_called_once_with("deleted_at", "null")
