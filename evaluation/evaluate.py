"""评测阶段：把标准参考数据与评审结果逐样本比对，计算评测指标。

默认使用文件级语义匹配指标体系（准确率 / 召回率 / 平衡分数），由 judge 模块的
evaluate_file_level_semantics 完成匹配；传入 --use-deprecated-score 时改用旧
逐条匹配指标体系（path -> side -> line(k) -> semantic 四阶段的 P/R/F1，已弃用）。

裁判模型（LLM as a Judge）与 OCR/Claude 解耦：在 evaluation/.env 用
JUDGE_BASE_URL / JUDGE_API_KEY / JUDGE_MODEL / JUDGE_USE_MOCK 配置，
judge 模块直接读取这些（由 config 统一定义的）变量名，本模块只负责在
import judge 之前加载 .env 使它们就位。

行号统一规则（便于统一比对）：
- 参考：标准格式已是闭区间 [start_line, end_line]。
- Claude：单个 line 作为起始=终止。
- OCR：start_line / end_line 直接作为起始 / 终止。
- Codex：start_line / end_line 直接作为起始 / 终止（与 OCR 同构）。

note（语义比对文本）映射：
- 参考：text
- OCR：content
- Claude：summary + "\n" + failure_scenario
- Codex：summary + "\n" + description
"""
from __future__ import annotations

import hashlib
import json
import logging
import os
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

import config
from schema import ReviewInstance
from typing_extensions import deprecated


_JUDGE_CALL_LOG_LOCK = threading.Lock()
_JUDGE_CALL_LOG_WARNED = False


def _append_judge_call_log(output_dir: Path, events: List[Dict[str, Any]]) -> None:
    """Append per-call judge diagnostics to output_dir/judge_calls.jsonl."""
    global _JUDGE_CALL_LOG_WARNED
    if not events:
        return
    path = Path(output_dir) / "judge_calls.jsonl"
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        lines = "".join(
            json.dumps(event, ensure_ascii=False) + "\n" for event in events
        )
        with _JUDGE_CALL_LOG_LOCK:
            with path.open("a", encoding="utf-8") as handle:
                handle.write(lines)
                handle.flush()
    except Exception as error:
        if not _JUDGE_CALL_LOG_WARNED:
            _JUDGE_CALL_LOG_WARNED = True
            logging.warning(
                "judge_calls.jsonl is not writable (%s); continuing with metrics only.",
                error,
            )


def _judge_prompt_version(use_deprecated_score: bool) -> str:
    if use_deprecated_score:
        return LEGACY_SEMANTIC_PROMPT_VERSION
    return current_file_level_prompt_version()


def _collect_judge_call_events(
    instance_id: str,
    reviewer: str,
    gen_match_records: List[Dict[str, Any]],
    channel: str = "file_level",
) -> List[Dict[str, Any]]:
    """Pop internal judge_call metadata from records and build sidecar events."""
    events: List[Dict[str, Any]] = []
    for record in gen_match_records:
        call = record.pop("judge_call", None)
        if not isinstance(call, dict):
            continue
        events.append({
            "ts": datetime.now(timezone.utc).isoformat(),
            "instance_id": instance_id,
            "reviewer": reviewer,
            "channel": channel,
            "judge_status": record_judge_status(record),
            "judge": call.get("judge", "unknown"),
            "model": call.get("model"),
            "prompt_version": call.get("prompt_version"),
            "prompt_sha256": call.get("prompt_sha256"),
            "prompt_chars": call.get("prompt_chars"),
            "path": record.get("path"),
            "from_line": record.get("from_line"),
            "to_line": record.get("to_line"),
            "candidate_count": call.get("candidate_count"),
            "latency_ms": call.get("latency_ms"),
            "response_chars": call.get("response_chars", 0),
            "attempts": call.get("attempts", 1),
            "retry_count": call.get("retry_count", 0),
            "retry_reasons": call.get("retry_reasons") or [],
            "retry_wait_ms": call.get("retry_wait_ms", 0.0),
            "status_code": call.get("status_code"),
            "error_type": call.get("error_type"),
            "finish_reason": call.get("finish_reason"),
            "refusal_chars": call.get("refusal_chars", 0),
            "prompt_tokens": call.get("prompt_tokens"),
            "completion_tokens": call.get("completion_tokens"),
            "total_tokens": call.get("total_tokens"),
            "response_id": call.get("response_id"),
            "response_model": call.get("response_model"),
            "outcome": call.get("outcome", "unknown"),
            "parse_state": call.get("parse_state"),
            "matched_count": len(record.get("matched_gt_indices") or []),
            "reason_present": bool(record.get("judge_reason")),
            "error": call.get("error"),
        })
    return events


