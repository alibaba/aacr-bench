"""统一编排 + CLI 入口：load -> review -> evaluate。

把数据加载、执行评审、执行评测三个阶段串成一条可配置的流水线，
通过 --stage 控制只跑某个阶段或全跑，通过 --reviewer 切换评审器。

在 evaluation/ 目录内运行：
    python -m pipeline run --stage all    --reviewer claude --dataset data/<benchmark>.jsonl
    python -m pipeline run --stage review --reviewer ocr    --dataset data/<benchmark>.jsonl --limit 5
    python -m pipeline run --stage eval   --reviewer claude --dataset data/<benchmark>.jsonl
"""
from __future__ import annotations

import argparse
import asyncio
import json
import logging
import os
import shutil
import subprocess
import sys
import threading
from collections import OrderedDict
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

import config
import docker_runner
import evaluate
from docker_contract import write_result as write_json_result
from repo_utils import (
    RepoError,
    RepoPreparer,
    clear_active_repo_preparer,
    log,
    set_active_repo_preparer,
)
from reviewers import claude as claude_reviewer
from reviewers import codex as codex_reviewer
from reviewers import ocr as ocr_reviewer
from schema import ReviewInstance, load_instances

try:
    from tqdm import tqdm
except ImportError:  # 进度条是可选增强，缺失时退化为无进度
    tqdm = None


def _group_instances_by_repo(
    instances: List[ReviewInstance],
) -> "OrderedDict[str, List[ReviewInstance]]":
    """按 repo 分组并保持各组首次出现的顺序。

    同一 repo 的样本共享同一个本地 clone 工作区（repo/<owner__name>），
    并发执行会因 checkout/clean 互相踩踏，因此必须分到同一组内串行执行。
    """
    groups: "OrderedDict[str, List[ReviewInstance]]" = OrderedDict()
    for instance in instances:
        groups.setdefault(instance.repo, []).append(instance)
    return groups


def _review_one_instance(
    instance: ReviewInstance,
    reviewer: str,
    repo_dir: Path,
    results_dir: Path,
    reviewer_env: Dict[str, str],
    timeout_minutes: int,
    preview: bool,
    ocr_command: str = "ocr",
    max_tools: int = 50,
    codex_home: Optional[Path] = None,
    on_done: Optional[Callable[[str], None]] = None,
) -> Dict[str, Any]:
    """评审单条样本，返回状态摘要；RepoError 转为 error 状态而非中断。

    on_done(instance_id) 在样本评审结束（无论成败）后调用一次，用于推进进度条。

    reviewer_env 同时承载 claude_env 与 codex_env（按 reviewer 解码）；
    codex_home 仅 codex 评审器需要（pipeline 在 review 阶段开始时一次性生成）。
    """
    try:
        if reviewer == "ocr":
            return ocr_reviewer.review_instance(
                instance=instance,
                repo_dir=repo_dir,
                results_dir=results_dir,
                timeout_minutes=timeout_minutes,
                preview=preview,
                ocr_command=ocr_command,
                max_tools=max_tools,
            )
        if reviewer == "codex":
            return codex_reviewer.review_instance(
                instance=instance,
                repo_dir=repo_dir,
                results_dir=results_dir,
                codex_env=reviewer_env,
                codex_home=codex_home,
                timeout_minutes=timeout_minutes,
                preview=preview,
            )
        return claude_reviewer.review_instance(
            instance=instance,
            repo_dir=repo_dir,
            results_dir=results_dir,
            claude_env=reviewer_env,
            timeout_minutes=timeout_minutes,
            preview=preview,
        )
    except RepoError as error:
        log(f"ERROR processing {instance.instance_id}: {error}")
        return {"instance_id": instance.instance_id, "status": "error", "error": str(error)}
    except subprocess.TimeoutExpired as error:
        log(f"ERROR processing {instance.instance_id}: review timed out: {error}")
        return {
            "instance_id": instance.instance_id,
            "status": "error",
            "error": f"review timed out: {error}",
        }
    finally:
        if on_done is not None:
            on_done(instance.instance_id)


class RetryError(RuntimeError):
    """Raised when --retry cannot find or prepare an existing run."""


def _read_review_summary(results_dir: Path, reviewer: str) -> Optional[List[Dict[str, Any]]]:
    path = Path(results_dir) / f"summary_{reviewer}.json"
    if not path.is_file() or path.is_symlink():
        return None
    try:
        with path.open("r", encoding="utf-8") as handle:
            payload = json.load(handle)
    except (OSError, json.JSONDecodeError):
        return None
    if not isinstance(payload, list):
        return None
    return [
        item for item in payload
        if isinstance(item, dict) and isinstance(item.get("instance_id"), str)
    ]


