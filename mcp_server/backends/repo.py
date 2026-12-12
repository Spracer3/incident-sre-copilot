"""Read-only Git, deploy log, and past-incident backends."""

from __future__ import annotations

import json
import re
import subprocess
from pathlib import Path
from typing import Any

from common.config import Settings
from common.contracts import (
    CommitDiffData,
    CommitFilePatch,
    CommitSummary,
    ConfigChange,
    DeployEvent,
    ListDeploysData,
    PastIncidentMatch,
    RecentCommitsData,
    SearchPastIncidentsData,
    ServiceName,
)
from mcp_server.guardrails import is_allowed_code_path, is_hidden_path, parse_iso_utc, parse_since

_SHA_RE = re.compile(r"^[0-9a-fA-F]{4,40}$")
_TOKEN_RE = re.compile(r"[a-z0-9_]+")
_ALLOWED_GIT_SCOPES = ["services/", "common/"]


def _run_git(repo_root: Path, args: list[str]) -> str:
    proc = subprocess.run(
        ["git", *args],
        cwd=repo_root,
        capture_output=True,
        text=True,
        check=True,
    )
    return proc.stdout


def fetch_recent_commits(
    settings: Settings,
    *,
    since: str,
    path: str | None = None,
    limit: int = 10,
) -> tuple[RecentCommitsData, str]:
    if limit < 1 or limit > 20:
        raise ValueError("limit must be between 1 and 20")
    since_dt = parse_since(since)
    scope = list(_ALLOWED_GIT_SCOPES)
    if path is not None:
        clean_path = path.strip()
        if is_hidden_path(clean_path) or not is_allowed_code_path(clean_path):
            raise ValueError("path must be under services/ or common/")
        scope = [clean_path]

    fmt = "__COMMIT__%n%h%n%an%n%aI%n%s"
    try:
        raw = _run_git(
            settings.repo_root,
            [
                "log",
                f"--since={since_dt.isoformat()}",
                "-n",
                str(limit),
                "--name-only",
                f"--format={fmt}",
                "--",
                *scope,
            ],
        )
    except subprocess.CalledProcessError as exc:
        raise RuntimeError(f"git log failed: {exc.stderr.strip()}") from exc

    commits: list[CommitSummary] = []
    for block in raw.split("__COMMIT__\n"):
        lines = [ln.strip() for ln in block.splitlines() if ln.strip()]
        if len(lines) < 4:
            continue
        sha, author, ts, message = lines[0], lines[1], lines[2], lines[3]
        files = [f for f in lines[4:] if is_allowed_code_path(f)]
        if files:
            commits.append(
                CommitSummary(sha=sha, author=author, ts=ts, message=message, files=files)
            )

    summary = f"Found {len(commits)} commits touching services/ or common/"
    return RecentCommitsData(commits=commits), summary


def fetch_commit_diff(settings: Settings, sha: str) -> tuple[CommitDiffData, str]:
    clean_sha = sha.strip()
    if not _SHA_RE.match(clean_sha):
        raise ValueError("sha must be 4-40 hexadecimal characters")

    try:
        raw = _run_git(
            settings.repo_root,
            ["show", "--format=", "--patch", "--unified=3", clean_sha, "--", *_ALLOWED_GIT_SCOPES],
        )
    except subprocess.CalledProcessError as exc:
        stderr = (exc.stderr or "").lower()
        if "unknown revision" in stderr or "bad object" in stderr:
            raise LookupError(f"Commit {clean_sha} not found") from exc
        raise RuntimeError(f"git show failed: {exc.stderr.strip()}") from exc

    files: list[CommitFilePatch] = []
    truncated = False
    chunks = re.split(r"(?=^diff --git )", raw, flags=re.MULTILINE)
    for chunk in chunks:
        if not chunk.strip():
            continue
        first_line = chunk.splitlines()[0]
        match = re.match(r"diff --git a/(.+?) b/(.+)$", first_line)
        if not match:
            continue
        rel_path = match.group(2).strip()
        if not is_allowed_code_path(rel_path):
            continue
        patch = chunk.strip()
        if len(patch) > 1800:
            patch = patch[:1800] + "\n...[patch trimmed]"
            truncated = True
        files.append(CommitFilePatch(path=rel_path, patch=patch))

    data = CommitDiffData(sha=clean_sha, files=files, truncated=truncated)
    summary = f"Diff for {clean_sha}: {len(files)} allowed file(s)"
    return data, summary


def fetch_deploys(settings: Settings, since: str) -> tuple[ListDeploysData, str]:
    since_dt = parse_since(since)
    path = settings.deploys_log_path
    if not path.exists():
        return ListDeploysData(deploys=[]), "No deploy events recorded"

    deploys: list[DeployEvent] = []
    for raw_line in path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line:
            continue
        try:
            obj = json.loads(line)
            ts = str(obj["ts"])
            if parse_iso_utc(ts) < since_dt:
                continue
            changes = [ConfigChange(**c) for c in obj.get("config_changes", [])]
            deploys.append(
                DeployEvent(
                    ts=ts,
                    service=ServiceName(obj["service"]),
                    sha=str(obj.get("sha", "")),
                    config_changes=changes,
                )
            )
        except (ValueError, KeyError, json.JSONDecodeError):
            continue

    deploys.sort(key=lambda d: d.ts, reverse=True)
    summary = f"Found {len(deploys)} deploy event(s) since {since}"
    return ListDeploysData(deploys=deploys), summary


def fetch_past_incidents(
    settings: Settings,
    *,
    text: str,
    k: int = 3,
) -> tuple[SearchPastIncidentsData, str]:
    if k < 1 or k > 3:
        raise ValueError("k must be between 1 and 3")
    query_tokens = set(_TOKEN_RE.findall(text.lower()))
    if not query_tokens:
        raise ValueError("text must contain searchable terms")

    mem_dir = settings.memory_dir
    if not mem_dir.exists():
        return SearchPastIncidentsData(matches=[]), "No past incidents indexed yet"

    scored: list[PastIncidentMatch] = []
    for md_path in sorted(mem_dir.glob("*.md")):
        if is_hidden_path(str(md_path)):
            continue
        content = md_path.read_text(encoding="utf-8")
        doc_tokens = set(_TOKEN_RE.findall(content.lower()))
        if not doc_tokens:
            continue
        overlap = len(query_tokens & doc_tokens)
        if overlap == 0:
            continue
        sim = round(overlap / len(query_tokens | doc_tokens), 3)
        fields = _parse_incident_markdown(md_path.stem, content)
        scored.append(
            PastIncidentMatch(
                id=fields["id"],
                title=fields["title"],
                root_cause=fields["root_cause"],
                fix=fields["fix"],
                similarity=sim,
            )
        )

    scored.sort(key=lambda m: m.similarity, reverse=True)
    top = scored[:k]
    return SearchPastIncidentsData(matches=top), f"Found {len(top)} matching past incident(s)"


def _parse_incident_markdown(stem: str, content: str) -> dict[str, Any]:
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