def _bootstrap_judge_env() -> None:
    """在 import judge 之前加载 evaluation/.env，使 JUDGE_* 变量就位。

    必须在 import judge 之前调用：judge 的 USE_MOCK_LLM 与 LLM 客户端在导入时
    就根据环境变量固化，导入后再设置将不再生效。judge 直接读取 config 定义的
    JUDGE_* 变量名，无需再做中间映射。
    """
    try:
        from dotenv import load_dotenv
    except ImportError:
        return
    env_file = config.EVALUATION_DIR / ".env"
    if env_file.exists():
        load_dotenv(env_file)


_bootstrap_judge_env()

# 本地评测核心（在 Judge env 注入之后导入）
from judge import (  # noqa: E402
    LEGACY_SEMANTIC_PROMPT_VERSION,
    USE_MOCK_LLM,
    compute_cr_statistics,
    current_file_level_prompt_version,
    evaluate_comments,
    evaluate_file_level_semantics,
    print_llm_request_statistics,
    record_judge_status,
    run_on_judge_loop,
    shutdown_judge_loop,
)

try:
    from tqdm import tqdm
except ImportError:
    def tqdm(iterable, **kwargs):
        return iterable


def _normalize_line_range(
    from_line: Optional[int], to_line: Optional[int]
) -> Dict[str, Optional[int]]:
    if from_line is None and to_line is None:
        return {"from_line": None, "to_line": None}
    if from_line is None:
        from_line = to_line
    if to_line is None:
        to_line = from_line
    if from_line > to_line:
        from_line, to_line = to_line, from_line
    return {"from_line": from_line, "to_line": to_line}


def build_reference_comments(instance: ReviewInstance) -> List[Dict[str, Any]]:
    """标准参考评论 -> judge 模块需要的比对格式。"""
    comments = []
    for ref in instance.reference_comments:
        line_range = _normalize_line_range(ref.start_line, ref.end_line)
        comments.append(
            {
                "note": ref.text,
                "path": ref.path,
                "side": ref.side,
                "from_line": line_range["from_line"],
                "to_line": line_range["to_line"],
            }
        )
    return comments


def build_target_comments_from_claude(result: Dict[str, Any]) -> List[Dict[str, Any]]:
    """Claude 结果 review_output -> 待评测评论；line 作为起始=终止。"""
    comments = []
    for finding in result.get("review_output", []) or []:
        if not isinstance(finding, dict):
            continue
        summary = (finding.get("summary") or "").strip()
        failure_scenario = (finding.get("failure_scenario") or "").strip()
        note = "\n".join(part for part in [summary, failure_scenario] if part).strip()
        if not note:
            continue
        line_range = _normalize_line_range(finding.get("line"), finding.get("line"))
        comments.append(
            {
                "note": note,
                "path": finding.get("file", ""),
                # 这三个评审系统均面向 diff 右侧（新代码）进行评审，side 硬编码为 "right"
                "side": "right",
                "from_line": line_range["from_line"],
                "to_line": line_range["to_line"],
            }
        )
    return comments


def build_target_comments_from_codex(result: Dict[str, Any]) -> List[Dict[str, Any]]:
    """codex 结果 review_output -> 待评测评论；start_line/end_line 直接用。

    与 Claude 版的差异：note 用 description（而非 failure_scenario）；
    行号读 start_line/end_line 闭区间（而非 line 单值）；severity 忽略（仅存档）。
    """
    comments = []
    for finding in result.get("review_output", []) or []:
        if not isinstance(finding, dict):
            continue
        summary = (finding.get("summary") or "").strip()
        description = (finding.get("description") or "").strip()
        note = "\n".join(part for part in [summary, description] if part).strip()
        if not note:
            continue
        line_range = _normalize_line_range(
            finding.get("start_line"), finding.get("end_line")
        )
        comments.append(
            {
                "note": note,
                "path": finding.get("file", ""),
                # 这三个评审系统均面向 diff 右侧（新代码）进行评审，side 硬编码为 "right"
                "side": "right",
                "from_line": line_range["from_line"],
                "to_line": line_range["to_line"],
            }
        )
    return comments


def build_target_comments_from_ocr(result: Dict[str, Any]) -> List[Dict[str, Any]]:
    """OCR 结果 review.comments -> 待评测评论；start_line/end_line 直接用。"""
    review = result.get("review")
    if not isinstance(review, dict):
        return []
    comments = []
    for finding in review.get("comments", []) or []:
        if not isinstance(finding, dict):
            continue
        note = (finding.get("content") or "").strip()
        if not note:
            continue
        line_range = _normalize_line_range(finding.get("start_line"), finding.get("end_line"))
        comments.append(
            {
                "note": note,
                "path": finding.get("path", ""),
                # 这三个评审系统均面向 diff 右侧（新代码）进行评审，side 硬编码为 "right"
                "side": "right",
                "from_line": line_range["from_line"],
                "to_line": line_range["to_line"],
            }
        )
    return comments


