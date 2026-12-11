"""Pinecone REST operations used by retrieval and document ingestion."""

import os
import re
from functools import lru_cache
from typing import Any
from urllib.parse import quote

import httpx


class PineconeIndex:
    def __init__(self, client: httpx.Client, host: str) -> None:
        self._client = client
        self._url = f"https://{host}"

    def _post(self, path: str, **body: Any) -> dict[str, Any]:
        response = self._client.post(f"{self._url}{path}", json=body)
        response.raise_for_status()
        return response.json()

    def query(
        self,
        *,
        vector: list[float],
        top_k: int,
        include_metadata: bool,
        namespace: str,
        filter: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        body: dict[str, Any] = {
            "vector": vector,
            "topK": top_k,
            "includeMetadata": include_metadata,
            "namespace": namespace,
        }
        if filter is not None:
            body["filter"] = filter
        return self._post("/query", **body)

    def upsert(
        self,
        *,
        vectors: list[tuple[str, list[float], dict[str, Any]]],
        namespace: str,
    ) -> None:
        self._post(
            "/vectors/upsert",
            vectors=[
                {"id": vector_id, "values": values, "metadata": metadata}
                for vector_id, values, metadata in vectors
            ],
            namespace=namespace,
        )

    def delete(
        self, *, namespace: str, ids: list[str] | None = None, delete_all: bool = False,
    ) -> None:
        if delete_all:
            if ids is not None:
                raise ValueError("Provide either ids or delete_all")
            self._post("/vectors/delete", namespace=namespace, deleteAll=True)
        elif ids:
            self._post("/vectors/delete", namespace=namespace, ids=ids)

    def describe_index_stats(self) -> dict[str, Any]:
        stats = self._post("/describe_index_stats")
        # Operational scripts also accept the SDK's snake_case namespace counts.
        for summary in stats.get("namespaces", {}).values():
            if "vectorCount" in summary:
                summary["vector_count"] = summary.pop("vectorCount")
        return stats


@lru_cache(maxsize=1)
def get_index() -> PineconeIndex:
    api_key = os.getenv("PINECONE_API_KEY")
    index_name = os.getenv("PINECONE_INDEX") or os.getenv("PINECONE_INDEX_NAME")
    if not api_key or not index_name:
        raise RuntimeError("Set PINECONE_API_KEY and PINECONE_INDEX or PINECONE_INDEX_NAME")

    client = httpx.Client(
        headers={"Api-Key": api_key, "X-Pinecone-Api-Version": "2026-07"},
        timeout=httpx.Timeout(30, connect=5),
        transport=httpx.HTTPTransport(retries=2),
    )
    try:
        response = client.get(f"https://api.pinecone.io/indexes/{quote(index_name, safe='')}")
        response.raise_for_status()
        host = response.json()["host"]
        if not re.fullmatch(r"[a-z0-9.-]+\.pinecone\.io", host):
            raise RuntimeError("Pinecone returned an unexpected index hostname")
    except Exception:
        client.close()
        raise
    return PineconeIndex(client, host)
