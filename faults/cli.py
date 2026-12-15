"""CLI to inject and reset the five catalog faults (CONTRACTS.md section 8)."""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from common.contracts import ChaosState, FaultDefinition, FaultId

_REPO_ROOT = Path(__file__).resolve().parent.parent
_CHAOS_STATE_PATH = _REPO_ROOT / "chaos" / "state.json"
_RUNNER_STATE_PATH = _REPO_ROOT / "chaos" / ".runner_state.json"
_GROUND_TRUTH_DIR = _REPO_ROOT / "evals" / "ground_truth"
_PAYMENT_APP_PATH = _REPO_ROOT / "services" / "payment" / "app.py"
_PAYMENT_APP_REL = "services/payment/app.py"
_DEPLOYS_LOG_PATH = _REPO_ROOT / "deploys.jsonl"

_FAST_QUERY = '"SELECT payment_id, status FROM payments WHERE order_id = %s"'
_SLOW_QUERY = (
    '"SELECT payment_id, status FROM payments '
    'WHERE LOWER(order_id) = LOWER(%s) ORDER BY created_at DESC LIMIT 1"'
)


def _utc_iso() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds").replace("+00:00", "Z")


def _run(cmd: list[str], *, env: dict[str, str] | None = None) -> str:
    proc = subprocess.run(
        cmd,
        cwd=_REPO_ROOT,
        env=env,
        capture_output=True,
        text=True,
        check=True,
    )
    return proc.stdout.strip()


def _write_chaos_state(state: ChaosState) -> None:
    _CHAOS_STATE_PATH.parent.mkdir(parents=True, exist_ok=True)
    _CHAOS_STATE_PATH.write_text(
        json.dumps(state.model_dump(mode="json"), indent=2) + "\n",
        encoding="utf-8",
    )


def _load_runner_state() -> dict[str, Any]:
    if not _RUNNER_STATE_PATH.exists():
        return {}
    return json.loads(_RUNNER_STATE_PATH.read_text(encoding="utf-8"))


def _save_runner_state(data: dict[str, Any]) -> None:
    _RUNNER_STATE_PATH.parent.mkdir(parents=True, exist_ok=True)
    _RUNNER_STATE_PATH.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")


def _load_ground_truth(fault_id: FaultId) -> FaultDefinition:
    path = _GROUND_TRUTH_DIR / f"{fault_id.value}.json"
    return FaultDefinition.model_validate_json(path.read_text(encoding="utf-8"))


def _set_bad_commit_ground_truth_sha(sha: str | None) -> None:
    path = _GROUND_TRUTH_DIR / "bad_commit.json"
    data = json.loads(path.read_text(encoding="utf-8"))
    data["commit_sha"] = sha
    path.write_text(json.dumps(data, indent=2) + "\n", encoding="utf-8")


def _snapshot_deploys_count() -> int:
    if not _DEPLOYS_LOG_PATH.exists():
        return 0
    return len(_DEPLOYS_LOG_PATH.read_text(encoding="utf-8").splitlines())


def _restore_deploys_log(line_count: int | None) -> None:
    if line_count is None:
        return
    if line_count <= 0:
        if _DEPLOYS_LOG_PATH.exists():
            _DEPLOYS_LOG_PATH.unlink()
        return
    if _DEPLOYS_LOG_PATH.exists():
        lines = _DEPLOYS_LOG_PATH.read_text(encoding="utf-8").splitlines()
        kept = lines[:line_count]
        _DEPLOYS_LOG_PATH.write_text(
            ("\n".join(kept) + "\n") if kept else "",
            encoding="utf-8",
        )


