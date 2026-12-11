import json

import httpx
import pytest

from app.core.pinecone import PineconeIndex


def test_vector_writes_include_the_namespace_and_correct_payload():
    requests = []

    def respond(request):
        requests.append((request.url.path, json.loads(request.content)))
        return httpx.Response(200, json={})

    with httpx.Client(transport=httpx.MockTransport(respond)) as client:
        index = PineconeIndex(client, "example.pinecone.io")
        index.upsert(vectors=[("v1", [0.1], {"mode": "review"})], namespace="course-review")
        index.delete(ids=["v1"], namespace="course-review")
        index.delete(delete_all=True, namespace="course-review")
        index.delete(ids=[], namespace="course-review")

    assert requests == [
        ("/vectors/upsert", {
            "namespace": "course-review",
            "vectors": [{"id": "v1", "values": [0.1], "metadata": {"mode": "review"}}],
        }),
        ("/vectors/delete", {"namespace": "course-review", "ids": ["v1"]}),
        ("/vectors/delete", {"namespace": "course-review", "deleteAll": True}),
    ]


def test_query_sends_the_document_visibility_filter():
    document_filter = {"document_id": {"$in": ["published"]}}

    def respond(request):
        assert request.url.path == "/query"
        assert json.loads(request.content) == {
            "vector": [0.1], "topK": 3, "includeMetadata": True,
            "namespace": "course-learn", "filter": document_filter,
        }
        return httpx.Response(200, json={"matches": [{"id": "v1"}]})

    with httpx.Client(transport=httpx.MockTransport(respond)) as client:
        index = PineconeIndex(client, "example.pinecone.io")
        assert index.query(
            vector=[0.1], top_k=3, include_metadata=True,
            namespace="course-learn", filter=document_filter,
        ) == {"matches": [{"id": "v1"}]}


def test_vector_write_failure_propagates():
    transport = httpx.MockTransport(lambda request: httpx.Response(503))
    with httpx.Client(transport=transport) as client:
        index = PineconeIndex(client, "example.pinecone.io")
        with pytest.raises(httpx.HTTPStatusError):
            index.upsert(vectors=[("v1", [0.1], {})], namespace="course-learn")