def _archive_copy_or_move(source: Path, destination: Path) -> str:
    """Move within the run tree, or copy without deleting on cross-device."""
    if not source.exists() and not source.is_symlink():
        return "skipped"
    destination.parent.mkdir(parents=True, exist_ok=True)
    try:
        os.replace(source, destination)
        return "moved"
    except OSError:
        if source.is_symlink():
            return "error: cannot archive symlink"
        try:
            if source.is_dir():
                shutil.copytree(source, destination, symlinks=True)
            else:
                shutil.copy2(source, destination, follow_symlinks=False)
            return "copied"
        except OSError as error:
            return f"error: {error}"


def _rewrite_path_prefix(value: Any, old_prefix: str, new_prefix: str) -> Any:
    if isinstance(value, str):
        if value.startswith(old_prefix):
            return new_prefix + value[len(old_prefix):]
        return value
    if isinstance(value, list):
        return [_rewrite_path_prefix(item, old_prefix, new_prefix) for item in value]
    if isinstance(value, dict):
        return {
            key: _rewrite_path_prefix(item, old_prefix, new_prefix)
            for key, item in value.items()
        }
    return value


def _prepare_retry(
    instances: List[ReviewInstance],
    results_dir: Path,
    reviewer: str,
) -> tuple[List[ReviewInstance], List[Dict[str, Any]], Optional[Path]]:
    """Archive failed sample artifacts and select only failed instances."""
    results_dir = Path(results_dir).expanduser().absolute()
    if results_dir.is_symlink() or not results_dir.is_dir():
        raise RetryError(f"--retry requires an existing run directory: {results_dir}")
    summary = _read_review_summary(results_dir, reviewer)
    if summary is None:
        raise RetryError(
            f"--retry requires an existing summary_{reviewer}.json in {results_dir}"
        )
    by_id = {entry["instance_id"]: entry for entry in summary}
    base_summary: List[Dict[str, Any]] = []
    base_ids = set()
    retry_instances: List[ReviewInstance] = []
    retry_ids = set()
    for instance in instances:
        entry = by_id.get(instance.instance_id)
        result_file = config.find_result_file(results_dir, instance.instance_id)
        succeeded = (
            entry is not None
            and entry.get("status") in ("ok", "preview")
            and result_file is not None
        )
        if succeeded:
            base_summary.append(entry)
            base_ids.add(entry["instance_id"])
        else:
            retry_instances.append(instance)
            retry_ids.add(instance.instance_id)
    # Keep every entry outside a limited selection so a retry does not shrink
    # the run summary or lose archive metadata for unselected failed samples.
    for entry in summary:
        instance_id = entry["instance_id"]
        if instance_id not in base_ids and instance_id not in retry_ids:
            base_summary.append(entry)
            base_ids.add(instance_id)
    if not retry_instances:
        return [], base_summary, None

    archive_root = results_dir / "retry-archive"
    if archive_root.is_symlink():
        raise RetryError(f"retry archive path must be a real directory: {archive_root}")
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S.%fZ")
    archive_dir = archive_root / stamp
    suffix = 1
    while True:
        try:
            archive_dir.mkdir(parents=True, exist_ok=False)
            break
        except FileExistsError:
            suffix += 1
            archive_dir = archive_root / f"{stamp}-{suffix}"
        except OSError as error:
            raise RetryError(f"cannot create retry archive: {error}") from error
    try:
        write_json_result(archive_dir, "summary_before_retry.json", summary)
    except OSError as error:
        raise RetryError(f"cannot archive the previous summary: {error}") from error

    instances_root = results_dir / "docker-logs" / "instances"
    archived: List[Dict[str, str]] = []
    for instance in retry_instances:
        entry = by_id.get(instance.instance_id, {})
        result_file = config.find_result_file(results_dir, instance.instance_id)
        archived_result_path = None
        archived_attempt_path = None
        if result_file is not None:
            archived_result_path = archive_dir / "results" / result_file.name
            status = _archive_copy_or_move(result_file, archived_result_path)
            archived.append({"kind": "result", "path": result_file.name, "status": status})
            if status not in ("moved", "copied"):
                raise RetryError(
                    f"cannot archive failed result {result_file.name}: {status}"
                )
        else:
            # A symlink occupying the canonical write path is invisible to the
            # resolver; archive it so the retried review writes a regular file
            # (host reviewers open("w") through symlinks, which would keep the
            # instance failed forever).
            result_link = config.result_path(results_dir, instance.instance_id)
            if result_link.is_symlink():
                archived_result_path = archive_dir / "results" / result_link.name
                status = _archive_copy_or_move(result_link, archived_result_path)
                archived.append(
                    {"kind": "result", "path": result_link.name, "status": status}
                )
                if status not in ("moved", "copied"):
                    raise RetryError(
                        f"cannot archive failed result {result_link.name}: {status}"
                    )
        partial_file = config.find_partial_file(results_dir, instance.instance_id)
        if partial_file is not None:
            status = _archive_copy_or_move(
                partial_file,
                archive_dir / "results" / partial_file.name,
            )
            archived.append({"kind": "partial", "path": partial_file.name, "status": status})
            if status not in ("moved", "copied"):
                raise RetryError(
                    f"cannot archive failed partial {partial_file.name}: {status}"
                )
        else:
            partial_link = config.partial_path(results_dir, instance.instance_id)
            if partial_link.is_symlink():
                status = _archive_copy_or_move(
                    partial_link,
                    archive_dir / "results" / partial_link.name,
                )
                archived.append(
                    {"kind": "partial", "path": partial_link.name, "status": status}
                )
                if status not in ("moved", "copied"):
                    raise RetryError(
                        f"cannot archive failed partial {partial_link.name}: {status}"
                    )
        attempt_value = entry.get("attempt_dir")
        if isinstance(attempt_value, str) and attempt_value:
            attempt_path = Path(attempt_value)
            if attempt_path.is_absolute():
                attempt_path = attempt_path.absolute()
                if (
                    attempt_path.parent == instances_root
                    and attempt_path.is_dir()
                    and not attempt_path.is_symlink()
                ):
                    archived_attempt_path = archive_dir / "docker-logs" / attempt_path.name
                    status = _archive_copy_or_move(attempt_path, archived_attempt_path)
                    archived.append(
                        {"kind": "attempt", "path": attempt_path.name, "status": status}
                    )
                    if status not in ("moved", "copied"):
                        raise RetryError(
                            f"cannot archive failed attempt {attempt_path.name}: {status}"
                        )
        if archived_result_path and archived_attempt_path and reviewer == "claude" and not archived_result_path.is_symlink():
            try:
                payload = json.loads(archived_result_path.read_text(encoding="utf-8"))
                payload = _rewrite_path_prefix(
                    payload, str(attempt_path), str(archived_attempt_path)
                )
                write_json_result(
                    archived_result_path.parent,
                    archived_result_path.name,
                    payload,
                    overwrite=True,
                )
                archived.append(
                    {"kind": "diagnostics", "path": archived_result_path.name, "status": "rewritten"}
                )
            except (OSError, json.JSONDecodeError) as error:
                archived.append(
                    {"kind": "diagnostics", "path": archived_result_path.name, "status": f"error: {error}"}
                )
    try:
        write_json_result(
            archive_dir,
            "retry.json",
            {
                "created_at": datetime.now(timezone.utc).isoformat(),
                "results_dir": str(results_dir),
                "reviewer": reviewer,
                "retry_instances": sorted(retry_ids),
                "base_instances": [entry["instance_id"] for entry in base_summary],
                "archived": archived,
            },
        )
    except OSError as error:
        raise RetryError(f"cannot write retry manifest: {error}") from error
    log(f"Retry: archived {len(retry_instances)} failed sample(s) -> {archive_dir}")
    return retry_instances, base_summary, archive_dir