def load_target_comments(
    results_dir: Path, reviewer: str, instance_id: str
) -> Optional[List[Dict[str, Any]]]:
    """按 instance_id 精确定位结果文件并构建待评测评论；缺文件返回 None。"""
    path = config.find_result_file(results_dir, instance_id)
    if path is None:
        return None
    try:
        with path.open("r", encoding="utf-8") as handle:
            result = json.load(handle)
    except (json.JSONDecodeError, OSError) as error:
        logging.warning("跳过无法解析的结果文件 %s: %s", path.name, error)
        return None
    if not isinstance(result, dict):
        logging.warning("跳过结构异常的结果文件（顶层非对象）: %s", path.name)
        return None
    builder = {
        "claude": build_target_comments_from_claude,
        "codex": build_target_comments_from_codex,  # 独立实现，非别名
    }.get(reviewer, build_target_comments_from_ocr)
    return builder(result)


def _extract_usage_from_result(
    results_dir: Path, reviewer: str, instance_id: str,
) -> Optional[Dict[str, Any]]:
    """从结果文件中提取执行用时和 token 消耗量。

    Claude Code: duration_seconds, token_usage.{input_tokens, output_tokens,
                 cache_read_input_tokens, cache_creation_input_tokens}
                 input_tokens 不含缓存，total_input = 三者之和。
    Codex:       duration_seconds, token_usage.{input_tokens, output_tokens,
                 cached_input_tokens (=cache_read_input_tokens), reasoning_output_tokens}
                 input_tokens 已含 cached（OpenAI 口径），不可再叠 cache_read。
                 reasoning tokens 不累加到 total（与 Claude 不可比，仅存档）。
    OCR:         duration_seconds, review.summary.{input_tokens, output_tokens}
    """
    path = config.find_result_file(results_dir, instance_id)
    if path is None:
        return None
    try:
        with path.open("r", encoding="utf-8") as handle:
            data = json.load(handle)
    except (json.JSONDecodeError, OSError):
        return None
    if not isinstance(data, dict):
        return None

    duration = data.get("duration_seconds", 0) or 0

    # claude 与 codex 共用 token_usage 字段命名，但缓存口径相反，必须分提：
    # - Claude（Anthropic 口径）：input_tokens 不含缓存，需把 cache_read +
    #   cache_creation 叠加进来才是完整输入。
    # - Codex（OpenAI 口径）：input_tokens 已含 cached（reviewers/codex.py 把
    #   cached_input_tokens 镜像成了 cache_read_input_tokens 仅作命名对齐），
    #   再加 cache_read 会把整个 cached 重复计一次。
    if reviewer == "claude":
        token_usage = data.get("token_usage") or {}
        input_tokens = (
            (token_usage.get("input_tokens", 0) or 0)
            + (token_usage.get("cache_read_input_tokens", 0) or 0)
            + (token_usage.get("cache_creation_input_tokens", 0) or 0)
        )
        output_tokens = token_usage.get("output_tokens", 0) or 0
    elif reviewer == "codex":
        token_usage = data.get("token_usage") or {}
        input_tokens = token_usage.get("input_tokens", 0) or 0
        output_tokens = token_usage.get("output_tokens", 0) or 0
    else:
        review = data.get("review") or {}
        summary = review.get("summary") or {}
        input_tokens = summary.get("input_tokens", 0) or 0
        output_tokens = summary.get("output_tokens", 0) or 0

    return {
        "duration_seconds": duration,
        "input_tokens": input_tokens,
        "output_tokens": output_tokens,
    }


def _compute_balanced_score(precision: float, recall: float) -> float:
    """准确率与召回率的调和平均（即 F1 公式，新指标体系称平衡分数）。"""
    if (precision + recall) <= 0:
        return 0.0
    return round(2 * precision * recall / (precision + recall), 3)


def _base_summary(stats: Dict[str, Any]) -> Dict[str, Any]:
    """两套指标体系共用的样本量与用量统计字段。"""
    evaluated = stats["evaluated_instances"]
    total_duration = stats.get("total_duration_seconds", 0)
    total_input_tokens = stats.get("total_input_tokens", 0)
    total_output_tokens = stats.get("total_output_tokens", 0)
    return {
        "total_instances": stats["total_instances"],
        "candidate_instances": stats["candidate_instances"],
        "evaluated_instances": evaluated,
        "missing_instances": stats["missing_instances"],
        "expected_notes": stats["expected_notes"],
        "generated_notes": stats["generated_notes"],
        "total_duration_seconds": round(total_duration, 2),
        "avg_duration_seconds": round(total_duration / evaluated, 2) if evaluated else 0,
        "total_input_tokens": total_input_tokens,
        "total_output_tokens": total_output_tokens,
        "total_tokens": total_input_tokens + total_output_tokens,
        "avg_input_tokens": round(total_input_tokens / evaluated) if evaluated else 0,
        "avg_output_tokens": round(total_output_tokens / evaluated) if evaluated else 0,
        "judge_calls": stats.get("judge_calls", 0),
        "judge_retries": stats.get("judge_retries", 0),
        "judge_failed_calls": stats.get("judge_failed_calls", 0),
        "judge_failed_instances": stats.get("judge_failed_instances", 0),
        "judge_failure_types": stats.get("judge_failure_types", {}),
    }


