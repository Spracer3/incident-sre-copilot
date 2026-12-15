"""ChromaDB persistent index for synthetic past incidents and runbooks."""

from __future__ import annotations

import argparse
from pathlib import Path
from typing import Any

import chromadb
from chromadb.config import Settings as ChromaSettings

from common.config import get_settings
from common.contracts import PastIncidentMatch

_COLLECTION_NAME = "past_incidents"


def parse_incident_markdown(stem: str, content: str) -> dict[str, str]:
    """Extract title, root_cause, and fix fields from a memory markdown note."""
    title = stem
    root_cause = ""
    fix = ""
    for line in content.splitlines():
        stripped = line.strip()
        if stripped.startswith("# ") and title == stem:
            title = stripped[2:].strip()
        elif stripped.lower().startswith("root cause:"):
            root_cause = stripped.split(":", 1)[1].strip()
        elif stripped.lower().startswith("fix:"):
            fix = stripped.split(":", 1)[1].strip()
    return {
        "id": stem,
        "title": title,
        "root_cause": root_cause or content[:160].replace("\n", " "),
        "fix": fix or "See runbook",
    }


def _get_collection(chroma_dir: Path) -> Any:
    chroma_dir.mkdir(parents=True, exist_ok=True)
    client = chromadb.PersistentClient(
        path=str(chroma_dir),
        settings=ChromaSettings(anonymized_telemetry=False),
    )
    return client.get_or_create_collection(
        name=_COLLECTION_NAME,
        metadata={"hnsw:space": "cosine"},
    )


def build_index(
    memory_dir: Path,
    chroma_dir: Path,
    *,
    warm: bool = True,
) -> int:
    """Index all memory/*.md notes into ChromaDB using cosine distance and warm ONNX."""
    if not memory_dir.exists():
        return 0

    md_files = sorted(p for p in memory_dir.glob("*.md") if p.name.lower() != "readme.md")
    if not md_files:
        return 0

    ids: list[str] = []
    docs: list[str] = []
    metas: list[dict[str, str]] = []
    for path in md_files:
        content = path.read_text(encoding="utf-8")
        meta = parse_incident_markdown(path.stem, content)
        ids.append(meta["id"])
        docs.append(content)
        metas.append(meta)

    collection = _get_collection(chroma_dir)
    collection.upsert(ids=ids, documents=docs, metadatas=metas)

    if warm:
        # Warm the local ONNX MiniLM embedder so the first MCP query has no cold-start lag.
        collection.query(query_texts=["service latency spike"], n_results=1)

    return len(ids)


def query_incidents(
    text: str,
    k: int,
    *,
    chroma_dir: Path,
) -> list[PastIncidentMatch]:
    """Query ChromaDB with cosine distance and return similarity = 1 - distance."""
    collection = _get_collection(chroma_dir)
    count = collection.count()
    if count == 0:
        return []

    res = collection.query(
        query_texts=[text],
        n_results=min(k, count),
        include=["metadatas", "distances"],
    )
    ids = (res.get("ids") or [[]])[0]
    metadatas = (res.get("metadatas") or [[]])[0]
    distances = (res.get("distances") or [[]])[0]

    matches: list[PastIncidentMatch] = []
    for item_id, meta, dist in zip(ids, metadatas, distances, strict=False):
        meta_dict = meta or {}
        similarity = round(max(0.0, min(1.0, 1.0 - float(dist))), 4)
        matches.append(
            PastIncidentMatch(
                id=str(meta_dict.get("id") or item_id),
                title=str(meta_dict.get("title") or item_id),
                root_cause=str(meta_dict.get("root_cause") or ""),
                fix=str(meta_dict.get("fix") or "See runbook"),
                similarity=similarity,
            )
        )
    return matches


def main() -> None:
    settings = get_settings()
    parser = argparse.ArgumentParser(description="Build and warm ChromaDB incident memory index.")
    parser.add_argument("--memory-dir", type=Path, default=settings.memory_dir)
    parser.add_argument("--chroma-dir", type=Path, default=settings.chroma_dir)
    args = parser.parse_args()

    indexed = build_index(args.memory_dir, args.chroma_dir, warm=True)
    print(f"Indexed {indexed} incident notes into {args.chroma_dir} (cosine, telemetry=False).")


if __name__ == "__main__":
    main()