def _remaining_failures(
    results_dir: Path,
    reviewer: str,
    instance_ids: Optional[set[str]] = None,
) -> Optional[List[Dict[str, Any]]]:
    summary = _read_review_summary(results_dir, reviewer)
    if summary is None:
        return None
    by_id = {entry["instance_id"]: entry for entry in summary}
    failures: List[Dict[str, Any]] = []
    for entry in summary:
        instance_id = entry["instance_id"]
        if instance_ids is not None and instance_id not in instance_ids:
            continue
        result_file = config.find_result_file(results_dir, instance_id)
        if entry.get("status") not in ("ok", "preview") or result_file is None:
            failures.append(entry)
    if instance_ids is not None:
        failures.extend(
            {"instance_id": instance_id, "status": "missing"}
            for instance_id in sorted(instance_ids)
            if instance_id not in by_id
        )
    return failures


def run_review_stage(
    instances: List[ReviewInstance],
    reviewer: str,
    repo_dir: Path,
    results_dir: Path,
    timeout_minutes: int,
    preview: bool,
    concurrency: int = 1,
    ocr_command: str = "ocr",
    max_tools: int = 50,
    base_summary: Optional[List[Dict[str, Any]]] = None,
    instance_eval_hook: Optional[Callable[[str], None]] = None,
) -> List[Dict[str, Any]]:
    """执行评审阶段：逐样本评审并落盘结果文件，返回每条状态摘要。

    并发模型：按 repo 分组，组间最多 concurrency 个并发，组内严格串行
    （同一 repo 共享本地工作区，不能并发）。concurrency<=1 时完全串行。
    """
    results_dir.mkdir(parents=True, exist_ok=True)

    reviewer_env: Dict[str, str] = {}
    codex_home: Optional[Path] = None
    if reviewer == "ocr":
        ocr_reviewer.ensure_ocr_installed(ocr_command)
        ocr_reviewer.check_env(preview)
    elif reviewer == "claude":
        claude_reviewer.ensure_claude_installed()
        if not preview:
            reviewer_env = claude_reviewer.resolve_claude_env()
            log(
                f"Using model={reviewer_env[config.CLAUDE_MODEL_VAR]} "
                f"via {reviewer_env[config.CLAUDE_URL_VAR]}"
            )
    elif reviewer == "codex":
        codex_reviewer.ensure_codex_installed()
        if not preview:
            reviewer_env = codex_reviewer.resolve_codex_env()
            # 生成临时 CODEX_HOME + config.toml（所有实例共享一份）
            codex_home = codex_reviewer.write_codex_config(reviewer_env)
            model_desc = reviewer_env.get(config.CODEX_MODEL_VAR, "(codex default)")
            log(f"Using model={model_desc}")
            log(f"CODEX_HOME = {codex_home}")
    else:
        raise ValueError(f"未知的 reviewer: {reviewer}")

    repo_groups = _group_instances_by_repo(instances)
    effective_concurrency = max(1, min(concurrency, len(repo_groups)))
    log(
        f"Reviewing {len(instances)} instance(s) in {len(repo_groups)} repo group(s), "
        f"concurrency={effective_concurrency}"
    )

    # 线程安全的进度条：每完成一条样本推进 1，tqdm 自动给出已用时 / ETA / 速率
    progress_bar = (
        tqdm(total=len(instances), desc=f"Reviewing[{reviewer}]", unit="inst")
        if tqdm is not None
        else None
    )
    progress_lock = threading.Lock()

    def on_instance_done(instance_id: str) -> None:
        if progress_bar is not None:
            with progress_lock:
                progress_bar.set_postfix_str(instance_id, refresh=False)
                progress_bar.update(1)
        if instance_eval_hook is not None:
            instance_eval_hook(instance_id)

    def review_group(group: List[ReviewInstance]) -> List[Dict[str, Any]]:
        """串行评审同一 repo 的所有样本。"""
        group_summary: List[Dict[str, Any]] = []
        for instance in group:
            group_summary.append(
                _review_one_instance(
                    instance=instance,
                    reviewer=reviewer,
                    repo_dir=repo_dir,
                    results_dir=results_dir,
                    reviewer_env=reviewer_env,
                    timeout_minutes=timeout_minutes,
                    preview=preview,
                    ocr_command=ocr_command,
                    max_tools=max_tools,
                    codex_home=codex_home,
                    on_done=on_instance_done,
                )
            )
        return group_summary

    summary: List[Dict[str, Any]] = []
    try:
        if effective_concurrency == 1:
            for group in repo_groups.values():
                summary.extend(review_group(group))
        else:
            with ThreadPoolExecutor(max_workers=effective_concurrency) as executor:
                futures = {
                    executor.submit(review_group, group): repo
                    for repo, group in repo_groups.items()
                }
                for future in as_completed(futures):
                    repo = futures[future]
                    try:
                        summary.extend(future.result())
                    except Exception as error:  # noqa: BLE001 - 单个 repo 组失败不影响其它组
                        log(f"ERROR reviewing repo group {repo}: {error}")
    finally:
        if progress_bar is not None:
            progress_bar.close()
        # codex：清理临时 CODEX_HOME（codex 会在其中存 sessions/auth/hooks 状态）
        if reviewer == "codex" and codex_home is not None:
            codex_reviewer.cleanup_codex_home(codex_home)

    summary_path = results_dir / f"summary_{reviewer}.json"
    new_summary = sorted(summary, key=lambda item: item["instance_id"])
    if base_summary is not None:
        retried_ids = {item["instance_id"] for item in new_summary}
        previous = {
            entry["instance_id"]: entry
            for entry in base_summary
            if isinstance(entry, dict)
            and isinstance(entry.get("instance_id"), str)
            and entry["instance_id"] not in retried_ids
        }
        summary = sorted(
            list(previous.values()) + new_summary,
            key=lambda item: item["instance_id"],
        )
    else:
        summary = new_summary
    with summary_path.open("w", encoding="utf-8") as handle:
        json.dump(summary, handle, ensure_ascii=False, indent=2)

    current_succeeded = sum(1 for item in new_summary if item.get("status") in ("ok", "preview"))
    succeeded = sum(1 for item in summary if item.get("status") in ("ok", "preview"))
    log(
        f"Review done. current {current_succeeded}/{len(new_summary)} succeeded; "
        f"overall {succeeded}/{len(summary)}. Summary -> {summary_path}"
    )
    return summary