def _compute_summary(stats: Dict[str, Any]) -> Dict[str, Any]:
    """文件级语义匹配指标体系（当前默认）：准确率 / 召回率 / 平衡分数。

    准确率 = 命中了此前未被覆盖 GT 的生成评论数 / 生成评论总数（重复命中不计）；
    召回率 = 被覆盖的 GT 数 / GT 总数（一对多下同一 GT 去重）。
    """
    expected = stats["expected_notes"]
    generated = stats["generated_notes"]
    matched_generated = stats["matched_generated_notes"]
    matched_gt = stats["matched_file_semantic_notes"]
    precision = round(matched_generated / generated, 3) if generated else 0.0
    recall = round(matched_gt / expected, 3) if expected else 0.0

    return {
        **_base_summary(stats),
        "matched_generated_notes": matched_generated,
        "matched_file_semantic_notes": matched_gt,
        "file_semantic_match_rate": precision,
        "file_semantic_recall_rate": recall,
        "balanced_score": _compute_balanced_score(precision, recall),
    }


@deprecated(
    "旧逐条匹配指标体系（语义/行号 P/R/F1），仅在 --use-deprecated-score 时使用，"
    "将在后续版本移除；请改用 _compute_summary"
)
def _compute_summary_deprecated(stats: Dict[str, Any]) -> Dict[str, Any]:
    """Deprecated: 旧逐条匹配指标体系（语义/行号 P/R/F1）。

    仅在 --use-deprecated-score 时使用，将在后续版本移除；新流程用
    _compute_summary（文件级语义匹配指标）。
    """
    expected = stats["expected_notes"]
    generated = stats["generated_notes"]
    sem_p = round(stats["matched_semantic_notes"] / generated, 3) if generated else 0.0
    line_p = round(stats["matched_line_notes"] / generated, 3) if generated else 0.0
    sem_r = round(stats["matched_semantic_notes"] / expected, 3) if expected else 0.0
    line_r = round(stats["matched_line_notes"] / expected, 3) if expected else 0.0

    return {
        **_base_summary(stats),
        "matched_line_notes": stats["matched_line_notes"],
        "matched_semantic_notes": stats["matched_semantic_notes"],
        "semantic_match_rate": sem_p,
        "line_match_rate": line_p,
        "semantic_recall_rate": sem_r,
        "line_recall_rate": line_r,
        "semantic_f1": _compute_balanced_score(sem_p, sem_r),
        "line_f1": _compute_balanced_score(line_p, line_r),
    }


# ---------------------------------------------------------------------------
# Per-instance evaluation shards: match and persist as soon as one review
# finishes; final aggregation replays them in dataset order.
# ---------------------------------------------------------------------------

EVAL_INSTANCE_SCHEMA_VERSION = "eval_instance/v2"


def _file_sha256(path: Path) -> Optional[str]:
    """Hash one result file; unreadable or vanished files return None."""
    try:
        digest = hashlib.sha256()
        with path.open("rb") as handle:
            for chunk in iter(lambda: handle.read(1 << 20), b""):
                digest.update(chunk)
        return digest.hexdigest()
    except OSError:
        return None


def _shard_fingerprint(
    results_dir: Path,
    reviewer: str,
    instance: ReviewInstance,
    line_k: int,
    use_deprecated_score: bool,
) -> Dict[str, Any]:
    """Identity of one shard: judge config plus both sides of the comparison.

    Hashes the reference comments (the ground-truth side) as well as the
    result file, so re-running evaluation against a different or edited
    dataset invalidates the cached shards instead of silently replaying them.
    """
    reference = build_reference_comments(instance)
    reference_bytes = json.dumps(
        reference, ensure_ascii=False, sort_keys=True
    ).encode("utf-8")
    result_file = config.find_result_file(results_dir, instance.instance_id)
    return {
        "reviewer": reviewer,
        "line_k": line_k,
        "score_mode": "deprecated" if use_deprecated_score else "file_semantic",
        "judge_use_mock": bool(USE_MOCK_LLM),
        "judge_model": os.getenv(config.JUDGE_MODEL_VAR, ""),
        "judge_base_url": os.getenv(config.JUDGE_BASE_URL_VAR, ""),
        "judge_prompt_version": _judge_prompt_version(use_deprecated_score),
        # Earlier shards could miss same-file matches for e.g. "./src/app.py".
        "path_normalization": "posix-components-v1",
        "reference_sha256": hashlib.sha256(reference_bytes).hexdigest(),
        "result_sha256": _file_sha256(result_file) if result_file else None,
    }


