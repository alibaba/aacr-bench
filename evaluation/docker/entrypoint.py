#!/usr/bin/env python3
"""Container entrypoint for one AACR-Bench review instance.

The container performs repository preparation and review only. Evaluation,
ground truth, and judge credentials stay on the host; the container writes
review results and a run manifest to /work/out.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Optional

PR_DIR = Path(os.environ.get("AB_PR_DIR", "/work/pr"))
OUT_DIR = Path(os.environ.get("AB_OUT", "/work/out"))
WORK_DIR = Path(os.environ.get("AB_WORK_DIR", "/work"))
EVAL_DIR = Path(
    os.environ.get(
        "AB_EVALUATION_DIR",
        os.environ.get("AACR_EVALUATION_DIR", "/opt/aacr/evaluation"),
    )
)
REPO_LINK = Path("/work/repo")
DATASET_NAME = os.environ.get("AB_DATASET_NAME", "aacr_bench.jsonl")
REVIEWER = os.environ.get("AB_REVIEWER", "ocr")
# Per-instance artifacts subdirectory of the in-container results dir.
# Kept as a file-local constant (like the MCP finding servers) to avoid
# import coupling; keep in sync with config.INSTANCE_DIR_NAME.
INSTANCE_DIR_NAME = "instances"
REPO_CACHE_DIR = Path("/work/repo-cache")
sys.path.insert(0, str(EVAL_DIR))
from docker_contract import read_json, validate_result, write_result, redact_payload
from repo_utils import ARCHIVE_SUFFIX, SHA256SUMS_NAME, local_repo_path, parse_sha256sums_text


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def exported_directory(path: Path) -> None:
    path.mkdir(parents=True, exist_ok=True)
    descriptor = os.open(path, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0))
    try:
        os.fchmod(descriptor, 0o755)
    finally:
        os.close(descriptor)


def write_exported_text(path: Path, text: str) -> None:
    directory_flags = getattr(os, "O_PATH", os.O_RDONLY) | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0)
    parent = os.open(path.parent, directory_flags)
    try:
        descriptor = os.open(path.name, os.O_WRONLY | os.O_CREAT | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0), 0o644, dir_fd=parent)
    finally:
        os.close(parent)
    with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
        info = os.fstat(handle.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise ValueError("export must be a regular, unshared file")
        os.fchmod(handle.fileno(), 0o644)
        os.ftruncate(handle.fileno(), 0)
        handle.write(text)


def write_json(path: Path, payload: object) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    write_exported_text(path, json.dumps(payload, ensure_ascii=False, indent=2))


def copy_tree(src: Path, dst: Path) -> None:
    if src.is_dir():
        shutil.copytree(
            src,
            dst,
            dirs_exist_ok=True,
            ignore=shutil.ignore_patterns(
                "*.partial.json", "summary_*.json", "metrics_*.json"
            ),
        )


def run_stage(command: list[str]) -> subprocess.CompletedProcess:
    environment = os.environ.copy()
    environment.setdefault("GIT_TERMINAL_PROMPT", "0")
    environment.setdefault("GIT_LFS_SKIP_SMUDGE", "1")
    return subprocess.run(
        command,
        cwd=str(EVAL_DIR),
        text=True,
        capture_output=True,
        env=environment,
    )


def load_instance() -> dict:
    payload = json.loads((PR_DIR / "pr.json").read_text(encoding="utf-8"))
    if not isinstance(payload, dict):
        raise ValueError("pr.json must contain one JSON object")
    for key in ("instance_id", "repo", "base_commit", "head_commit"):
        if not payload.get(key):
            raise ValueError(f"pr.json missing required field: {key}")
    return payload


def count_findings(result: object) -> int:
    if not isinstance(result, dict):
        return 0
    review = result.get("review")
    if isinstance(review, dict):
        comments = review.get("comments")
        if isinstance(comments, list):
            return len(comments)
    review_output = result.get("review_output")
    if isinstance(review_output, list):
        return len(review_output)
    return 0


def materialization_source(output: str) -> str:
    text = output.lower()
    if "repository source: local" in text:
        return "local"
    if "repository source: archive" in text:
        return "archive"
    if "repository source: hf snapshot" in text:
        return "hf"
    if "repository source: github" in text:
        return "github"
    return "unknown"


def _file_sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()


def stage_repo_cache(instance: dict) -> Optional[str]:
    """Copy host-cached repository bytes into this container's writable areas.

    Prefers a cached worktree; otherwise copies the snapshot tar archive and
    its SHA256SUMS entry so the in-container RepoPreparer validates, extracts
    and git-checks them. Worktree copies go through a staging directory and
    an atomic rename, so an interrupted copy never leaves a half-built target
    behind. Any miss, checksum mismatch or copy error leaves the targets
    untouched (partial staging bytes stay under a scratch directory the
    preparation chain never reads) and the in-container chain downloads on
    its own.
    """
    if os.environ.get("AB_REPO_CACHE") != "1":
        return None
    repo = instance.get("repo")
    if not isinstance(repo, str) or repo.count("/") != 1:
        return "miss"
    try:
        cached_repo = REPO_CACHE_DIR / "repo" / repo.replace("/", "__")
        if (cached_repo / ".git" / "HEAD").is_file():
            destination = local_repo_path(WORK_DIR / "repo-runtime", repo)
            if destination.exists():
                return "miss"
            staging_root = WORK_DIR / "repo-runtime" / ".staging"
            staging_root.mkdir(parents=True, exist_ok=True)
            staging = staging_root / f"{repo.replace('/', '__')}-{os.getpid()}"
            if staging.exists():
                return "miss"
            shutil.copytree(cached_repo, staging, symlinks=True)
            os.rename(staging, destination)
            return "worktree"
        archive_name = repo.replace("/", "__") + ARCHIVE_SUFFIX
        cached_tar = REPO_CACHE_DIR / "snapshots" / "repos" / archive_name
        cached_sums = REPO_CACHE_DIR / "snapshots" / "repos" / SHA256SUMS_NAME
        if cached_tar.is_file() and cached_sums.is_file():
            expected = parse_sha256sums_text(
                cached_sums.read_text(encoding="utf-8")
            ).get(archive_name)
            if not expected or _file_sha256(cached_tar) != expected:
                print(
                    f"[repo-cache] checksum mismatch for {archive_name}; "
                    "falling back to in-container download",
                    flush=True,
                )
                return "miss"
            target_dir = WORK_DIR / "snapshots" / "repos"
            target_dir.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(cached_tar, target_dir / archive_name)
            shutil.copyfile(cached_sums, target_dir / SHA256SUMS_NAME)
            return "archive"
        return "miss"
    except (OSError, ValueError) as error:
        print(
            f"[repo-cache] unusable ({error}); falling back to in-container download",
            flush=True,
        )
        return "miss"


MAX_DIAGNOSTIC_BYTES = 256 * 1024 * 1024


def redact_diagnostic_text(text: str, secret_values) -> str:
    """Redact raw and JSON-escaped spellings without dropping stream records."""
    variants = set()
    for secret in secret_values:
        if not secret:
            continue
        frontier = {secret}
        variants.update(frontier)
        for _ in range(3):
            next_frontier = set()
            for value in frontier:
                for ascii_only in (False, True):
                    encoded = json.dumps(value, ensure_ascii=ascii_only)[1:-1]
                    next_frontier.update((encoded, encoded.replace("/", "\\/")))
            variants.update(next_frontier)
            frontier = next_frontier
    for value in sorted(variants, key=len, reverse=True):
        if "\\u" in value:
            text = re.sub(re.escape(value), "<redacted>", text, flags=re.IGNORECASE)
        else:
            text = text.replace(value, "<redacted>")
    return text


def _diagnostic_parent(root_fd: int, parts, create: bool = False) -> int:
    current = os.dup(root_fd)
    flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0)
    try:
        for part in parts:
            if part in ("", ".", "..") or "/" in part:
                raise ValueError("invalid diagnostic path component")
            if create:
                try:
                    os.mkdir(part, dir_fd=current)
                except FileExistsError:
                    pass
            previous = current
            current = os.open(part, flags, dir_fd=previous)
            os.close(previous)
            if create:
                os.fchmod(current, 0o755)
        return current
    except BaseException:
        try:
            os.close(current)
        except OSError:
            pass
        raise


def _read_diagnostic_text(root_fd: int, relative: Path) -> str:
    parent = _diagnostic_parent(root_fd, relative.parts[:-1])
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    try:
        descriptor = os.open(relative.name, flags, dir_fd=parent)
    except BaseException:
        try:
            os.close(parent)
        except OSError:
            pass
        raise
    try:
        os.close(parent)
    except BaseException:
        try:
            os.close(descriptor)
        except OSError:
            pass
        raise
    with os.fdopen(descriptor, "rb") as handle:
        before = os.fstat(handle.fileno())
        if not stat.S_ISREG(before.st_mode) or before.st_nlink != 1:
            raise ValueError("diagnostic must be a regular, unshared file")
        if before.st_size > MAX_DIAGNOSTIC_BYTES:
            raise ValueError("diagnostic exceeds the complete-file size limit")
        content = handle.read(MAX_DIAGNOSTIC_BYTES + 1)
        after = os.fstat(handle.fileno())
        if len(content) > MAX_DIAGNOSTIC_BYTES:
            raise ValueError("diagnostic exceeds the complete-file size limit")
        if (before.st_size, before.st_mtime_ns, before.st_nlink) != (after.st_size, after.st_mtime_ns, after.st_nlink):
            raise ValueError("diagnostic changed during capture")
    return content.decode("utf-8")


def _write_diagnostic_text(root_fd: int, relative: Path, text: str) -> None:
    parent = _diagnostic_parent(root_fd, relative.parts[:-1], create=True)
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    try:
        descriptor = os.open(relative.name, flags, 0o644, dir_fd=parent)
    except BaseException:
        try:
            os.close(parent)
        except OSError:
            pass
        raise
    try:
        os.close(parent)
    except BaseException:
        try:
            os.close(descriptor)
        except OSError:
            pass
        raise
    with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
        info = os.fstat(handle.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise ValueError("diagnostic export must be a regular, unshared file")
        os.fchmod(handle.fileno(), 0o644)
        handle.write(text)


def capture_claude_diagnostics(manifest: dict, secret_values, preview: bool = False) -> None:
    """Capture only current-instance Claude diagnostics and preserve review errors."""
    manifest.setdefault("diagnostics", [])
    manifest.setdefault("diagnostic_errors", [])
    if REVIEWER != "claude":
        return
    instance_id = manifest.get("instance_id")
    if not isinstance(instance_id, str) or not instance_id:
        manifest["diagnostic_errors"].append("Claude diagnostics unavailable: instance ID is missing")
        return
    safe_id = instance_id.replace("/", "__")
    source = WORK_DIR / "results-runtime"
    candidates = (
        (Path(INSTANCE_DIR_NAME) / (safe_id + ".claude_stream.jsonl"), Path("diagnostics") / (safe_id + ".claude_stream.jsonl"), True),
        (Path(INSTANCE_DIR_NAME) / (safe_id + ".claude_stderr.log"), Path("diagnostics") / (safe_id + ".claude_stderr.log"), True),
        (Path(".collector") / (safe_id + ".hook.jsonl"), Path("diagnostics") / Path(".collector") / (safe_id + ".hook.jsonl"), True),
        (Path(".collector") / (safe_id + ".hook.meta.json"), Path("diagnostics") / Path(".collector") / (safe_id + ".hook.meta.json"), True),
        (Path(".collector") / "collector_errors.jsonl", Path("diagnostics") / Path(".collector") / "collector_errors.jsonl", False),
    )
    hook_status = None
    try:
        result = read_json(source / INSTANCE_DIR_NAME / (safe_id + ".json"))
        channel_status = result.get("channel_status")
        hook_status = channel_status.get("report_findings") if isinstance(channel_status, dict) else None
    except (OSError, ValueError):
        pass
    root_flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0)
    source_fd = output_fd = None
    try:
        source_fd = os.open(source, root_flags)
        output_fd = os.open(OUT_DIR, getattr(os, "O_PATH", os.O_RDONLY) | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0))
        for relative, exported, required in candidates:
            try:
                text = _read_diagnostic_text(source_fd, relative)
                text = redact_diagnostic_text(text, secret_values)
                _write_diagnostic_text(output_fd, exported, text)
                manifest["diagnostics"].append(exported.as_posix())
            except FileNotFoundError:
                if required and not preview and not (relative.name.endswith(".hook.jsonl") and hook_status == "not_called"):
                    manifest["diagnostic_errors"].append(exported.as_posix() + ": required diagnostic file is missing")
            except (OSError, ValueError) as error:
                message = f"{exported.as_posix()}: {type(error).__name__}: {error}"
                manifest["diagnostic_errors"].append(redact_diagnostic_text(message, secret_values))
    except (OSError, ValueError) as error:
        if not preview:
            manifest["diagnostic_errors"].append(redact_diagnostic_text(f"Claude diagnostics unavailable: {type(error).__name__}: {error}", secret_values))
    finally:
        for descriptor in (source_fd, output_fd):
            if descriptor is None:
                continue
            try:
                os.close(descriptor)
            except OSError as error:
                manifest["diagnostic_errors"].append(redact_diagnostic_text(f"Claude diagnostic cleanup: {type(error).__name__}: {error}", secret_values))


def rewrite_claude_diagnostic_paths(payload: dict, instance_id: str, exported_paths) -> None:
    safe_id = instance_id.replace("/", "__")
    available = set(exported_paths)
    stream = "diagnostics/" + safe_id + ".claude_stream.jsonl"
    stderr = "diagnostics/" + safe_id + ".claude_stderr.log"
    meta = "diagnostics/.collector/" + safe_id + ".hook.meta.json"
    payload["claude_stream_log"] = stream if stream in available else None
    payload["claude_stderr_log"] = stderr if stderr in available else None
    channel_meta = payload.get("channel_meta")
    if not isinstance(channel_meta, dict):
        channel_meta = {}
        payload["channel_meta"] = channel_meta
    hook = channel_meta.get("report_findings")
    if not isinstance(hook, dict):
        hook = {}
        channel_meta["report_findings"] = hook
    hook["meta_path"] = meta if meta in available else None



def main() -> int:
    started = time.monotonic()
    manifest: dict = {
        "schema_version": "aacr-docker-review-instance/v1",
        "status": "failed",
        "started_at": utc_now(),
        "reviewer": REVIEWER,
        "image_digest": os.environ.get("AB_IMAGE_DIGEST", ""),
        "python": sys.version.split()[0],
        "diagnostics": [],
        "diagnostic_errors": [],
    }
    exit_code = 2
    diagnostics_captured = False
    secret_values = [value for key, value in os.environ.items() if key.endswith(("_TOKEN", "_KEY", "_SECRET", "_PASSWORD")) and value]
    try:
        instance = load_instance()
        instance.pop("reference_comments", None)
        os.environ["AB_PRESERVE_RUNTIME"] = "1"
        os.environ["HOME"] = str(WORK_DIR / "home-runtime")
        os.environ["CODEX_HOME_BASE"] = str(WORK_DIR / "codex-runtime")
        for profile in (Path(os.environ["HOME"]), Path(os.environ["CODEX_HOME_BASE"])):
            profile.mkdir(parents=True, exist_ok=True)
        manifest.update(
            {
                "instance_id": instance["instance_id"],
                "repo": instance["repo"],
                "base_commit": instance["base_commit"],
                "head_commit": instance["head_commit"],
            }
        )

        OUT_DIR.mkdir(parents=True, exist_ok=True)
        repo_dir = WORK_DIR / "repo-runtime"
        results_dir = WORK_DIR / "results-runtime"
        for path in (repo_dir, results_dir, results_dir / INSTANCE_DIR_NAME, WORK_DIR / "snapshots" / "repos"):
            path.mkdir(parents=True, exist_ok=True)

        staged_repo_cache = stage_repo_cache(instance)
        manifest["repo_cache"] = staged_repo_cache

        dataset_path = PR_DIR / DATASET_NAME
        if not dataset_path.is_file():
            dataset_path = WORK_DIR / DATASET_NAME
            with dataset_path.open("w", encoding="utf-8") as handle:
                handle.write(json.dumps(instance, ensure_ascii=False) + "\n")

        run_id = os.environ.get("AB_RUN_ID", "docker")
        ocr_command = os.environ.get("AB_OCR_COMMAND", "ocr")
        max_tools = os.environ.get("AB_MAX_TOOLS", "50")
        timeout_minutes = os.environ.get("AB_TIMEOUT_MINUTES", "30")

        command = [
            sys.executable,
            str(EVAL_DIR / "docker" / "review_stage.py"),
            "run",
            "--stage",
            "review",
            "--reviewer",
            REVIEWER,
            "--dataset",
            str(dataset_path),
            "--run-id",
            run_id,
            "--repo-dir",
            str(repo_dir),
            "--results-dir",
            str(results_dir),
            "--concurrency",
            "1",
            "--timeout-minutes",
            timeout_minutes,
        ]
        if REVIEWER == "ocr":
            command += ["--ocr-command", ocr_command, "--max-tools", max_tools]
        if os.environ.get("AB_PREVIEW", "0") == "1":
            command.append("--preview")
        manifest["review_command"] = command

        review = run_stage(command)
        manifest["review"] = {
            "returncode": review.returncode,
            "stdout_tail": review.stdout[-4000:],
            "stderr_tail": review.stderr[-4000:],
        }
        manifest["materialization_source"] = materialization_source(review.stdout)

        logs_dir = OUT_DIR / "logs"
        exported_directory(logs_dir)
        def redact(text):
            if isinstance(text, bytes):
                text = text.decode("utf-8", errors="replace")
            return redact_diagnostic_text(text, secret_values)
        manifest["review"] = {key: redact(value) if isinstance(value, (str, bytes)) else value for key, value in manifest["review"].items()}
        write_exported_text(logs_dir / "review.stdout", redact(review.stdout))
        write_exported_text(logs_dir / "review.stderr", redact(review.stderr))

        capture_claude_diagnostics(manifest, secret_values, os.environ.get("AB_PREVIEW", "0") == "1")
        diagnostics_captured = True

        summary_path = results_dir / f"summary_{REVIEWER}.json"
        summary = []
        if summary_path.is_file():
            summary = json.loads(summary_path.read_text(encoding="utf-8"))
        manifest["instance_status"] = summary[0].get("status") if summary else None
        if review.returncode != 0 or not summary or (
            manifest["instance_status"] not in ("ok", "preview")
        ):
            raise RuntimeError(
                f"review failed (exit={review.returncode}, "
                f"status={manifest['instance_status']})"
            )

        copied = 0
        out_results = OUT_DIR / "results"
        exported_directory(out_results)
        filename = instance["instance_id"].replace("/", "__") + ".json"
        result_path = results_dir / INSTANCE_DIR_NAME / filename
        preview = os.environ.get("AB_PREVIEW", "0") == "1"
        if result_path.exists() or result_path.is_symlink():
            payload = read_json(result_path)
            validate_result(payload, instance, REVIEWER, preview)
            if REVIEWER == "claude":
                rewrite_claude_diagnostic_paths(payload, instance["instance_id"], manifest["diagnostics"])
            write_result(out_results, filename, redact_payload(payload, secret_values), mode=0o644)
            copied = 1
            manifest["findings"] = count_findings(payload)
        elif not preview:
            raise RuntimeError("review succeeded without the expected result file")
        manifest["result_files"] = copied

        materialized = repo_dir / instance["repo"].replace("/", "__")
        if materialized.is_dir() and not REPO_LINK.exists():
            try:
                REPO_LINK.symlink_to(materialized, target_is_directory=True)
            except OSError:
                pass

        manifest["status"] = "ok"
        exit_code = 0
    except Exception as error:  # noqa: BLE001 - the manifest must always be written
        manifest["error"] = f"{type(error).__name__}: {error}"
        exit_code = 2
    finally:
        if not diagnostics_captured:
            capture_claude_diagnostics(manifest, secret_values, os.environ.get("AB_PREVIEW", "0") == "1")
        try:
            runtime_results = WORK_DIR / "results-runtime"
            if manifest["status"] != "ok" and runtime_results.is_dir():
                failed_dir = OUT_DIR / "failed-results"
                exported_directory(failed_dir)
                safe_id = manifest.get("instance_id", "").replace("/", "__")
                for suffix in (".json", ".partial.json"):
                    source = runtime_results / INSTANCE_DIR_NAME / (safe_id + suffix)
                    if source.is_file() and not source.is_symlink():
                        try:
                            payload = read_json(source)
                            if REVIEWER == "claude" and suffix == ".json":
                                rewrite_claude_diagnostic_paths(payload, manifest["instance_id"], manifest["diagnostics"])
                            write_result(failed_dir, source.name, redact_payload(payload, secret_values), mode=0o644)
                        except (OSError, ValueError):
                            pass
        except OSError:
            pass
        manifest["ended_at"] = utc_now()
        manifest["duration_seconds"] = round(time.monotonic() - started, 2)
        manifest["outputs"] = sorted(
            str(path.relative_to(OUT_DIR))
            for directory in ("results", "failed-results", "logs", "diagnostics")
            for path in (OUT_DIR / directory).rglob("*")
            if path.is_file()
        )
        write_json(OUT_DIR / "run.json", redact_payload(manifest, secret_values))
    return exit_code


if __name__ == "__main__":
    sys.exit(main())