def run_eval_stage(
    instances: List[ReviewInstance],
    reviewer: str,
    results_dir: Path,
    metrics_dir: Path,
    line_k: int,
    limit_for_eval: int | None,
    eval_rounds: int = 1,
    use_deprecated_score: bool = False,
) -> Dict[str, Any]:
    """执行评测阶段：可多轮评测后求平均指标。

    eval_rounds > 1 时，每轮独立调用 judge 并落盘各自的 metrics 文件，
    最后计算各轮 summary 的平均值并额外写一份 metrics_<reviewer>_average.json。
    控制台打印的汇总为平均值。
    """
    log(f"语义裁判模式: {evaluate.judge_mode_description()}")
    if use_deprecated_score:
        log("评分模式: deprecated（旧逐条匹配指标体系，已弃用，将在后续版本移除）")
    else:
        log("评分模式: 文件级语义匹配（准确率 / 召回率 / 平衡分数）")
    if eval_rounds > 1:
        log(f"评测轮数: {eval_rounds}（各轮独立评测后取平均）")

    all_results: List[Dict[str, Any]] = []
    try:
        for round_index in range(eval_rounds):
            if eval_rounds > 1:
                log(f"--- 评测第 {round_index + 1}/{eval_rounds} 轮 ---")
            round_label = f"_round_{round_index + 1}" if eval_rounds > 1 else ""
            result_data = asyncio.run(
                evaluate.evaluate(
                    instances=instances,
                    results_dir=results_dir,
                    reviewer=reviewer,
                    output_dir=metrics_dir,
                    line_k=line_k,
                    limit=limit_for_eval,
                    round_label=round_label,
                    use_deprecated_score=use_deprecated_score,
                    round_index=round_index + 1,
                )
            )
            all_results.append(result_data)

        if eval_rounds == 1:
            evaluate.print_summary(reviewer, all_results[0])
            return all_results[0]

        # 多轮：计算平均 summary 并落盘
        average_summary = _average_summaries([r.get("summary", {}) for r in all_results])
        average_data = {"summary": average_summary, "eval_rounds": eval_rounds}
        avg_path = Path(metrics_dir) / f"metrics_{reviewer}_average.json"
        with avg_path.open("w", encoding="utf-8") as handle:
            json.dump(average_data, handle, ensure_ascii=False, indent=2)
        log(f"多轮平均指标已保存到: {avg_path}")
        _print_average_summary(reviewer, average_summary, eval_rounds, use_deprecated_score)
        return average_data
    finally:
        # Shut the persistent judge loop down after evaluation (idempotent,
        # best-effort).
        evaluate.shutdown_judge_loop()