def _shard_path(output_dir: Path, round_index: int, instance_id: str) -> Path:
    return (
        Path(output_dir)
        / "eval_instances"
        / f"round_{round_index}"
        / f"{config.safe_id(instance_id)}.json"
    )


def _load_cached_shard(
    output_dir: Path,
    round_index: int,
    instance_id: str,
    fingerprint: Dict[str, Any],
) -> Optional[Dict[str, Any]]:
    """Return a persisted shard when its fingerprint still matches, else None."""
    path = _shard_path(output_dir, round_index, instance_id)
    if not path.is_file():
        return None
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError, UnicodeDecodeError):
        return None
    if not isinstance(payload, dict):
        return None
    if payload.get("schema_version") != EVAL_INSTANCE_SCHEMA_VERSION:
        return None
    if payload.get("fingerprint") != fingerprint:
        return None
    shard = payload.get("shard")
    if not isinstance(shard, dict) or shard.get("instance_id") != instance_id:
        return None
    # Failed shards are cached too; evaluate_instance_cached retries only the
    # failed judge calls recorded inside them.
    if not shard.get("missing"):
        required = ("cr_stats", "generated_count", "matched_generated_count", "usage", "entry")
        if any(key not in shard for key in required):
            return None
    return shard


def _persist_shard(
    output_dir: Path,
    round_index: int,
    instance_id: str,
    fingerprint: Dict[str, Any],
    shard: Dict[str, Any],
) -> None:
    """Atomically persist one shard; persistence failures never break evaluation."""
    path = _shard_path(output_dir, round_index, instance_id)
    payload = {
        "schema_version": EVAL_INSTANCE_SCHEMA_VERSION,
        "round": round_index,
        "instance_id": instance_id,
        "fingerprint": fingerprint,
        "shard": shard,
    }
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        temp_path = path.with_name(path.name + ".tmp")
        with temp_path.open("w", encoding="utf-8") as handle:
            json.dump(payload, handle, ensure_ascii=False, indent=2)
        temp_path.replace(path)
    except OSError:
        pass


async def evaluate_instance(
    instance: ReviewInstance,
    results_dir: Path,
    reviewer: str,
    line_k: int = 1,
    use_deprecated_score: bool = False,
    output_dir: Optional[Path] = None,
    cached_shard: Optional[Dict[str, Any]] = None,
) -> Dict[str, Any]:
    """Evaluate one instance and return a self-contained aggregation shard.

    The shard carries raw counters plus the entry serialized after the judge
    wrote its match flags; aggregating shards in dataset order reproduces the
    batch evaluation field by field. When cached_shard is supplied, successful
    cached records are reused and only failed/missing judge calls are retried.
    """
    generated = load_target_comments(results_dir, reviewer, instance.instance_id)
    if generated is None:
        return {"instance_id": instance.instance_id, "missing": True}

    reference = build_reference_comments(instance)
    generated_count = len([c for c in generated if isinstance(c, dict) and c.get("note")])

    gen_match_records: List[Dict[str, Any]] = []
    deprecated_call_records: List[Dict[str, Any]] = []
    matched_generated_count = 0
    cached_records = None
    cached_retry_counts = None
    cached_call_records = None
    if cached_shard:
        if use_deprecated_score:
            cached_call_records = cached_shard.get("deprecated_call_records")
        else:
            cached_entry = cached_shard.get("entry")
            if isinstance(cached_entry, dict):
                cached_records = cached_entry.get("generated_comments")
            cached_retry_counts = cached_shard.get("judge_retry_counts")
    if use_deprecated_score:
        if reference:
            await evaluate_comments(
                reference,
                generated,
                k=line_k,
                call_records=deprecated_call_records,
                cached_call_records=cached_call_records,
            )
    else:
        # 准确率分子由 judge 返回：命中了未被覆盖 GT 的生成评论数（重复命中不计）
        _, matched_generated_count, gen_match_records = (
            await evaluate_file_level_semantics(
                reference,
                generated,
                cached_records=cached_records,
                cached_retry_counts=cached_retry_counts,
            )
        )

    judge_records = deprecated_call_records if use_deprecated_score else gen_match_records
    if use_deprecated_score:
        judge_calls_count = len(deprecated_call_records)
        judge_retry_count = sum(
            int(record.get("retry_count") or 0)
            for record in deprecated_call_records
        )
    else:
        judge_calls_count = sum(
            1 for record in gen_match_records if record.get("_judge_called")
        )
        judge_retry_count = sum(
            int(record.get("_judge_retry_count") or 0)
            for record in gen_match_records
        )
    judge_failed_calls = sum(
        1 for record in judge_records if record_judge_status(record) == "failed"
    )
    judge_failure_types: Dict[str, int] = {}
    for record in judge_records:
        if record_judge_status(record) != "failed":
            continue
        call_meta = record.get("judge_call") or {}
        error_type = call_meta.get("error_type")
        parse_state = call_meta.get("parse_state")
        if error_type == "response_error":
            failure_type = parse_state or "response_error"
        else:
            failure_type = error_type or parse_state or "unknown"
        judge_failure_types[failure_type] = (
            judge_failure_types.get(failure_type, 0) + 1
        )
    judge_retry_counts: List[int] = []
    if not use_deprecated_score:
        for record in gen_match_records:
            judge_retry_counts.append(
                int(record.pop("_judge_retry_count", 0) or 0)
            )
            record.pop("_judge_called", None)
    judge_call_events = _collect_judge_call_events(
        instance.instance_id,
        reviewer,
        judge_records,
        channel="deprecated_semantic" if use_deprecated_score else "file_level",
    )
    if output_dir is not None:
        _append_judge_call_log(output_dir, judge_call_events)

    cr_stats = compute_cr_statistics(reference, generated_count, matched_generated_count)
    usage = _extract_usage_from_result(results_dir, reviewer, instance.instance_id)
    entry: Dict[str, Any] = {
        "instance_id": instance.instance_id,
        "repo": instance.repo,
        "comments": reference,
    }
    if not use_deprecated_score:
        entry["generated_comments"] = gen_match_records
    shard: Dict[str, Any] = {
        "instance_id": instance.instance_id,
        "missing": False,
        "cr_stats": cr_stats,
        "generated_count": generated_count,
        "matched_generated_count": matched_generated_count,
        "judge_calls": judge_calls_count,
        "judge_retries": judge_retry_count,
        "judge_failed_calls": judge_failed_calls,
        "judge_failure_types": judge_failure_types,
        "usage": usage,
        "entry": entry,
    }
    if use_deprecated_score:
        shard["deprecated_call_records"] = deprecated_call_records
    else:
        shard["judge_retry_counts"] = judge_retry_counts
    return shard


