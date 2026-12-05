"""Milvus stores candidate IDs and scope metadata for the Mongo fact plane."""
from __future__ import annotations

import asyncio
import json
import threading
import time
from pathlib import Path
from typing import Any

from app.retrieval.vector_store import VectorStore

_SCOPE_BATCH_SIZE = 256
_MAX_SEARCH_LIMIT = 16_384
_SCOPE_FIELDS = ("doc_id", "dept_id", "chunk_index")
_LOCAL_CLIENTS: dict[str, int] = {}
_LOCAL_CLIENTS_LOCK = threading.Lock()


class MilvusVectorStore(VectorStore):
    def __init__(
        self, uri: str, collection: str, dim: int, timeout: float, *, token: str = "",
    ) -> None:
        if not uri:
            raise ValueError("MILVUS_URI is required when VECTOR_BACKEND=milvus")
        self.is_local = "://" not in uri and Path(uri).suffix == ".db"
        self._uri = str(Path(uri).resolve()) if self.is_local else uri
        self._collection = collection
        self._dim = dim
        self._timeout = timeout
        self._token = token
        self._client = None
        self._connection_lock = threading.Lock()
        try:
            from pymilvus import DataType, MilvusClient
            from pymilvus.client.types import LoadState
        except ImportError:
            raise RuntimeError("Install the backend milvus extra to use VECTOR_BACKEND=milvus") from None
        self._client_type = MilvusClient
        self._data_type = DataType
        self._loaded_state = LoadState.Loaded
        self._local_manager = None
        if self.is_local:
            try:
                from milvus_lite.server_manager import server_manager_instance
            except ImportError:
                raise RuntimeError("Install the backend milvus-lite extra to use a local .db file") from None
            self._local_manager = server_manager_instance

    @staticmethod
    def _remaining(deadline: float) -> float:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError("Milvus operation timed out")
        return remaining

    def _with_client(self, operation, deadline: float):
        with self._connection_lock:
            if self._client is None:
                self._client = self._connect(deadline)
            client = self._client
        return operation(client, deadline)

    async def _run(self, label: str, operation):
        deadline = time.monotonic() + self._timeout
        try:
            return await asyncio.wait_for(
                asyncio.to_thread(self._with_client, operation, deadline), timeout=self._timeout,
            )
        except (asyncio.TimeoutError, TimeoutError):
            raise RuntimeError(f"Milvus {label} timed out") from None
        except MilvusSchemaError:
            raise
        except Exception as exc:
            raise RuntimeError(f"Milvus {label} failed ({type(exc).__name__})") from None

    def _connect(self, deadline: float):
        client = self._open_client(deadline)
        try:
            if not client.has_collection(self._collection, timeout=self._remaining(deadline)):
                self._create_collection(client, deadline)
            self._check_collection(client, deadline)
            return client
        except BaseException:
            self._close_client(client)
            raise

    def _open_client(self, deadline: float):
        if self._local_manager is None:
            return self._client_type(uri=self._uri, token=self._token, timeout=self._remaining(deadline))
        with _LOCAL_CLIENTS_LOCK:
            try:
                client = self._client_type(uri=self._uri, token=self._token, timeout=self._remaining(deadline))
            except BaseException:
                if self._uri not in _LOCAL_CLIENTS:
                    self._local_manager.release_server(self._uri)
                raise
            _LOCAL_CLIENTS[self._uri] = _LOCAL_CLIENTS.get(self._uri, 0) + 1
            return client

    def _close_client(self, client) -> None:
        try:
            client.close()
        finally:
            if self._local_manager is not None:
                with _LOCAL_CLIENTS_LOCK:
                    _LOCAL_CLIENTS[self._uri] -= 1
                    if _LOCAL_CLIENTS[self._uri] == 0:
                        del _LOCAL_CLIENTS[self._uri]
                        self._local_manager.release_server(self._uri)

    def _create_collection(self, client, deadline: float) -> None:
        data_type = self._data_type
        schema = client.create_schema(auto_id=False, enable_dynamic_field=False)
        schema.add_field("id", data_type.VARCHAR, max_length=512, is_primary=True)
        schema.add_field("vector", data_type.FLOAT_VECTOR, dim=self._dim)
        schema.add_field("doc_id", data_type.VARCHAR, max_length=512)
        schema.add_field("dept_id", data_type.VARCHAR, max_length=512)
        schema.add_field("chunk_index", data_type.INT64)
        indexes = client.prepare_index_params()
        indexes.add_index("vector", index_type="FLAT", metric_type="COSINE")
        try:
            client.create_collection(
                self._collection, schema=schema, index_params=indexes, consistency_level="Strong",
                timeout=self._remaining(deadline),
            )
        except Exception:
            # A second backend can win collection creation. Check the resulting schema below.
            if not client.has_collection(self._collection, timeout=self._remaining(deadline)):
                raise

    def _check_collection(self, client, deadline: float) -> None:
        description = client.describe_collection(self._collection, timeout=self._remaining(deadline))
        fields = {field["name"]: field for field in description["fields"]}
        expected = {
            "id": self._data_type.VARCHAR,
            "vector": self._data_type.FLOAT_VECTOR,
            "doc_id": self._data_type.VARCHAR,
            "dept_id": self._data_type.VARCHAR,
            "chunk_index": self._data_type.INT64,
        }
        if (
            {name: field["type"] for name, field in fields.items()} != expected
            or not fields["id"].get("is_primary") or description.get("auto_id")
            or int(fields["vector"]["params"]["dim"]) != self._dim
        ):
            raise MilvusSchemaError("Milvus collection schema or vector dimension does not match configuration")
        index = client.describe_index(self._collection, "vector", timeout=self._remaining(deadline))
        if index is None:
            # A worker can observe the collection before another process has finished creating the index.
            indexes = client.prepare_index_params()
            indexes.add_index("vector", index_type="FLAT", metric_type="COSINE")
            try:
                client.create_index(self._collection, indexes, timeout=self._remaining(deadline))
            except Exception:
                index = client.describe_index(self._collection, "vector", timeout=self._remaining(deadline))
                if index is None:
                    raise
            else:
                index = client.describe_index(self._collection, "vector", timeout=self._remaining(deadline))
        if not index or index.get("field_name") != "vector" or index.get("metric_type") != "COSINE":
            raise MilvusSchemaError("Milvus collection requires a COSINE index named vector")
        if self._load_state(client, deadline) != self._loaded_state:
            client.load_collection(self._collection, timeout=self._remaining(deadline))

    def _load_state(self, client, deadline: float):
        state = client.get_load_state(self._collection, timeout=self._remaining(deadline))
        return state["state"]

    async def connect(self) -> None:
        await self._run("connect", lambda client, deadline: None)

    async def ping(self) -> None:
        if await self._run("readiness check", self._load_state) != self._loaded_state:
            raise RuntimeError("Milvus collection is not loaded")

    async def close(self) -> None:
        def close_client():
            with self._connection_lock:
                if self._client is not None:
                    client = self._client
                    self._client = None
                    self._close_client(client)

        await asyncio.to_thread(close_client)

    def _validate_vector(self, vector: list[float]) -> None:
        if len(vector) != self._dim:
            raise ValueError(f"Milvus expected vector dimension {self._dim}, received {len(vector)}")

    async def add(self, id_: str, vector: list[float], metadata: dict[str, Any]) -> None:
        await self.add_many([(id_, vector, metadata)])

    async def add_many(self, items: list[tuple[str, list[float], dict[str, Any]]]) -> None:
        if not items:
            return
        rows = []
        for id_, vector, metadata in items:
            self._validate_vector(vector)
            rows.append({"id": id_, "vector": vector, **{field: metadata[field] for field in _SCOPE_FIELDS}})
        await self._run("upsert", lambda client, deadline: client.upsert(
            self._collection, rows, timeout=self._remaining(deadline),
        ))

    async def search(
        self, vector: list[float], top_k: int = 10, dept_id: str | None = None,
        *, doc_ids: set[str] | None = None,
    ) -> list[dict[str, Any]]:
        if top_k <= 0 or doc_ids == set():
            return []
        if top_k > _MAX_SEARCH_LIMIT:
            raise ValueError(f"Milvus top_k cannot exceed {_MAX_SEARCH_LIMIT}")
        self._validate_vector(vector)
        ordered_ids = sorted(doc_ids) if doc_ids is not None else None

        def search_scopes(client, deadline):
            hits: list[dict[str, Any]] = []
            department = f"dept_id == {json.dumps(dept_id, ensure_ascii=False)}" if dept_id else ""
            pages = (
                [None] if ordered_ids is None else
                (ordered_ids[start:start + _SCOPE_BATCH_SIZE] for start in range(0, len(ordered_ids), _SCOPE_BATCH_SIZE))
            )
            for page in pages:
                documents = f"doc_id in {json.dumps(page, ensure_ascii=False)}" if page is not None else ""
                scope = " and ".join(filter(None, (department, documents)))
                result = client.search(
                    self._collection, [vector], limit=top_k, filter=scope,
                    anns_field="vector", search_params={"metric_type": "COSINE"},
                    output_fields=list(_SCOPE_FIELDS), consistency_level="Strong",
                    timeout=self._remaining(deadline),
                )
                hits.extend(
                    {"id": hit["id"], "score": float(hit["distance"]), **hit["entity"]}
                    for hit in result[0]
                )
                hits.sort(key=lambda hit: (-hit["score"], hit["id"]))
                del hits[top_k:]
            return hits

        return await self._run("search", search_scopes)

    async def delete_by_doc(self, doc_id: str) -> None:
        await self._run("delete", lambda client, deadline: client.delete(
            self._collection, filter=f"doc_id == {json.dumps(doc_id, ensure_ascii=False)}",
            timeout=self._remaining(deadline),
        ))

    async def count(self) -> int:
        rows = await self._run("count", lambda client, deadline: client.query(
            self._collection, filter="", output_fields=["count(*)"], consistency_level="Strong",
            timeout=self._remaining(deadline),
        ))
        return int(rows[0]["count(*)"])


class MilvusSchemaError(ValueError):
    pass