def _average_summaries(summaries: List[Dict[str, Any]]) -> Dict[str, Any]:
    """对多轮 summary 的数值字段求平均。"""
    if not summaries:
        return {}
    numeric_keys = [
        key for key, value in summaries[0].items() if isinstance(value, (int, float))
    ]
    averaged = {}
    for key in numeric_keys:
        values = [s.get(key, 0) for s in summaries]
        averaged[key] = round(sum(values) / len(values), 4)
    return averaged


def _print_average_summary(
    reviewer: str,
    summary: Dict[str, Any],
    rounds: int,
    use_deprecated_score: bool = False,
) -> None:
    """打印多轮平均汇总。"""
    print("\n" + "=" * 56)
    print(f"评测汇总（{reviewer}）— {rounds} 轮平均"
          + (" [deprecated 评分模式]" if use_deprecated_score else ""))
    print("=" * 56)
    if use_deprecated_score:
        print(f"语义 Precision:  {summary.get('semantic_match_rate')}")
        print(f"语义 Recall:     {summary.get('semantic_recall_rate')}")
        print(f"语义 F1:         {summary.get('semantic_f1')}")
        print(f"行号 Precision:  {summary.get('line_match_rate')}")
        print(f"行号 Recall:     {summary.get('line_recall_rate')}")
        print(f"行号 F1:         {summary.get('line_f1')}")
    else:
        print(f"准确率 (Precision):  {summary.get('file_semantic_match_rate')}")
        print(f"召回率 (Recall):     {summary.get('file_semantic_recall_rate')}")
        print(f"平衡分数:            {summary.get('balanced_score')}")
    print("=" * 56)