async def evaluate_instance_cached(
    instance: ReviewInstance,
    results_dir: Path,
    reviewer: str,
    output_dir: Path,
    round_index: int = 1,
    line_k: int = 1,
    use_deprecated_score: bool = False,
) -> Dict[str, Any]:
    """Evaluate one instance with the shard cache: reuse on fingerprint match."""
    fingerprint = _shard_fingerprint(
        results_dir, reviewer, instance, line_k, use_deprecated_score
    )
    shard = _load_cached_shard(
        output_dir, round_index, instance.instance_id, fingerprint
    )
    if shard is None:
        shard = await evaluate_instance(
            instance, results_dir, reviewer, line_k, use_deprecated_score,
            output_dir=output_dir,
        )
        _persist_shard(
            output_dir, round_index, instance.instance_id, fingerprint, shard
        )
    elif shard.get("judge_failed_calls", 0):
        shard = await evaluate_instance(
            instance, results_dir, reviewer, line_k, use_deprecated_score,
            output_dir=output_dir, cached_shard=shard,
        )
        _persist_shard(
            output_dir, round_index, instance.instance_id, fingerprint, shard
        )
    return shard


async def evaluate(
    instances: List[ReviewInstance],
    results_dir: Path,
    reviewer: str,
    output_dir: Path,
    line_k: int = 1,
    limit: Optional[int] = None,
    round_label: str = "",
    use_deprecated_score: bool = False,
    round_index: int = 1,
) -> Dict[str, Any]:
    """对某个评审器的结果目录计算评测指标，返回并落盘结果数据。

    round_label: 多轮评测时传入如 "_round_1" 用于区分文件名；单轮为空串。
    round_index: Shard-cache round number (1-based). Streaming evaluation
        pre-warms round 1 shards; aggregation here skips the judge calls
        for shards whose fingerprints still match.
    use_deprecated_score: True 时使用旧逐条匹配指标体系（已弃用）；
        默认 False，使用文件级语义匹配指标体系（准确率/召回率/平衡分数）。
    """
    if not Path(results_dir).is_dir():
        raise FileNotFoundError(f"结果目录不存在: {results_dir}")
    Path(output_dir).mkdir(parents=True, exist_ok=True)

    candidate = instances[:limit] if limit is not None else instances

    stats: Dict[str, Any] = {
        "total_instances": len(instances),
        "candidate_instances": len(candidate),
        "evaluated_instances": 0,
        "missing_instances": 0,
        "expected_notes": 0,
        "generated_notes": 0,
        "matched_line_notes": 0,
        "matched_semantic_notes": 0,
        "matched_file_semantic_notes": 0,
        "matched_generated_notes": 0,
        "total_duration_seconds": 0.0,
        "total_input_tokens": 0,
        "total_output_tokens": 0,
        "judge_calls": 0,
        "judge_retries": 0,
        "judge_failed_calls": 0,
        "judge_failed_instances": 0,
        "judge_failure_types": {},
    }
    eval_results: List[Dict[str, Any]] = []
    missing_ids: List[str] = []

    for instance in tqdm(candidate, desc=f"评估 {reviewer}", unit="inst"):
        # Per-instance shards: streamed pre-warmed shards hit the cache here,
        # the rest are computed inline. Accumulation stays in dataset order
        # so float summation matches the batch evaluation bit for bit.
        shard = await evaluate_instance_cached(
            instance,
            results_dir,
            reviewer,
            output_dir,
            round_index=round_index,
            line_k=line_k,
            use_deprecated_score=use_deprecated_score,
        )
        if shard.get("missing"):
            missing_ids.append(instance.instance_id)
            continue

        cr_stats = shard["cr_stats"]
        stats["evaluated_instances"] += 1
        stats["expected_notes"] += cr_stats["expected_notes"]
        stats["generated_notes"] += shard["generated_count"]
        if use_deprecated_score:
            stats["matched_line_notes"] += cr_stats["line_match_count"]
            stats["matched_semantic_notes"] += cr_stats["semantic_match_count"]
        else:
            stats["matched_file_semantic_notes"] += cr_stats[
                "file_semantic_match_count"
            ]
            stats["matched_generated_notes"] += shard["matched_generated_count"]
        stats["judge_calls"] += shard.get("judge_calls", 0)
        stats["judge_retries"] += shard.get("judge_retries", 0)
        failed_calls = shard.get("judge_failed_calls", 0)
        stats["judge_failed_calls"] += failed_calls
        if failed_calls:
            stats["judge_failed_instances"] += 1
        for failure_type, count in (shard.get("judge_failure_types") or {}).items():
            stats["judge_failure_types"][failure_type] = (
                stats["judge_failure_types"].get(failure_type, 0) + count
            )

        # 累计执行用时和 token 消耗
        usage = shard.get("usage")
        if usage:
            stats["total_duration_seconds"] += usage["duration_seconds"]
            stats["total_input_tokens"] += usage["input_tokens"]
            stats["total_output_tokens"] += usage["output_tokens"]

        eval_results.append(shard["entry"])

    stats["missing_instances"] = len(missing_ids)
    if missing_ids:
        logging.info(
            "[%s] 候选 %d 条中有 %d 条在结果目录无对应文件（已跳过，不计入指标）",
            reviewer,
            len(candidate),
            len(missing_ids),
        )

    summary = (
        _compute_summary_deprecated(stats)
        if use_deprecated_score
        else _compute_summary(stats)
    )
    result_data = {
        "ex_info": {
            "start_time": datetime.now().isoformat(),
            "results_dir": str(results_dir),
            "reviewer": reviewer,
            "line_k": line_k,
            "limit": limit,
            "score_mode": "deprecated" if use_deprecated_score else "file_semantic",
            "judge_prompt_version": _judge_prompt_version(use_deprecated_score),
            "missing_instance_ids": missing_ids,
        },
        "summary": summary,
        "eval_res": eval_results,
    }

    timestamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    out_path = Path(output_dir) / f"metrics_{reviewer}_{timestamp}{round_label}.json"
    with out_path.open("w", encoding="utf-8") as handle:
        json.dump(result_data, handle, ensure_ascii=False, indent=2)
    print(f"\n评测结果已保存到: {out_path}")
    return result_data