def _deploy(
    service: str,
    config_changes: list[dict[str, str]],
    extra_env: dict[str, str],
    *,
    skip_docker: bool = False,
) -> None:
    """Rebuild/recreate service via docker compose and append a DeployEvent to deploys.jsonl."""
    if not skip_docker:
        env = os.environ.copy()
        env.update(extra_env)
        _run(
            [
                "docker",
                "compose",
                "--profile",
                "app",
                "up",
                "-d",
                "--build",
                "--no-deps",
                "--force-recreate",
                service,
            ],
            env=env,
        )
    try:
        sha = _run(["git", "rev-parse", "--short", "HEAD"])
    except subprocess.CalledProcessError:
        sha = "local"
    event = {
        "ts": _utc_iso(),
        "service": service,
        "sha": sha,
        "config_changes": config_changes,
    }
    with _DEPLOYS_LOG_PATH.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(event, separators=(",", ":")) + "\n")
    print("Recorded deploy:", event)


def _inject_bad_commit(*, skip_docker: bool = False) -> None:
    try:
        inside = _run(["git", "rev-parse", "--is-inside-work-tree"])
    except subprocess.CalledProcessError as exc:
        raise RuntimeError(
            "bad_commit requires a Git repository; initialize git and commit M1 first."
        ) from exc
    if inside != "true":
        raise RuntimeError("Not inside a Git repository.")

    dirty = _run(["git", "status", "--porcelain", "--", _PAYMENT_APP_REL])
    if dirty:
        raise RuntimeError(
            f"Uncommitted changes in {_PAYMENT_APP_PATH}; commit or stash before bad_commit."
        )

    deploys_count = _snapshot_deploys_count()
    pre_sha = _run(["git", "rev-parse", "HEAD"])
    src = _PAYMENT_APP_PATH.read_text(encoding="utf-8")
    if _FAST_QUERY not in src:
        raise RuntimeError(f"Expected query not found in {_PAYMENT_APP_PATH}")

    _PAYMENT_APP_PATH.write_text(src.replace(_FAST_QUERY, _SLOW_QUERY, 1), encoding="utf-8")
    _run(["git", "add", "--", _PAYMENT_APP_REL])
    _run(["git", "commit", "-m", "payment: simplify order lookup query", "--", _PAYMENT_APP_REL])
    bad_sha = _run(["git", "rev-parse", "--short", "HEAD"])

    _set_bad_commit_ground_truth_sha(bad_sha)
    state = _load_runner_state()
    state["deploys_line_count"] = deploys_count
    state["bad_commit"] = {"pre_sha": pre_sha, "bad_sha": _run(["git", "rev-parse", "HEAD"])}
    _save_runner_state(state)

    _deploy("payment", [], {}, skip_docker=skip_docker)
    print(f"Injected bad_commit ({bad_sha}) and redeployed payment.")


def _inject_bad_config(*, skip_docker: bool = False) -> None:
    state = _load_runner_state()
    state["deploys_line_count"] = _snapshot_deploys_count()
    state["bad_config"] = True
    _save_runner_state(state)
    _deploy(
        "orders",
        [{"key": "DB_POOL_SIZE", "old": "10", "new": "1"}],
        {"DB_POOL_SIZE": "1"},
        skip_docker=skip_docker,
    )
    print("Injected bad_config (DB_POOL_SIZE=1) and redeployed orders.")


def inject(fault_name: str, *, skip_docker: bool = False) -> None:
    fault_id = FaultId(fault_name)
    # Reset any previous fault cleanly before applying a new one.
    reset(quiet=True, skip_docker=skip_docker)

    if fault_id == FaultId.BAD_COMMIT:
        _inject_bad_commit(skip_docker=skip_docker)
        return
    if fault_id == FaultId.BAD_CONFIG:
        _inject_bad_config(skip_docker=skip_docker)
        return

    gt = _load_ground_truth(fault_id)
    _write_chaos_state(
        ChaosState(
            fault_id=fault_id,
            active=True,
            params=gt.params,
            since=_utc_iso(),
        )
    )
    if fault_id == FaultId.MEMORY_LEAK:
        state = _load_runner_state()
        state["memory_leak"] = True
        _save_runner_state(state)
    print(f"Injected {fault_id.value} via {_CHAOS_STATE_PATH}.")