def run_pipeline(args) -> int:
    """Run the selected review backend, then evaluate on the host."""
    use_docker = bool(getattr(args, "docker", False))
    retry = bool(getattr(args, "retry", False))
    instances = load_instances(args.dataset, args.limit)
    log(f"Loaded {len(instances)} instance(s) from {args.dataset}")
    if not instances:
        log("No instances to process.")
        return 0

    # Streaming evaluation: for --stage all without --preview, start matching
    # each sample as soon as its review finishes and persist its shard.
    streamer = None
    if args.stage == "all" and not args.preview:
        streamer = evaluate.StreamingEvaluator(
            instances=instances,
            results_dir=args.results_dir,
            reviewer=args.reviewer,
            metrics_dir=args.metrics_dir,
            line_k=args.line_k,
            limit=None,
            use_deprecated_score=args.use_deprecated_score,
        )

    if args.stage in ("all", "review") or retry:
        review_instances = instances
        base_summary = None
        docker_config = None
        docker_metadata = None
        if use_docker:
            args.run_id = config.make_run_id(args.run_id)
            docker_config = docker_runner.DockerReviewConfig.from_args(args)
            if retry:
                docker_metadata = docker_runner.preflight(docker_config)
        elif retry:
            # Check the host reviewer before archiving failed artifacts.
            if args.reviewer == "ocr":
                ocr_reviewer.ensure_ocr_installed(args.ocr_command)
                ocr_reviewer.check_env(args.preview)
            elif args.reviewer == "claude":
                claude_reviewer.ensure_claude_installed()
            else:
                codex_reviewer.ensure_codex_installed()
        if retry:
            review_instances, base_summary, _archive_dir = _prepare_retry(
                instances, args.results_dir, args.reviewer
            )
            if not review_instances:
                log("Retry: no failed samples; nothing to rerun.")

        if review_instances:
            if use_docker:
                docker_kwargs = (
                    {"base_summary": base_summary} if base_summary is not None else {}
                )
                if docker_metadata is not None:
                    docker_kwargs["preflight_metadata"] = docker_metadata
                if streamer is not None:
                    docker_kwargs["on_instance_reviewed"] = streamer.on_instance_reviewed
                review_code = docker_runner.run_review_stage(
                    review_instances,
                    args.results_dir,
                    docker_config,
                    **docker_kwargs,
                )
                if review_code != 0:
                    log("Docker review did not complete; automatic evaluation skipped.")
                    if streamer is not None:
                        streamer.cancel()
                    return review_code
            else:
                os.environ.setdefault("GIT_LFS_SKIP_SMUDGE", "1")
                archive_dir = config.default_snapshot_archive_dir(args.repo_dir)
                preparer = RepoPreparer(repo_dir=args.repo_dir, archive_dir=archive_dir, dataset_path=args.dataset)
                set_active_repo_preparer(preparer)
                try:
                    run_review_stage(
                        instances=review_instances, reviewer=args.reviewer, repo_dir=args.repo_dir,
                        results_dir=args.results_dir, timeout_minutes=args.timeout_minutes,
                        preview=args.preview, concurrency=args.concurrency,
                        ocr_command=args.ocr_command, max_tools=args.max_tools,
                        base_summary=base_summary,
                        instance_eval_hook=(
                            streamer.on_instance_reviewed if streamer is not None else None
                        ),
                    )
                finally:
                    clear_active_repo_preparer()

        if retry:
            failures = _remaining_failures(
                args.results_dir,
                args.reviewer,
                {instance.instance_id for instance in instances},
            )
            if failures is None:
                log(f"ERROR: cannot read summary_{args.reviewer}.json after retry.")
                if streamer is not None:
                    streamer.cancel()
                return 1
            if failures:
                log(
                    f"ERROR: {len(failures)} sample(s) still failed after retry; "
                    "evaluation skipped. Run the same command with --retry again after fixing the failures."
                )
                for entry in failures[:10]:
                    log(f"  failed: {entry.get('instance_id')} ({entry.get('status')})")
                if streamer is not None:
                    streamer.cancel()
                return 1
            log("Retry complete: all selected samples succeeded.")
            if args.stage == "review":
                return 0

    if streamer is not None:
        streamer.wait()

    preview = args.preview
    if args.stage in ("all", "eval") and not (use_docker and preview):
        run_eval_stage(
            instances=instances, reviewer=args.reviewer, results_dir=args.results_dir,
            metrics_dir=args.metrics_dir, line_k=args.line_k, limit_for_eval=None,
            eval_rounds=args.eval_rounds, use_deprecated_score=args.use_deprecated_score,
        )
        if args.stage == "eval":
            evaluate.print_llm_request_statistics()
    elif use_docker and preview:
        log("Preview: evaluation skipped.")
    return 0