class StreamingEvaluator:
    """Evaluate instances while their reviews are still running.

    Review threads call on_instance_reviewed as each sample finishes; the
    evaluator submits that instance's evaluate_instance_cached coroutine to
    the persistent judge loop (never blocking the review thread) and the
    shard is persisted immediately. The final evaluate() call in
    run_eval_stage then hits these shards, skipping the corresponding judge
    calls; the aggregated metrics are field-for-field identical to a plain
    batch evaluation.
    """

    def __init__(
        self,
        instances: List[ReviewInstance],
        results_dir: Path,
        reviewer: str,
        metrics_dir: Path,
        line_k: int = 1,
        limit: Optional[int] = None,
        use_deprecated_score: bool = False,
    ) -> None:
        self._candidate = instances[:limit] if limit is not None else instances
        self._by_id = {item.instance_id: item for item in self._candidate}
        self._results_dir = Path(results_dir)
        self._reviewer = reviewer
        self._output_dir = Path(metrics_dir)
        self._line_k = line_k
        self._use_deprecated_score = use_deprecated_score
        self._lock = threading.Lock()
        self._submitted: set = set()
        self._futures: List = []
        self._cancelled = False

    def on_instance_reviewed(self, instance_id: str) -> None:
        """Submit-only completion hook: never blocks the review worker thread."""
        with self._lock:
            if self._cancelled or instance_id in self._submitted:
                return
            if instance_id not in self._by_id:
                return
            self._submitted.add(instance_id)
            instance = self._by_id[instance_id]
        future = run_on_judge_loop(
            lambda instance=instance: evaluate_instance_cached(
                instance,
                self._results_dir,
                self._reviewer,
                self._output_dir,
                round_index=1,
                line_k=self._line_k,
                use_deprecated_score=self._use_deprecated_score,
            )
        )
        with self._lock:
            if self._cancelled:
                return
            self._futures.append(future)

    def cancel(self) -> None:
        """Stop accepting new submissions.

        In the current call topology the caller returns (and the process
        exits) right after cancel(), so coroutines still in flight are
        abandoned when the daemon judge thread dies; only shards already
        persisted atomically remain valid for a later aggregation.
        """
        with self._lock:
            self._cancelled = True

    def wait(self) -> int:
        """Wait for every submitted evaluation to finish; return failure count."""
        with self._lock:
            futures = list(self._futures)
        total = len(futures)
        print(f"流式评测: 排空 {total} 个在途的逐样本评测", flush=True)
        errors = 0
        completed = 0
        last_report = time.monotonic()
        for future in futures:
            try:
                future.result()
            except Exception:  # noqa: BLE001 - aggregation recomputes failures
                errors += 1
            completed += 1
            now = time.monotonic()
            if total > 10 and now - last_report >= 60:
                print(
                    f"流式评测进度: {completed}/{total} 完成", flush=True
                )
                last_report = now
        if errors:
            logging.warning(
                "[%s] 流式评测有 %d 条样本异常完成，聚合阶段将重新计算",
                self._reviewer,
                errors,
            )
        return errors