def reset(*, quiet: bool = False, skip_docker: bool = False) -> None:
    _write_chaos_state(ChaosState(fault_id="none", active=False, params={}, since=None))
    runner = _load_runner_state()

    _restore_deploys_log(runner.get("deploys_line_count"))

    bad_commit = runner.get("bad_commit")
    if isinstance(bad_commit, dict):
        pre_sha = str(bad_commit.get("pre_sha") or "")
        bad_full_sha = str(bad_commit.get("bad_sha") or "")
        head = _run(["git", "rev-parse", "HEAD"])
        if pre_sha and bad_full_sha and head == bad_full_sha:
            # Soft-reset moves only HEAD back to baseline; working tree & other files stay intact.
            _run(["git", "reset", "--soft", pre_sha])
            _run(
                [
                    "git",
                    "restore",
                    f"--source={pre_sha}",
                    "--staged",
                    "--worktree",
                    "--",
                    _PAYMENT_APP_REL,
                ]
            )
        elif pre_sha:
            _run(
                [
                    "git",
                    "restore",
                    f"--source={pre_sha}",
                    "--staged",
                    "--worktree",
                    "--",
                    _PAYMENT_APP_REL,
                ]
            )
            if _run(["git", "status", "--porcelain", "--", _PAYMENT_APP_REL]):
                _run(
                    [
                        "git",
                        "commit",
                        "-m",
                        "payment: restore indexed order lookup query",
                        "--",
                        _PAYMENT_APP_REL,
                    ]
                )
        else:
            src = _PAYMENT_APP_PATH.read_text(encoding="utf-8")
            if _SLOW_QUERY in src:
                _PAYMENT_APP_PATH.write_text(
                    src.replace(_SLOW_QUERY, _FAST_QUERY, 1), encoding="utf-8"
                )
                _run(["git", "add", "--", _PAYMENT_APP_REL])
                _run(
                    [
                        "git",
                        "commit",
                        "-m",
                        "payment: restore indexed order lookup query",
                        "--",
                        _PAYMENT_APP_REL,
                    ]
                )
        _set_bad_commit_ground_truth_sha(None)
        if not skip_docker:
            _run(
                [
                    "docker",
                    "compose",
                    "--profile",
                    "app",
                    "up",
                    "-d",
                    "--build",
                    "--no-deps",
                    "--force-recreate",
                    "payment",
                ]
            )

    if (runner.get("bad_config") or runner.get("memory_leak")) and not skip_docker:
        env = os.environ.copy()
        env["DB_POOL_SIZE"] = "10"
        _run(
            [
                "docker",
                "compose",
                "--profile",
                "app",
                "up",
                "-d",
                "--no-deps",
                "--force-recreate",
                "orders",
            ],
            env=env,
        )

    if _RUNNER_STATE_PATH.exists():
        _RUNNER_STATE_PATH.unlink()

    if not quiet:
        print("Reset all faults and restored baseline.")


def status() -> None:
    if _CHAOS_STATE_PATH.exists():
        print("chaos/state.json:", _CHAOS_STATE_PATH.read_text(encoding="utf-8").strip())
    if _RUNNER_STATE_PATH.exists():
        print("runner_state:", _RUNNER_STATE_PATH.read_text(encoding="utf-8").strip())


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Fault injection and reset CLI.")
    sub = parser.add_subparsers(dest="command", required=True)

    inj = sub.add_parser("inject", help="Inject a fault from the catalog.")
    inj.add_argument("fault_id", choices=[f.value for f in FaultId])

    sub.add_parser("reset", help="Reset active fault and restore baseline.")
    sub.add_parser("status", help="Show current fault state.")

    args = parser.parse_args(argv)
    if args.command == "inject":
        inject(args.fault_id)
    elif args.command == "reset":
        reset()
    elif args.command == "status":
        status()
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