def _path_arg(value: str) -> Path:
    return Path(value)


def _positive_int(value: str) -> int:
    """argparse type for integer options that must be positive."""
    number = int(value)
    if number < 1:
        raise argparse.ArgumentTypeError("must be a positive integer")
    return number


def _add_docker_options(parser: argparse.ArgumentParser) -> None:
    """Add the small public Docker surface; internal/test flags stay hidden."""
    parser.add_argument("--cpus", type=float, default=1.0, help="CPU limit per container")
    parser.add_argument("--memory", default="2g", help="Memory limit per container; combined budget <= 50%% of daemon memory")
    parser.add_argument(
        "--image",
        default=os.environ.get("AACR_DOCKER_IMAGE", "aacr-review:latest"),
        help="Review container image (default $AACR_DOCKER_IMAGE or aacr-review:latest)",
    )
    parser.add_argument(
        "--no-docker-repo-cache",
        action="store_true",
        help="Disable the host-side repository cache; every container downloads its own snapshot",
    )


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="pipeline",
        description="统一代码审查评测框架（数据加载 / 执行评审 / 执行评测）",
    )
    subparsers = parser.add_subparsers(dest="command", required=True)

    run_parser = subparsers.add_parser("run", help="运行评审 / 评测流水线")
    run_parser.add_argument(
        "--stage",
        choices=["all", "review", "eval"],
        default="all",
        help="执行哪个阶段：all（评审+评测）/ review（仅评审）/ eval（仅评测）",
    )
    run_parser.add_argument(
        "--reviewer",
        choices=["ocr", "claude", "codex"],
        required=True,
        help="使用哪个评审器",
    )
    run_parser.add_argument(
        "--dataset",
        type=_path_arg,
        required=True,
        help="标准格式数据集（JSONL）路径，如 data/<benchmark>.jsonl",
    )
    run_parser.add_argument(
        "--repo-dir",
        type=_path_arg,
        default=config.DEFAULT_REPO_DIR,
        help="宿主评审的仓库缓存目录，由程序管理；Docker 模式下该目录（及其兄弟 snapshots/ 目录）作为宿主缓存根，容器启动前预热一次并以只读方式挂载进容器",
    )
    run_parser.add_argument(
        "--results-dir",
        type=_path_arg,
        default=None,
        help=argparse.SUPPRESS,  # 高级用法，直接指定目录，绕过 run 机制
    )
    run_parser.add_argument(
        "--run-id",
        default=None,
        help="本次 run 的目录名（如 baseline、v2）；"
        "review 不传则自动用时间戳命名；"
        "eval 阶段必须显式指定（用于定位要评测的 run 目录）",
    )
    run_parser.add_argument(
        "--limit",
        type=_positive_int,
        default=None,
        help="只处理标准数据顺序的前 N 条样本",
    )
    run_parser.add_argument(
        "--ocr-command",
        default="ocr",
        help="OCR 评审器可执行文件路径（默认 ocr）；可指定本地 release 包路径，如 ./ocr-v2.0.0",
    )
    run_parser.add_argument(
        "--max-tools",
        type=int,
        default=50,
        help="OCR 每个文件最大工具调用轮数（默认 50，OCR 最低值为 50）；仅 ocr 评审器有效",
    )
    run_parser.add_argument(
        "--timeout-minutes",
        type=int,
        default=None,
        help="单条样本评审超时（分钟）；默认 30",
    )
    run_parser.add_argument(
        "--concurrency",
        type=int,
        default=1,
        help="评审阶段并发的 repo 组数（默认 1=完全串行）；"
        "按 repo 分组，组间并发、组内串行（同一 repo 共享工作区不能并发）",
    )
    run_parser.add_argument("--line-k", type=int, default=1, help="评测行号匹配容差 k")
    run_parser.add_argument(
        "--eval-rounds",
        type=_positive_int,
        default=1,
        help="评测阶段执行轮数（默认 1）；多轮时各轮独立评测后取数值平均作为最终指标",
    )
    run_parser.add_argument(
        "--use-deprecated-score",
        action="store_true",
        help="使用已弃用的旧指标体系（逐条 line/semantic 匹配的 P/R/F1）；"
        "默认使用文件级语义匹配指标（准确率 / 召回率 / 平衡分数）",
    )
    run_parser.add_argument(
        "--preview",
        action="store_true",
        help="预览模式：只 clone/checkout，不真正调用评审 LLM",
    )

    run_parser.add_argument(
        "--docker",
        action="store_true",
        help="Run review in Docker; evaluation stays on the host; not valid with --stage eval unless --retry is set",
    )
    run_parser.add_argument(
        "--retry",
        action="store_true",
        help="Retry failed samples from an existing --run-id; archive failed logs and keep successful results",
    )
    _add_docker_options(run_parser)
    return parser