def print_summary(reviewer: str, result_data: Dict[str, Any]) -> None:
    summary = result_data.get("summary", {})
    score_mode = result_data.get("ex_info", {}).get("score_mode", "file_semantic")
    deprecated = score_mode == "deprecated"
    print("\n" + "=" * 56)
    print(f"评测汇总（{reviewer}）" + (" [deprecated 评分模式]" if deprecated else ""))
    print("=" * 56)
    print(f"数据集总样本 (total_instances):     {summary.get('total_instances')}")
    print(f"候选样本数   (candidate_instances): {summary.get('candidate_instances')}")
    print(f"实际评测样本 (evaluated_instances): {summary.get('evaluated_instances')}")
    print(f"缺失样本数   (missing_instances):   {summary.get('missing_instances')}")
    print(f"参考评论总数 (expected_notes):      {summary.get('expected_notes')}")
    print(f"生成评论总数 (generated_notes):     {summary.get('generated_notes')}")
    print("-" * 56)
    if deprecated:
        print(f"语义匹配数:                         {summary.get('matched_semantic_notes')}")
        print(f"行号匹配数:                         {summary.get('matched_line_notes')}")
        print("-" * 56)
        print(f"语义 Precision:  {summary.get('semantic_match_rate')}")
        print(f"语义 Recall:     {summary.get('semantic_recall_rate')}")
        print(f"语义 F1:         {summary.get('semantic_f1')}")
        print(f"行号 Precision:  {summary.get('line_match_rate')}")
        print(f"行号 Recall:     {summary.get('line_recall_rate')}")
        print(f"行号 F1:         {summary.get('line_f1')}")
    else:
        print(f"命中生成评论数 (precision 分子):    {summary.get('matched_generated_notes')}")
        print(f"被覆盖参考评论数 (recall 分子):     {summary.get('matched_file_semantic_notes')}")
        print("-" * 56)
        print(f"准确率 (Precision):  {summary.get('file_semantic_match_rate')}")
        print(f"召回率 (Recall):     {summary.get('file_semantic_recall_rate')}")
        print(f"平衡分数:            {summary.get('balanced_score')}")
    print("-" * 56)
    total_dur = summary.get("total_duration_seconds", 0)
    avg_dur = summary.get("avg_duration_seconds", 0)
    print(f"总执行用时:      {total_dur}s ({total_dur/60:.1f}min)")
    print(f"平均执行用时:    {avg_dur}s ({avg_dur/60:.1f}min)")
    print(f"总输入 token:    {summary.get('total_input_tokens', 0):,}")
    print(f"总输出 token:    {summary.get('total_output_tokens', 0):,}")
    print(f"总 token:        {summary.get('total_tokens', 0):,}")
    print(f"平均输入 token:  {summary.get('avg_input_tokens', 0):,}")
    print(f"平均输出 token:  {summary.get('avg_output_tokens', 0):,}")
    print("-" * 56)
    print(
        f"judge 调用数: {summary.get('judge_calls', 0)}"
        f"（重试次数 {summary.get('judge_retries', 0)}）"
    )
    print(
        f"judge 失败条目: {summary.get('judge_failed_calls', 0)}"
        f"（涉及样本 {summary.get('judge_failed_instances', 0)}）"
    )
    failure_types = summary.get("judge_failure_types") or {}
    if failure_types:
        print(f"judge 失败类型: {failure_types}")
    print("=" * 56)


def judge_mode_description() -> str:
    if USE_MOCK_LLM:
        return "Mock（本地相似度）"
    return f"LLM（真实裁判模型）| 模型: {os.getenv(config.JUDGE_MODEL_VAR, '')}"