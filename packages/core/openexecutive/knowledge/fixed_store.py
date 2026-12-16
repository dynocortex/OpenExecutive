"""A fixed set of documents for one eval turn to retrieve (``evals.runner``).

A chat scenario may list ``knowledge_docs``: company documents, or files from
a synced Google Drive folder, that the turn's retrieval finds as if they had
been indexed. ``FixedStore`` answers ``retrieve()``'s queries from them: the
company collection and every synced or research collection hold the
scenario's documents and nothing else, so the install's own company
documents never reach an eval; the shipped knowledge (and the failure cases)
still come from the install's store, as for every other scenario.

``retriever.store_override`` carries it for the turn (a ContextVar, since
scenarios run side by side on one Executive): every ``retrieve()`` called
without a store of its own (a specialist's, ``search_knowledge``'s) reads it,
and the runner gives the Executive's own turn the block the chat route would
(``retrieve(standing=True)``). Nothing is written to any store.

Every document is returned for every query on its collection, at distance 0
and in the order listed: a scenario tests what the turn does with a document
it retrieved, not whether retrieval would rank it. A domain filter still
applies, as Chroma's would. The labels and the trust each source gets are
``retrieve()``'s own: a Drive file is quoted under the synced, unreviewed
heading, a company document under "From your company documents".
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

from openexecutive.knowledge.loader import GENERAL_DOMAIN
from openexecutive.knowledge.store import ChromaDBStore, KnowledgeStore

SOURCE_COMPANY = "company"
SOURCE_DRIVE = "drive"
SOURCES = (SOURCE_COMPANY, SOURCE_DRIVE)

MAX_DOCS = 5
MAX_TEXT_CHARS = 6000
MAX_FILENAME_CHARS = 120
_DOMAIN_RE = re.compile(r"[a-z][a-z_]{0,39}")
_KEYS = frozenset({"source", "filename", "text", "domain"})

_COLLECTIONS = {
    SOURCE_COMPANY: ChromaDBStore.COMPANY_COLLECTION,
    SOURCE_DRIVE: ChromaDBStore.DRIVE_COLLECTION,
}
# Answered from the fixed documents only (empty unless one is listed there).
# Any other collection, the shipped knowledge and the failure cases, is the
# install's.
FIXED_COLLECTIONS = frozenset(
    {
        ChromaDBStore.COMPANY_COLLECTION,
        ChromaDBStore.NOTION_COLLECTION,
        ChromaDBStore.DRIVE_COLLECTION,
        ChromaDBStore.ONEDRIVE_COLLECTION,
        ChromaDBStore.CONFLUENCE_COLLECTION,
        ChromaDBStore.RESEARCH_COLLECTION,
        ChromaDBStore.ATTACHMENT_COLLECTION,
    }
)


@dataclass(frozen=True)
class FixedDoc:
    source: str
    filename: str
    text: str
    domain: str = GENERAL_DOMAIN


def parse_docs(raw: Any) -> tuple[FixedDoc, ...]:
    """A scenario's ``knowledge_docs``, checked. Raises ``ValueError``."""
    if not isinstance(raw, list) or not raw:
        raise ValueError("a non-empty list of documents")
    if len(raw) > MAX_DOCS:
        raise ValueError(f"at most {MAX_DOCS} documents")
    docs: list[FixedDoc] = []
    for n, item in enumerate(raw, start=1):
        if not isinstance(item, dict):
            raise ValueError(f"document {n}: a mapping")
        unknown = set(item) - _KEYS
        if unknown:
            raise ValueError(f"document {n}: unknown keys {sorted(unknown)}")
        source, filename, text = item.get("source"), item.get("filename"), item.get("text")
        domain = item.get("domain", GENERAL_DOMAIN)
        if source not in SOURCES:
            raise ValueError(f"document {n}: `source` is one of {', '.join(SOURCES)}")
        if (
            not isinstance(filename, str)
            or not filename.strip()
            or len(filename) > MAX_FILENAME_CHARS
            or any(c in filename for c in "\r\n")
        ):
            raise ValueError(f"document {n}: `filename`, one line of up to {MAX_FILENAME_CHARS} characters")
        if not isinstance(text, str) or not text.strip() or len(text) > MAX_TEXT_CHARS:
            raise ValueError(f"document {n}: `text`, up to {MAX_TEXT_CHARS} characters")
        if not isinstance(domain, str) or not _DOMAIN_RE.fullmatch(domain):
            raise ValueError(f"document {n}: `domain`, a lowercase domain name")
        docs.append(FixedDoc(source=source, filename=filename.strip(), text=text.strip(), domain=domain))
    return tuple(docs)


def _metadata(doc: FixedDoc, n: int, synced_at: str) -> dict[str, Any]:
    meta: dict[str, Any] = {"filename": doc.filename, "domain": doc.domain}
    if doc.source == SOURCE_DRIVE:
        # What drive_sync writes and the retriever's label reads.
        meta.update({"name": doc.filename, "drive_file_id": f"evaldoc{n}", "synced_at": synced_at})
    return meta


class FixedStore(KnowledgeStore):
    """``docs`` for the fixed collections; ``fallback`` (the install's
    store, opened on first use) for the rest. Read only."""

    def __init__(self, docs: tuple[FixedDoc, ...], fallback: KnowledgeStore | None = None) -> None:
        self.docs = docs
        self._fallback = fallback
        synced_at = datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")
        self._rows: dict[str, list[dict[str, Any]]] = {}
        for n, doc in enumerate(docs, start=1):
            self._rows.setdefault(_COLLECTIONS[doc.source], []).append(
                {"text": doc.text, "metadata": _metadata(doc, n, synced_at), "distance": 0.0}
            )

    def _install(self) -> KnowledgeStore:
        if self._fallback is None:
            from openexecutive.config import get_settings

            self._fallback = ChromaDBStore(persist_directory=get_settings().vector_store_path)
        return self._fallback

    def query(
        self,
        query_text: str,
        collection: str,
        domain_filter: list[str] | None = None,
        n_results: int = 5,
        where: dict[str, Any] | None = None,
    ) -> list[dict[str, Any]]:
        if collection not in FIXED_COLLECTIONS:
            if where:
                return self._install().query(query_text, collection, domain_filter, n_results, where=where)
            return self._install().query(query_text, collection, domain_filter, n_results)
        rows = self._rows.get(collection, [])
        if domain_filter:
            rows = [r for r in rows if r["metadata"]["domain"] in domain_filter]
        if where:
            # Exact matches only: an eval's documents carry no other keys.
            rows = [r for r in rows if all(r["metadata"].get(k) == v for k, v in where.items())]
        return [dict(r, metadata=dict(r["metadata"])) for r in rows[: max(n_results, 0)]]

    def add_documents(
        self,
        texts: list[str],
        metadatas: list[dict[str, Any]],
        ids: list[str],
        collection: str,
    ) -> None:
        raise RuntimeError("an eval's documents are read only")

    def collection_exists(self, collection: str) -> bool:
        if collection in FIXED_COLLECTIONS:
            return bool(self._rows.get(collection))
        return self._install().collection_exists(collection)

    def get_collection_count(self, collection: str) -> int:
        if collection in FIXED_COLLECTIONS:
            return len(self._rows.get(collection, []))
        return self._install().get_collection_count(collection)

    def delete_documents(self, collection: str, where: dict[str, Any]) -> None:
        raise RuntimeError("an eval's documents are read only")