def apply_defaults(args: argparse.Namespace) -> None:
    """补齐依赖于 reviewer / dataset 的默认值。

    产物目录采用 run 机制，多次评测互不覆盖：
      results/<benchmark>/<reviewer>/<run_id>/   # 评审结果
      metrics/<benchmark>/<reviewer>/<run_id>/   # 评测指标

    --run-id 一个参数贯穿 review 和 eval：
      - 传了 --run-id：review 创建该目录，eval 读取该目录
      - 不传：review 自动用时间戳命名；eval 阶段必须显式指定
    """
    if args.timeout_minutes is None:
        args.timeout_minutes = 30
    if args.concurrency < 1:
        args.concurrency = 1

    benchmark_name = config.benchmark_name_from_dataset(args.dataset)

    if args.results_dir is None:
        run_id, run_path = _resolve_run_dir(args, benchmark_name)
        if getattr(args, "docker", False) or getattr(args, "retry", False):
            args.run_id = run_id
        args.results_dir = run_path
        args.metrics_dir = config.metrics_run_dir(benchmark_name, args.reviewer, run_id)
    else:
        # --results-dir 显式覆盖：metrics 也放同目录（用户自行管理）
        args.metrics_dir = args.results_dir


def _resolve_run_dir(args: argparse.Namespace, benchmark_name: str) -> tuple:
    """根据 --run-id 和 stage 确定 run 目录，返回 (run_id, run_path)。"""
    has_review = args.stage in ("all", "review")

    if has_review:
        run_id = config.make_run_id(args.run_id)
        run_path = config.run_dir(benchmark_name, args.reviewer, run_id)
        log(f"Run directory: {run_path}")
        if run_path.exists() and not getattr(args, "docker", False) and not getattr(args, "retry", False):
            log(
                "WARNING: run directory exists; selected results and summary "
                "will be overwritten"
            )
        return run_id, run_path

    # 仅 eval 阶段：必须显式指定 --run-id
    if not args.run_id:
        raise SystemExit(
            "仅 eval 阶段时必须通过 --run-id 指定要评测的 run 目录名，"
            "例如：--run-id baseline"
        )
    run_id = args.run_id
    run_path = config.run_dir(benchmark_name, args.reviewer, run_id)
    if not run_path.is_dir():
        raise SystemExit(f"指定的 run 目录不存在: {run_path}")
    log(f"Evaluating run: {run_path}")
    return run_id, run_path


def main(argv: Optional[List[str]] = None) -> int:
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    # 静音 httpx/openai 每次成功请求的 INFO 日志，仅出错时打印
    for noisy in ("httpx", "httpcore", "openai"):
        logging.getLogger(noisy).setLevel(logging.WARNING)

    parser = build_parser()
    args = parser.parse_args(argv)

    if args.command == "run":
        if getattr(args, "retry", False) and not args.run_id:
            parser.error("--retry requires --run-id so the existing run can be located")
        if getattr(args, "retry", False) and args.preview:
            parser.error("--retry cannot be combined with --preview")
        if getattr(args, "docker", False) and args.stage == "eval" and not getattr(args, "retry", False):
            parser.error(
                "--docker only applies to review; use --stage review or --stage all "
                "and run evaluation on the host"
            )
        try:
            apply_defaults(args)
            return run_pipeline(args)
        except (docker_runner.DockerError, RetryError) as error:
            print(f"review error: {error}", file=sys.stderr)
            return 1

    parser.print_help()
    return 1


if __name__ == "__main__":
    sys.exit(main())
