"""评测核心：参考评论与生成评论的匹配 + 指标统计 + 语义判定。

本模块自包含，不依赖框架外的任何资源。语义匹配支持两种模式：
- LLM 模式：调用裁判模型判断评论是否表达同一关注点 / 建议；
- Mock 模式：用本地文本相似度近似（零依赖、零成本，仅用于流程验证）。

配置变量名统一由 config 提供（JUDGE_BASE_URL / JUDGE_API_KEY / JUDGE_MODEL /
JUDGE_USE_MOCK），本模块直接读取，不再经过中间映射：
  JUDGE_USE_MOCK=true 或缺少 JUDGE_API_KEY  -> Mock 模式
  否则                                       -> LLM 模式（JUDGE_BASE_URL / JUDGE_API_KEY / JUDGE_MODEL）

两条匹配通道：
- evaluate_file_level_semantics（当前默认）：按文件分组，每条生成评论打包同文件
  全部参考评论调用一次裁判模型判断覆盖关系，支持一对多。
- evaluate_comments（Deprecated）：path -> side -> line(k) -> semantic 四阶段
  逐条匹配，仅在 --use-deprecated-score 时使用。
"""
from __future__ import annotations

import asyncio
import concurrent.futures
import difflib
import hashlib
import json
import logging
import math
import os
import re
import threading
import time
import weakref
from collections import defaultdict
from pathlib import PurePosixPath
from typing import Any, Dict, List, Optional

from typing_extensions import deprecated

import config

# 缺少 JUDGE_API_KEY 时自动启用本地 Mock 语义匹配，便于零配置验证流程
USE_MOCK_LLM = (
    os.getenv(config.JUDGE_USE_MOCK_VAR, "").lower() == "true"
    or not os.getenv(config.JUDGE_API_KEY_VAR)
)

# 语义匹配请求计数（含 Mock 与 LLM）
llm_request_count = 0

# 文件级匹配通道用 asyncio.gather 并发调用裁判模型，限制并发避免突发打满；
# 并发度由 JUDGE_CONCURRENCY 配置（默认 3），非法值回退默认
def _judge_concurrency() -> int:
    try:
        return max(1, int(os.getenv(config.JUDGE_CONCURRENCY_VAR, "3")))
    except ValueError:
        return 3


class _LoopResources:
    """Per-event-loop judge resources: semaphore plus cached LLM client.

    asyncio primitives and AsyncOpenAI/httpx clients bind to the event loop
    they first run on. Sharing them across loops (one asyncio.run per eval
    round, or the persistent judge loop below) raises "is bound to a
    different event loop". Keying resources by the running loop keeps every
    loop independent and lets each round create its own.
    """

    __slots__ = ("semaphore", "client")

    def __init__(self) -> None:
        self.semaphore = asyncio.Semaphore(_judge_concurrency())
        self.client = None


_loop_resources_map: "weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, _LoopResources]" = (
    weakref.WeakKeyDictionary()
)


def _loop_resources() -> _LoopResources:
    loop = asyncio.get_running_loop()
    resources = _loop_resources_map.get(loop)
    if resources is None:
        resources = _LoopResources()
        _loop_resources_map[loop] = resources
    return resources


def _judge_request_timeout() -> Optional[float]:
    raw = os.getenv(config.JUDGE_REQUEST_TIMEOUT_SECONDS_VAR, "").strip()
    if not raw:
        return None
    try:
        value = float(raw)
    except ValueError:
        return None
    return value if math.isfinite(value) and value > 0 else None


# LLM 客户端延迟初始化，避免 Mock 模式下强依赖网络配置
def _get_llm_client():
    resources = _loop_resources()
    if resources.client is None:
        from openai import AsyncOpenAI

        timeout = _judge_request_timeout()
        client_kwargs: Dict[str, Any] = {
            "base_url": os.getenv(config.JUDGE_BASE_URL_VAR),
            "api_key": os.getenv(config.JUDGE_API_KEY_VAR),
            # Retries are owned by _run_judge_request so each attempt is logged
            # and classified by status code; disable the SDK's hidden retry loop.
            "max_retries": 0,
        }
        if timeout is not None:
            client_kwargs["timeout"] = timeout
        resources.client = AsyncOpenAI(**client_kwargs)
    return resources.client


# Persistent judge event loop: streaming evaluation submits coroutines from
# review threads, so per-instance evaluation never needs a fresh loop.
_judge_loop: Optional[asyncio.AbstractEventLoop] = None
_judge_loop_thread: Optional[threading.Thread] = None
_judge_loop_lock = threading.Lock()


def _ensure_judge_loop() -> asyncio.AbstractEventLoop:
    """Create the persistent judge event loop once, in a daemon thread."""
    global _judge_loop, _judge_loop_thread
    with _judge_loop_lock:
        if _judge_loop is None or _judge_loop.is_closed():
            loop = asyncio.new_event_loop()
            thread = threading.Thread(
                target=loop.run_forever, name="aacr-judge-loop", daemon=True
            )
            thread.start()
            _judge_loop = loop
            _judge_loop_thread = thread
        return _judge_loop


def run_on_judge_loop(coro_factory) -> "concurrent.futures.Future":
    """Schedule a coroutine factory on the persistent judge loop.

    Callable from any thread (including review worker threads); the returned
    future never blocks the caller unless it is explicitly awaited.
    """
    loop = _ensure_judge_loop()
    return asyncio.run_coroutine_threadsafe(coro_factory(), loop)


def shutdown_judge_loop(timeout: float = 10.0) -> None:
    """Best-effort shutdown of the persistent judge loop; never raises.

    Call only after every submitted future has been resolved; pending
    submissions would otherwise be abandoned mid-flight.
    """
    global _judge_loop, _judge_loop_thread
    with _judge_loop_lock:
        loop = _judge_loop
        thread = _judge_loop_thread
        _judge_loop = None
        _judge_loop_thread = None
    if loop is None or loop.is_closed():
        return
    try:
        future = asyncio.run_coroutine_threadsafe(loop.shutdown_asyncgens(), loop)
        future.result(timeout)
    except Exception:
        pass
    loop.call_soon_threadsafe(loop.stop)
    # Bounded join plus close so repeated shutdown/recreate cycles do not
    # leak selector file descriptors or leave open loops behind.
    if thread is not None and thread.is_alive():
        thread.join(timeout=timeout)
    try:
        loop.close()
    except Exception:
        pass


def _mock_semantic_match(reference_note: str, generated_note: str) -> bool:
    """本地近似语义匹配：综合序列相似度与词汇重叠度，不依赖外部 LLM。"""
    sequence_ratio = difflib.SequenceMatcher(
        None, reference_note.lower(), generated_note.lower()
    ).ratio()

    reference_words = set(re.findall(r"[a-zA-Z_]{3,}", reference_note.lower()))
    generated_words = set(re.findall(r"[a-zA-Z_]{3,}", generated_note.lower()))
    if reference_words and generated_words:
        jaccard = len(reference_words & generated_words) / len(reference_words | generated_words)
    else:
        jaccard = 0.0

    return sequence_ratio >= 0.4 or jaccard >= 0.3


@deprecated(
    "旧逐条匹配通道的判定函数，仅在 --use-deprecated-score 时使用；"
    "文件级通道用 match_llm_file_level"
)
async def match_semantic(reference_note: str, generated_note: str) -> Dict[str, Any]:
    """判断两条评论是否表达相同的关注点或建议。

    Deprecated: 旧逐条匹配通道的判定函数，仅被 evaluate_comments 使用；
    文件级通道的判定见 match_llm_file_level。
    """
    global llm_request_count
    llm_request_count += 1

    if USE_MOCK_LLM:
        is_similar = _mock_semantic_match(reference_note, generated_note)
        reason_text = f"[mock] matched={is_similar}"
        return {
            "is_similar": is_similar,
            "reason": reason_text,
            "judge_call": {
                "judge": "mock",
                "model": "mock",
                "prompt_version": None,
                "latency_ms": None,
                "response_chars": len(reason_text),
                "attempts": 1,
                "retry_count": 0,
                "retry_reasons": [],
                "retry_wait_ms": 0.0,
                "status_code": None,
                "error_type": None,
                "outcome": "matched" if is_similar else "no_match",
                "parse_state": "mock",
                "matched_count": 1 if is_similar else 0,
                "candidate_count": 1,
                "error": None,
            },
        }

    prompt = (
        "-Role-\n"
        "You are an expert code reviewer assistant specialized in analyzing and "
        "comparing code review comments.\n\n"
        "-Task-\n"
        "Determine whether two given review comments express the same concern or "
        "suggestion. Ignore differences in wording, tone, or formatting—focus solely "
        "on semantic equivalence of the underlying issue. If the core intent and "
        'technical substance are identical, answer "yes"; otherwise, answer "no".\n\n'
        f"Review Comment 1:\n{reference_note}\n\n"
        f"Review Comment 2:\n{generated_note}\n\n"
        "-Task-\n"
        "Determine whether the two review comments given above express the same concern or "
        "suggestion. Ignore differences in wording, tone, or formatting—focus "
        "solely on semantic equivalence of the underlying issue. If the core intent and "
        'technical substance are identical, answer "yes"; otherwise, answer "no".\n\n'
        "Your answer:"
    )

    judge_model = os.getenv(config.JUDGE_MODEL_VAR, "multiline_judge_model")
    prompt_sha256 = hashlib.sha256(
        prompt.encode("utf-8", errors="surrogatepass")
    ).hexdigest()

    def _call_meta(**overrides: Any) -> Dict[str, Any]:
        base = {
            "judge": "llm",
            "model": judge_model,
            "prompt_version": LEGACY_SEMANTIC_PROMPT_VERSION,
            "prompt_sha256": prompt_sha256,
            "prompt_chars": len(prompt),
            "latency_ms": None,
            "response_chars": 0,
            "attempts": 1,
            "retry_count": 0,
            "retry_reasons": [],
            "retry_wait_ms": 0.0,
            "status_code": None,
            "error_type": None,
            "finish_reason": None,
            "refusal_chars": 0,
            "prompt_tokens": None,
            "completion_tokens": None,
            "total_tokens": None,
            "response_id": None,
            "response_model": None,
            "outcome": "error",
            "parse_state": None,
            "matched_count": 0,
            "candidate_count": 1,
            "error": None,
        }
        base.update(overrides)
        return base

    request: Dict[str, Any] = {
        "model": judge_model,
        "messages": [{"role": "user", "content": prompt}],
        "temperature": 0.7,
        "max_tokens": 40000,
        "top_p": 0.95,
        "extra_body": {"chat_template_kwargs": {"enable_thinking": False}},
    }

    async def _call():
        return await _get_llm_client().chat.completions.create(**request)

    def _parse(_response, result_text: str) -> Dict[str, Any]:
        if not result_text:
            return {
                "ok": False,
                "parse_state": "empty_response",
                "error": "empty judge response",
            }
        return {
            "ok": True,
            "value": result_text.lower(),
            "parse_state": "parsed_text",
            "outcome": "parsed",
        }

    try:
        result = await _run_judge_request(_call, _parse, _retry_settings())
    except JudgeError as error:
        meta = _call_meta(**error.meta)
        logging.warning("裁判模型调用失败（重试耗尽，按不相似继续）: %s", error)
        return {
            "is_similar": False,
            "reason": f"judge failed: {error}",
            "judge_failed": True,
            "judge_call": meta,
        }
    except Exception as error:  # noqa: BLE001 - keep evaluation running
        error_text = _safe_error_text(error)
        meta = _call_meta(outcome="error", parse_state="error", error=error_text)
        logging.warning("裁判模型调用异常（按不相似继续）: %s", error_text)
        return {
            "is_similar": False,
            "reason": f"judge failed: {error_text}",
            "judge_failed": True,
            "judge_call": meta,
        }
    result_text = result["value"]
    is_similar = (
        "yes" in result_text
        or "similar" in result_text
        or "same" in result_text
        or "identical" in result_text
        or "equivalent" in result_text
    ) and ("no" not in result_text.split("yes")[0] if "yes" in result_text else True)
    success_meta = dict(result["meta"])
    success_meta["outcome"] = "matched" if is_similar else "no_match"
    success_meta["matched_count"] = 1 if is_similar else 0
    meta = _call_meta(**success_meta)
    return {"is_similar": is_similar, "reason": result_text, "judge_call": meta}


def diff_location_is_same(
    from_line1: int, from_line2: int, to_line1: int, to_line2: int, k: int = 1
) -> bool:
    """判断两个行号范围是否重叠，或最小距离在 k 范围内。"""
    has_overlap = not (from_line1 > to_line2 or from_line2 < to_line1)
    if has_overlap:
        min_distance = 0
    else:
        min_distance = min(abs(from_line1 - to_line2), abs(from_line2 - to_line1))
    return min_distance <= k


def _normalize_path(path: str) -> str:
    """Compare repo paths lexically, preserving case, dotfiles and parent segments."""
    if not path:
        return ""
    path = path.replace("\\/", "/").replace("\\", "/")
    normalized = str(PurePosixPath(path))
    return "" if normalized == "." else normalized


def _strip_thinking_tags(text: str) -> str:
    """去除评论中的思考过程标签（如 <details>...</details>）。"""
    if not text:
        return ""
    cleaned = re.sub(r"<details>.*?</details>", "", text, flags=re.DOTALL)
    cleaned = re.sub(r"\n{3,}", "\n\n", cleaned)
    return cleaned.strip()


@deprecated(
    "旧逐条匹配通道，仅在 --use-deprecated-score 时使用，将在后续版本移除；"
    "请改用 evaluate_file_level_semantics"
)
async def evaluate_comments(
    reference_comments: List[Dict[str, Any]],
    generated_comments: List[Dict[str, Any]],
    k: int = 1,
    call_records: Optional[List[Dict[str, Any]]] = None,
    cached_call_records: Optional[List[Dict[str, Any]]] = None,
) -> List[Dict[str, Any]]:
    """对单个样本的参考评论逐条评测。

    Deprecated: 旧逐条匹配通道，仅在 --use-deprecated-score 时使用，将在后续
    版本移除；当前默认使用 evaluate_file_level_semantics。

    遍历每条参考评论，在生成评论中按 path -> side -> line(k) -> semantic 依次过滤，
    原地写入参考评论的 line_match / semantic_match / matched_note 字段。

    去重：每条生成评论最多被行号匹配一次、语义匹配一次。
    """
    matched_gen_ids_by_line: set = set()
    matched_gen_ids_by_semantic: set = set()
    cached_decisions: Dict[tuple, Dict[str, Any]] = {}
    for record in cached_call_records or []:
        if not isinstance(record, dict) or record_judge_status(record) != "success":
            continue
        ref_index = record.get("ref_index")
        gen_index = record.get("gen_index")
        if (
            isinstance(ref_index, int)
            and not isinstance(ref_index, bool)
            and isinstance(gen_index, int)
            and not isinstance(gen_index, bool)
            and "is_similar" in record
        ):
            cached_decisions[(ref_index, gen_index)] = record

    for ref_index, ref_comment in enumerate(reference_comments):
        if not isinstance(ref_comment, dict):
            continue
        # 本通道产出的字段由本通道初始化（含无 note 被跳过的评论），构造器不预置
        ref_comment["line_match"] = False
        ref_comment["semantic_match"] = False
        ref_comment["matched_note"] = ""
        ref_note = ref_comment.get("note", "")
        if not ref_note:
            continue
        ref_note_cleaned = _strip_thinking_tags(ref_note)
        if not ref_note_cleaned:
            continue

        ref_path = _normalize_path(ref_comment.get("path", ""))
        ref_side = ref_comment.get("side")
        ref_from_line = ref_comment.get("from_line")
        ref_to_line = ref_comment.get("to_line")

        line_matched = False
        semantic_matched = False
        matched_note_text = ""

        for gen_idx, gen_comment in enumerate(generated_comments):
            if not isinstance(gen_comment, dict):
                continue
            gen_note = gen_comment.get("note", "")
            if not gen_note:
                continue
            gen_note_cleaned = _strip_thinking_tags(gen_note)
            if not gen_note_cleaned:
                continue

            gen_path = _normalize_path(gen_comment.get("path", ""))
            gen_side = gen_comment.get("side")
            gen_from_line = gen_comment.get("from_line")
            gen_to_line = gen_comment.get("to_line")

            # 阶段 1：文件路径匹配
            if ref_path and gen_path and ref_path != gen_path:
                continue

            # 阶段 2：side 匹配
            if ref_side is not None and gen_side is not None and ref_side != gen_side:
                continue

            # 阶段 3：行号匹配 line(k)
            if all(x is not None for x in [ref_from_line, ref_to_line, gen_from_line, gen_to_line]):
                if not diff_location_is_same(
                    ref_from_line, ref_to_line, gen_from_line, gen_to_line, k
                ):
                    continue

            # 行号匹配成功（一条生成评论只能贡献一次行号匹配）
            if not line_matched and gen_idx not in matched_gen_ids_by_line:
                line_matched = True
                matched_gen_ids_by_line.add(gen_idx)

            # 已被语义匹配过的生成评论跳过
            if gen_idx in matched_gen_ids_by_semantic:
                continue

            # 阶段 4：语义匹配
            cached_candidate = cached_decisions.get((ref_index, gen_idx))
            if cached_candidate is not None:
                is_similar = bool(cached_candidate.get("is_similar", False))
                reason_text = str(cached_candidate.get("judge_reason", ""))
                if call_records is not None:
                    call_records.append({
                        "path": ref_comment.get("path", ""),
                        "from_line": ref_from_line,
                        "to_line": ref_to_line,
                        "ref_index": ref_index,
                        "gen_index": gen_idx,
                        "is_similar": is_similar,
                        "matched_gt_indices": [ref_index] if is_similar else [],
                        "judge_reason": reason_text,
                        "retry_count": int(
                            cached_candidate.get("retry_count") or 0
                        ),
                        "judge_status": "success",
                    })
            else:
                similarity = await match_semantic(ref_note_cleaned, gen_note_cleaned)
                is_similar = bool(similarity.get("is_similar", False))
                reason_text = str(similarity.get("reason", ""))
                if call_records is not None:
                    call_meta = similarity.get("judge_call")
                    call_record = {
                        "path": ref_comment.get("path", ""),
                        "from_line": ref_from_line,
                        "to_line": ref_to_line,
                        "ref_index": ref_index,
                        "gen_index": gen_idx,
                        "is_similar": is_similar,
                        "matched_gt_indices": [ref_index] if is_similar else [],
                        "judge_reason": reason_text,
                        "retry_count": int(
                            (call_meta or {}).get("retry_count") or 0
                        ),
                        "judge_status": (
                            "failed"
                            if similarity.get("judge_failed")
                            else "success"
                        ),
                    }
                    if isinstance(call_meta, dict):
                        call_record["judge_call"] = call_meta
                    call_records.append(call_record)
            if is_similar:
                semantic_matched = True
                matched_note_text = gen_note
                matched_gen_ids_by_semantic.add(gen_idx)
                break

        ref_comment["line_match"] = line_matched
        ref_comment["semantic_match"] = semantic_matched
        ref_comment["matched_note"] = matched_note_text

    return reference_comments


def _openai_response_meta(response: Any) -> Dict[str, Any]:
    """Extract standard OpenAI Chat Completions response metadata.

    Only fields defined by the standard response schema are kept. Custom
    provider/gateway extensions are ignored so call logs stay portable.
    """
    def _get(obj: Any, key: str) -> Any:
        if isinstance(obj, dict):
            return obj.get(key)
        return getattr(obj, key, None)

    choices = _get(response, "choices")
    choice = choices[0] if isinstance(choices, (list, tuple)) and choices else None
    message = _get(choice, "message") if choice is not None else None
    usage = _get(response, "usage")
    refusal = _get(message, "refusal") if message is not None else None
    finish_reason = _get(choice, "finish_reason") if choice is not None else None
    response_id = _get(response, "id")
    response_model = _get(response, "model")

    def _count(value: Any) -> Optional[int]:
        if isinstance(value, int) and not isinstance(value, bool) and value >= 0:
            return value
        return None

    return {
        "response_id": response_id if isinstance(response_id, str) else None,
        "response_model": response_model if isinstance(response_model, str) else None,
        "finish_reason": finish_reason if isinstance(finish_reason, str) else None,
        "refusal_chars": len(refusal) if isinstance(refusal, str) else 0,
        "prompt_tokens": _count(_get(usage, "prompt_tokens")),
        "completion_tokens": _count(_get(usage, "completion_tokens")),
        "total_tokens": _count(_get(usage, "total_tokens")),
    }


def _safe_error_text(error: Exception) -> str:
    """Return a bounded, credential-shaped-token-redacted error description."""
    text = f"{type(error).__name__}: {error}"
    secret = os.getenv(config.JUDGE_API_KEY_VAR)
    if secret:
        text = text.replace(secret, "<redacted>")
    text = re.sub(r"(?i)\bsk-[A-Za-z0-9._-]{8,}", "<redacted>", text)
    text = re.sub(r"(?i)bearer\s+\S+", "Bearer <redacted>", text)
    text = re.sub(
        r"(?i)([?&](?:api_key|apikey|token|access_token|key)=)[^&\s]+",
        r"\1<redacted>",
        text,
    )
    text = re.sub(r"(?i)(https?://)[^/@\s]+@", r"\1<redacted>@", text)
    return text[:1000]


def record_judge_status(record: Dict[str, Any]) -> str:
    """Return a record's judge status: success, failed, or skipped.

    Legacy shards may lack judge_status; derive from judge_failed/reason fields.
    """
    status = record.get("judge_status")
    if status in ("success", "failed", "skipped"):
        return status
    if record.get("judge_failed"):
        return "failed"
    if not record.get("judge_reason") and not record.get("matched_gt_indices"):
        return "skipped"
    return "success"


FILE_LEVEL_PROMPT_VERSION = "aacr-bench-file-semantic-v2"
LEGACY_SEMANTIC_PROMPT_VERSION = "aacr-bench-legacy-semantic-v1"

_RETRY_DEFAULT_MAX = 2
_RETRY_MAX_ALLOWED = 10
_RETRY_DEFAULT_BACKOFF_BASE_SECONDS = 1.0
_RETRY_DEFAULT_BACKOFF_MAX_SECONDS = 30.0
_RETRY_AFTER_CAP_SECONDS = 120.0


class JudgeError(RuntimeError):
    """Base class for judge failures."""

    def __init__(
        self, message: str, *, meta: Optional[Dict[str, Any]] = None
    ) -> None:
        super().__init__(message)
        self.meta: Dict[str, Any] = meta or {}


class JudgeCallError(JudgeError):
    """Judge API/transport call failed after retries."""


class JudgeResponseError(JudgeError):
    """Judge returned an empty or invalid response after retries."""


def _env_bounded_int(name: str, default: int, minimum: int, maximum: int) -> int:
    raw = os.getenv(name)
    if raw is None or not raw.strip():
        return default
    try:
        value = int(raw.strip())
    except ValueError:
        return default
    if value < minimum or value > maximum:
        return default
    return value


def current_file_level_prompt_version() -> str:
    """Prompt protocol identifier recorded in shard fingerprints and call logs."""
    return FILE_LEVEL_PROMPT_VERSION


def _retry_settings() -> Dict[str, Any]:
    """Read retry settings from the environment (invalid values fall back)."""
    return {
        "max_retries": _env_bounded_int(
            config.JUDGE_MAX_RETRIES_VAR, _RETRY_DEFAULT_MAX, 0, _RETRY_MAX_ALLOWED
        ),
        "backoff_base": _RETRY_DEFAULT_BACKOFF_BASE_SECONDS,
        "backoff_max": _RETRY_DEFAULT_BACKOFF_MAX_SECONDS,
    }


def _error_status_code(error: BaseException) -> Optional[int]:
    status = getattr(error, "status_code", None)
    if isinstance(status, int) and not isinstance(status, bool):
        return status
    response = getattr(error, "response", None)
    status = getattr(response, "status_code", None)
    if isinstance(status, int) and not isinstance(status, bool):
        return status
    return None


def _classify_error(error: BaseException) -> tuple:
    """Classify an API exception as (kind, retryable, status_code).

    Classification reads HTTP status codes and exception types only, never
    message text (mirroring the OCR retry-boundary design).
    """
    status = _error_status_code(error)
    if status == 429:
        return "rate_limit", True, status
    if status in (401, 403):
        return "auth", False, status
    if status in (408, 409):
        return "transient_http", True, status
    if status is not None and 500 <= status <= 599:
        return "server_error", True, status
    if status is not None and 400 <= status <= 499:
        return "client_error", False, status
    name = type(error).__name__.lower()
    if isinstance(error, TimeoutError) or "timeout" in name:
        return "timeout", True, status
    if isinstance(error, ConnectionError) or "connection" in name:
        return "connection", True, status
    try:
        import httpx

        if isinstance(error, httpx.TimeoutException):
            return "timeout", True, status
        if isinstance(error, httpx.TransportError) and not isinstance(
            error, (httpx.UnsupportedProtocol, httpx.LocalProtocolError)
        ):
            return "connection", True, status
    except Exception:  # noqa: BLE001 - httpx is optional for classification
        pass
    return "unknown", False, status


def _retry_after_seconds(error: Optional[BaseException]) -> Optional[float]:
    if error is None:
        return None
    response = getattr(error, "response", None)
    headers = getattr(response, "headers", None)
    if headers is None:
        return None
    try:
        raw = headers.get("retry-after") or headers.get("Retry-After")
    except Exception:  # noqa: BLE001 - malformed response objects are ignored
        return None
    if not raw:
        return None
    raw = str(raw).strip()
    try:
        value = float(raw)
    except ValueError:
        try:
            from email.utils import parsedate_to_datetime

            parsed = parsedate_to_datetime(raw)
            if parsed is None:
                return None
            value = parsed.timestamp() - time.time()
        except Exception:  # noqa: BLE001 - unparseable header is ignored
            return None
    if value < 0:
        return 0.0
    return min(value, _RETRY_AFTER_CAP_SECONDS)


def _retry_delay_seconds(
    settings: Dict[str, Any],
    retry_index: int,
    error: Optional[BaseException] = None,
) -> float:
    """Exponential backoff; a longer Retry-After header (capped at 120s) wins."""
    base = float(settings.get("backoff_base", _RETRY_DEFAULT_BACKOFF_BASE_SECONDS))
    maximum = float(settings.get("backoff_max", _RETRY_DEFAULT_BACKOFF_MAX_SECONDS))
    delay = min(maximum, base * (2 ** retry_index)) if base > 0 else 0.0
    retry_after = _retry_after_seconds(error)
    if retry_after is not None:
        delay = max(delay, retry_after)
    return max(0.0, delay)


def _response_meta_defaults() -> Dict[str, Any]:
    return {
        "response_id": None,
        "response_model": None,
        "finish_reason": None,
        "refusal_chars": 0,
        "prompt_tokens": None,
        "completion_tokens": None,
        "total_tokens": None,
    }


def _response_content(response: Any) -> str:
    """Return response.choices[0].message.content as text ('' when absent)."""
    choices = getattr(response, "choices", None)
    if not isinstance(choices, (list, tuple)) or not choices:
        return ""
    message = getattr(choices[0], "message", None)
    content = getattr(message, "content", None)
    return content if isinstance(content, str) else ""


def _validate_matched_indices(indices: Any, ref_count: int) -> List[int]:
    """Strictly validate 1-based reference indices (rejects bool/dups/range)."""
    if not isinstance(indices, list):
        raise ValueError("matched must be a JSON list")
    validated: List[int] = []
    for value in indices:
        if isinstance(value, bool) or not isinstance(value, int):
            raise ValueError("matched contains a non-integer value")
        if value < 1 or value > ref_count:
            raise ValueError("matched contains an out-of-range value")
        validated.append(value)
    if len(validated) != len(set(validated)):
        raise ValueError("matched contains duplicate values")
    return validated


def _parse_file_level_content(
    result_text: str, ref_count: int
) -> Dict[str, Any]:
    """Parse and strictly validate a file-level judge response.

    Returns {"ok": True, "value": {"matched", "reason"}, "parse_state",
    "outcome"} or {"ok": False, "parse_state", "error"}.
    """
    if not result_text:
        return {
            "ok": False,
            "parse_state": "empty_response",
            "error": "empty judge response",
        }

    lines = [line.strip() for line in result_text.splitlines() if line.strip()]
    # Tolerate a trailing markdown code fence around a final JSON line.
    while lines and lines[-1].startswith("```"):
        tail = lines[-1][3:]
        if tail.lower().startswith("json"):
            tail = tail[4:]
        tail = tail.strip()
        if tail:
            lines[-1] = tail
            break
        lines.pop()
    last_line = lines[-1] if lines else ""
    if not last_line:
        return {
            "ok": False,
            "parse_state": "no_array",
            "error": "no parsable judge verdict on the final line",
        }

    if last_line.startswith("{"):
        try:
            payload = json.loads(last_line)
        except ValueError:
            return {
                "ok": False,
                "parse_state": "invalid_response",
                "error": "malformed JSON object on the final line",
            }
        if not isinstance(payload, dict):
            return {
                "ok": False,
                "parse_state": "invalid_response",
                "error": "final JSON value is not an object",
            }
        if "matched" not in payload:
            return {
                "ok": False,
                "parse_state": "invalid_response",
                "error": "final JSON object has no matched field",
            }
        try:
            matched = _validate_matched_indices(payload.get("matched"), ref_count)
        except ValueError as error:
            return {
                "ok": False,
                "parse_state": "invalid_indices",
                "error": str(error),
            }
        return {
            "ok": True,
            "value": {"matched": matched, "reason": result_text},
            "parse_state": "parsed_json_object",
            "outcome": "matched" if matched else "no_match",
        }

    # Legacy compatibility: accept a bare JSON array only when it is the
    # complete final line (older v1 prompt output), never a stray substring.
    if last_line.startswith("["):
        try:
            parsed_array = json.loads(last_line)
        except ValueError:
            return {
                "ok": False,
                "parse_state": "invalid_response",
                "error": "malformed JSON array on the final line",
            }
        if isinstance(parsed_array, list):
            try:
                matched = _validate_matched_indices(parsed_array, ref_count)
            except ValueError as error:
                return {
                    "ok": False,
                    "parse_state": "invalid_indices",
                    "error": str(error),
                }
            return {
                "ok": True,
                "value": {"matched": matched, "reason": result_text},
                "parse_state": "parsed_array",
                "outcome": "matched" if matched else "no_match",
            }
        return {
            "ok": False,
            "parse_state": "invalid_response",
            "error": "final JSON value is not an array",
        }
    return {
        "ok": False,
        "parse_state": "no_array",
        "error": "no parsable judge verdict on the final line",
    }


def _build_call_meta(
    *,
    response_meta: Dict[str, Any],
    response_chars: int,
    attempts: int,
    retry_reasons: List[str],
    retry_wait_ms: float,
    latency_ms: float,
    status_code: Optional[int],
    error_type: Optional[str],
    parse_state: Optional[str],
    outcome: str,
    error: Optional[str],
) -> Dict[str, Any]:
    meta = _response_meta_defaults()
    meta.update(response_meta or {})
    meta.update(
        {
            "response_chars": response_chars,
            "attempts": attempts,
            "retry_count": attempts - 1,
            "retry_reasons": list(retry_reasons),
            "retry_wait_ms": round(retry_wait_ms, 3),
            "latency_ms": round(latency_ms, 3),
            "status_code": status_code,
            "error_type": error_type,
            "parse_state": parse_state,
            "outcome": outcome,
            "error": error,
        }
    )
    return meta


async def _run_judge_request(
    create_call,
    parse_response,
    settings: Dict[str, Any],
) -> Dict[str, Any]:
    """Run one logical judge request with classified retries.

    ``create_call`` performs one API attempt. ``parse_response`` returns the
    parse result of a response. All retryable failures (API errors and
    empty/invalid responses) share one per-call retry budget.
    Successful calls return {"value", "meta", "result_text"}; exhausted retries
    raise ``JudgeCallError`` / ``JudgeResponseError`` carrying ``meta``.
    """
    started = time.monotonic()
    attempts = 0
    retries_used = 0
    retry_reasons: List[str] = []
    retry_wait_ms = 0.0
    last_status: Optional[int] = None
    last_error_type: Optional[str] = None
    last_error: Optional[str] = None
    last_parse_state: Optional[str] = None
    last_response_meta: Dict[str, Any] = _response_meta_defaults()
    last_response_chars = 0

    while True:
        attempts += 1
        try:
            response = await create_call()
        except Exception as error:  # noqa: BLE001 - classified, then raised
            kind, retryable, status = _classify_error(error)
            last_status = status
            last_error_type = kind
            last_error = _safe_error_text(error)
            last_parse_state = "error"
            # Do not leak response metadata from an earlier 200 response into
            # the metadata of this API-level failure.
            last_response_meta = _response_meta_defaults()
            last_response_chars = 0
            if retryable and retries_used < settings["max_retries"]:
                retries_used += 1
                delay = _retry_delay_seconds(settings, len(retry_reasons), error)
                retry_reasons.append(kind)
                retry_wait_ms += delay * 1000.0
                if delay > 0:
                    await asyncio.sleep(delay)
                continue
            meta = _build_call_meta(
                response_meta=last_response_meta,
                response_chars=last_response_chars,
                attempts=attempts,
                retry_reasons=retry_reasons,
                retry_wait_ms=retry_wait_ms,
                latency_ms=(time.monotonic() - started) * 1000.0,
                status_code=last_status,
                error_type=last_error_type,
                parse_state=last_parse_state,
                outcome="error",
                error=last_error,
            )
            raise JudgeCallError(
                f"judge API call failed after {attempts} attempt(s): {last_error}",
                meta=meta,
            ) from error

        last_response_meta = _openai_response_meta(response)
        content = _response_content(response)
        result_text = content.strip()
        last_response_chars = len(content)
        parsed = parse_response(response, result_text)
        if parsed.get("ok"):
            meta = _build_call_meta(
                response_meta=last_response_meta,
                response_chars=last_response_chars,
                attempts=attempts,
                retry_reasons=retry_reasons,
                retry_wait_ms=retry_wait_ms,
                latency_ms=(time.monotonic() - started) * 1000.0,
                status_code=None,
                error_type=None,
                parse_state=parsed.get("parse_state"),
                outcome=parsed.get("outcome", "matched"),
                error=None,
            )
            return {
                "value": parsed.get("value"),
                "meta": meta,
                "result_text": result_text,
            }

        last_parse_state = parsed.get("parse_state") or "invalid_response"
        last_error = parsed.get("error") or "invalid judge response"
        last_error_type = "response_error"
        last_status = None
        if retries_used < settings["max_retries"]:
            retries_used += 1
            delay = _retry_delay_seconds(settings, len(retry_reasons), None)
            retry_reasons.append(last_parse_state)
            retry_wait_ms += delay * 1000.0
            if delay > 0:
                await asyncio.sleep(delay)
            continue
        meta = _build_call_meta(
            response_meta=last_response_meta,
            response_chars=last_response_chars,
            attempts=attempts,
            retry_reasons=retry_reasons,
            retry_wait_ms=retry_wait_ms,
            latency_ms=(time.monotonic() - started) * 1000.0,
            status_code=last_status,
            error_type=last_error_type,
            parse_state=last_parse_state,
            outcome=last_parse_state,
            error=last_error,
        )
        raise JudgeResponseError(
            f"judge response invalid after {attempts} attempt(s): {last_error}",
            meta=meta,
        )


async def match_llm_file_level(
    gen_note: str,
    gen_lines: str,
    ref_notes: List[str],
    ref_lines: List[str],
    file_path: str,
) -> Dict[str, Any]:
    """文件级语义匹配：一条生成评论对同文件全部参考评论，返回覆盖的参考编号。

    返回 {"matched": [1-based 编号...], "reason": str}；Mock 模式下退化为
    同文件内逐对本地相似度判定，不调用 LLM。
    """
    global llm_request_count
    llm_request_count += 1

    if USE_MOCK_LLM:
        matched = [
            i + 1
            for i, ref_note in enumerate(ref_notes)
            if _mock_semantic_match(ref_note, gen_note)
        ]
        call_meta = {
            "judge": "mock",
            "model": "mock",
            "prompt_version": None,
            "prompt_sha256": None,
            "prompt_chars": None,
            "latency_ms": None,
            "response_chars": len(f"[mock] matched={matched}"),
            "attempts": 1,
            "retry_count": 0,
            "retry_reasons": [],
            "retry_wait_ms": 0.0,
            "status_code": None,
            "error_type": None,
            "finish_reason": None,
            "refusal_chars": 0,
            "prompt_tokens": None,
            "completion_tokens": None,
            "total_tokens": None,
            "response_id": None,
            "response_model": None,
            "outcome": "matched" if matched else "no_match",
            "parse_state": "mock",
            "matched_count": len(matched),
            "candidate_count": len(ref_notes),
            "error": None,
        }
        return {
            "matched": matched,
            "reason": f"[mock] matched={matched}",
            "judge_call": call_meta,
        }

    numbered_refs = "\n".join(
        f"{i + 1}. [L{ref_lines[i]}] {note}" for i, note in enumerate(ref_notes)
    )

    prompt_version = current_file_level_prompt_version()
    output_instructions = """For each Reference Comment, briefly state whether it matches and why (one line each).

Then, on the LAST line, output a single JSON object of this exact form:
{"matched": [<reference numbers>]}

"matched" must list exactly the Reference Comment numbers you labeled "Match" above; use [] if none match.

Example:
1. Match — both flag the uninitialized variable risk
2. No match — ref discusses naming, generated discusses null check
3. Match — same concern about missing error handling

{"matched": [1, 3]}

Your answer:"""

    prompt = f"""
-Role-

You are an expert code reviewer comparing review comments for semantic equivalence.

-Task-

Given a Generated Comment and a numbered list of Reference Comments (all from the same file: {file_path}), determine which Reference Comments express the same concern or suggestion as the Generated Comment.

Focus solely on semantic equivalence of the underlying issue — ignore differences in wording, tone, formatting, or exact line numbers. If the Generated Comment addresses the same core problem as a Reference Comment, include that Reference Comment's number.

-Generated Comment-
[L{gen_lines}] {gen_note}

-Reference Comments-
{numbered_refs}

-Output-

{output_instructions}
"""

    judge_model = os.getenv(config.JUDGE_MODEL_VAR, "file_level_judge_model")
    prompt_sha256 = hashlib.sha256(
        prompt.encode("utf-8", errors="surrogatepass")
    ).hexdigest()
    prompt_chars = len(prompt)

    def _call_meta(**overrides: Any) -> Dict[str, Any]:
        base = {
            "judge": "llm",
            "model": judge_model,
            "prompt_version": prompt_version,
            "prompt_sha256": prompt_sha256,
            "prompt_chars": prompt_chars,
            "latency_ms": None,
            "response_chars": 0,
            "attempts": 1,
            "retry_count": 0,
            "retry_reasons": [],
            "retry_wait_ms": 0.0,
            "status_code": None,
            "error_type": None,
            "finish_reason": None,
            "refusal_chars": 0,
            "prompt_tokens": None,
            "completion_tokens": None,
            "total_tokens": None,
            "response_id": None,
            "response_model": None,
            "outcome": "error",
            "parse_state": None,
            "matched_count": 0,
            "candidate_count": len(ref_notes),
            "error": None,
        }
        base.update(overrides)
        return base

    request: Dict[str, Any] = {
        "model": judge_model,
        "messages": [{"role": "user", "content": prompt}],
        "temperature": 0,
        "max_tokens": 3000,
        "top_p": 0.95,
        "extra_body": {"chat_template_kwargs": {"enable_thinking": False}},
    }

    async def _call():
        return await _get_llm_client().chat.completions.create(**request)

    def _parse(_response, result_text: str) -> Dict[str, Any]:
        return _parse_file_level_content(result_text, len(ref_notes))

    async with _loop_resources().semaphore:
        try:
            result = await _run_judge_request(_call, _parse, _retry_settings())
        except JudgeError as error:
            meta = _call_meta(**error.meta)
            logging.warning("文件级裁判模型调用失败（重试耗尽，按空匹配继续）: %s", error)
            return {
                "matched": [],
                "reason": f"judge failed: {error}",
                "judge_call": meta,
                "judge_failed": True,
            }
        except Exception as error:  # noqa: BLE001 - keep evaluation running
            error_text = _safe_error_text(error)
            meta = _call_meta(
                outcome="error", parse_state="error", error=error_text
            )
            logging.warning(
                "文件级裁判模型调用异常（按空匹配继续）: %s", error_text
            )
            return {
                "matched": [],
                "reason": f"judge failed: {error_text}",
                "judge_call": meta,
                "judge_failed": True,
            }
        value = result["value"]
        meta = _call_meta(**result["meta"], matched_count=len(value["matched"]))
        return {
            "matched": value["matched"],
            "reason": value["reason"],
            "judge_call": meta,
        }


async def evaluate_file_level_semantics(
    reference_comments: List[Dict[str, Any]],
    generated_comments: List[Dict[str, Any]],
    cached_records: Optional[List[Dict[str, Any]]] = None,
    cached_retry_counts: Optional[List[int]] = None,
) -> tuple[int, int, List[Dict[str, Any]]]:
    """文件级语义匹配通道（当前默认指标体系）。

    按文件路径分组，每条生成评论打包同文件全部参考评论调用一次裁判模型判断
    覆盖关系，支持一对多（一条生成评论可覆盖多条参考评论）。原地写入参考评论
    的 file_semantic_match 字段。cached_records/cached_retry_counts 允许复用
    命中缓存且未失败的生成评论结果，只重新调用失败或缺失的条目。

    Returns:
        (被覆盖的参考评论总数（去重）, 命中未被覆盖 GT 的生成评论数,
        生成评论命中记录列表)。每条记录包含 note / path / from_line / to_line /
        matched_gt_indices / judge_reason / hit_new_gt，matched_gt_indices 指向
        reference_comments 的下标；hit_new_gt 为 False 表示其命中的 GT 已全部被
        此前（按生成顺序）的评论覆盖，属重复命中，不计入第二个返回值。落在无参考
        评论文件下的生成评论也会记录（matched_gt_indices 为空，不调用裁判模型）；
        无 note 或无 path 的生成评论不参与评测也不记录。
    """
    ref_by_path: Dict[str, List] = defaultdict(list)
    for idx, ref in enumerate(reference_comments):
        if not isinstance(ref, dict):
            continue
        ref_note = ref.get("note", "")
        if not ref_note:
            continue
        ref_note_cleaned = _strip_thinking_tags(ref_note)
        if not ref_note_cleaned:
            continue
        path = _normalize_path(ref.get("path", ""))
        if not path:
            continue
        from_line = ref.get("from_line")
        to_line = ref.get("to_line")
        line_str = f"{from_line}-{to_line}" if from_line and to_line else "?"
        ref_by_path[path].append((idx, ref_note_cleaned, line_str))

    gen_by_path: Dict[str, List] = defaultdict(list)
    for gen in generated_comments:
        if not isinstance(gen, dict):
            continue
        gen_note = gen.get("note", "")
        if not gen_note:
            continue
        gen_note_cleaned = _strip_thinking_tags(gen_note)
        if not gen_note_cleaned:
            continue
        path = _normalize_path(gen.get("path", ""))
        if not path:
            continue
        from_line = gen.get("from_line")
        to_line = gen.get("to_line")
        line_str = f"{from_line}-{to_line}" if from_line and to_line else "?"
        gen_by_path[path].append(
            {
                "note_cleaned": gen_note_cleaned,
                "line_str": line_str,
                "record": {
                    "note": gen_note,
                    "path": path,
                    "from_line": from_line,
                    "to_line": to_line,
                    "matched_gt_indices": [],
                    "judge_reason": "",
                },
            }
        )

    all_entries = [
        entry for entries in gen_by_path.values() for entry in entries
    ]
    for cache_index, entry in enumerate(all_entries):
        entry["_cache_index"] = cache_index
    cached_by_index: Dict[int, Dict[str, Any]] = {}
    if (
        cached_records is not None
        and isinstance(cached_records, list)
        and len(cached_records) == len(all_entries)
    ):
        old_retry_counts = (
            cached_retry_counts if isinstance(cached_retry_counts, list) else []
        )
        for index, (entry, cached) in enumerate(zip(all_entries, cached_records)):
            if not isinstance(cached, dict) or record_judge_status(cached) != "success":
                continue
            record = entry["record"]
            if (
                cached.get("path") != record["path"]
                or cached.get("from_line") != record["from_line"]
                or cached.get("to_line") != record["to_line"]
                or cached.get("note") != record["note"]
            ):
                continue
            matched = cached.get("matched_gt_indices")
            if (
                not isinstance(matched, list)
                or any(
                    isinstance(item, bool)
                    or not isinstance(item, int)
                    or item < 0
                    or item >= len(reference_comments)
                    for item in matched
                )
                or len(matched) != len(set(matched))
            ):
                continue
            retry_count = 0
            if index < len(old_retry_counts):
                raw_retry_count = old_retry_counts[index]
                if isinstance(raw_retry_count, int) and not isinstance(
                    raw_retry_count, bool
                ):
                    retry_count = max(0, raw_retry_count)
            cached_by_index[index] = {
                "matched": list(matched),
                "reason": str(cached.get("judge_reason", "")),
                "retry_count": retry_count,
            }

    matched_ref_indices: set = set()

    async def _file_level_task(entry: Dict[str, Any], ref_list: List, path: str):
        try:
            result = await match_llm_file_level(
                entry["note_cleaned"],
                entry["line_str"],
                [note for _, note, _ in ref_list],
                [lines for _, _, lines in ref_list],
                path,
            )
        except Exception as error:  # noqa: BLE001 - keep evaluation running
            error_text = _safe_error_text(error)
            logging.warning("文件级裁判模型任务异常（按空匹配继续）: %s", error_text)
            result = {
                "matched": [],
                "reason": f"judge failed: {error_text}",
                "judge_call": {
                    "judge": "llm",
                    "outcome": "error",
                    "parse_state": "error",
                    "error": error_text,
                    "attempts": 1,
                    "retry_count": 0,
                    "retry_reasons": [],
                },
                "judge_failed": True,
            }
        # LLM 返回的编号是 ref_list 内的 1-based 序号，映射回 reference_comments 下标
        matched = [ref_list[num - 1][0] for num in result["matched"]]
        call_meta = dict(result.get("judge_call") or {})
        call_meta.setdefault("path", path)
        call_meta.setdefault("candidate_count", len(ref_list))
        return (
            entry["record"],
            matched,
            str(result.get("reason", "")),
            call_meta,
            bool(result.get("judge_failed")),
        )

    tasks = []
    for path, ref_list in ref_by_path.items():
        for entry in gen_by_path.get(path, []):
            index = entry["_cache_index"]
            cached = cached_by_index.get(index)
            if cached is not None:
                record = entry["record"]
                record["matched_gt_indices"] = cached["matched"]
                record["judge_reason"] = cached["reason"]
                record["judge_status"] = "success"
                record["_judge_called"] = True
                record["_judge_retry_count"] = cached["retry_count"]
                matched_ref_indices.update(cached["matched"])
                continue
            tasks.append(_file_level_task(entry, ref_list, path))

    for record, matched, reason, call_meta, judge_failed in await asyncio.gather(*tasks):
        record["matched_gt_indices"] = matched
        record["judge_reason"] = reason
        record["judge_call"] = call_meta
        record["judge_status"] = "failed" if judge_failed else "success"
        record["_judge_called"] = True
        record["_judge_retry_count"] = int(call_meta.get("retry_count") or 0)
        matched_ref_indices.update(matched)

    for idx, ref in enumerate(reference_comments):
        if isinstance(ref, dict):
            ref["file_semantic_match"] = idx in matched_ref_indices

    gen_records = [
        entry["record"] for entries in gen_by_path.values() for entry in entries
    ]
    for record in gen_records:
        record.setdefault("judge_status", "skipped")

    # 贪心去重：按生成顺序，评论命中的 GT 若已全部被此前评论覆盖则为重复命中，
    # 不计入命中数（precision 分子），避免重复命中虚高
    covered_gt_indices: set = set()
    matched_generated_count = 0
    for record in gen_records:
        new_hits = set(record["matched_gt_indices"]) - covered_gt_indices
        record["hit_new_gt"] = bool(new_hits)
        if new_hits:
            matched_generated_count += 1
            covered_gt_indices.update(record["matched_gt_indices"])

    return len(matched_ref_indices), matched_generated_count, gen_records


def compute_cr_statistics(
    comments: List[Dict[str, Any]],
    generated_count: int,
    matched_generated_count: int = 0,
) -> Dict[str, Any]:
    """根据评测后的 comments 计算单个样本的统计指标。

    file_semantic_* 为当前默认指标（文件级语义匹配）：准确率 = 命中未被覆盖 GT 的
    生成评论数 / 生成评论总数（重复命中不计，分子由 matched_generated_count 传入），
    召回率 = 被覆盖的 GT 数 / GT 总数（file_semantic_match_count）。
    Deprecated: line_* / semantic_* 字段属于旧逐条匹配指标，仅在
    --use-deprecated-score 模式下由 evaluate_comments 写入后才有意义。
    """
    total_expected = len([c for c in comments if isinstance(c, dict) and c.get("note")])
    line_match_count = sum(
        1 for c in comments if isinstance(c, dict) and c.get("line_match", False)
    )
    semantic_match_count = sum(
        1 for c in comments if isinstance(c, dict) and c.get("semantic_match", False)
    )
    file_semantic_match_count = sum(
        1
        for c in comments
        if isinstance(c, dict) and c.get("file_semantic_match", False)
    )
    return {
        "expected_notes": total_expected,
        "generated_notes": generated_count,
        "line_match_count": line_match_count,
        "semantic_match_count": semantic_match_count,
        "file_semantic_match_count": file_semantic_match_count,
        "line_match_rate": round(line_match_count / generated_count, 3) if generated_count else 0.0,
        "semantic_match_rate": round(semantic_match_count / generated_count, 3)
        if generated_count
        else 0.0,
        "file_semantic_match_rate": round(matched_generated_count / generated_count, 3)
        if generated_count
        else 0.0,
        "line_recall_rate": round(line_match_count / total_expected, 3) if total_expected else 0.0,
        "semantic_recall_rate": round(semantic_match_count / total_expected, 3)
        if total_expected
        else 0.0,
        "file_semantic_recall_rate": round(file_semantic_match_count / total_expected, 3)
        if total_expected
        else 0.0,
    }


def print_llm_request_statistics() -> None:
    """打印语义匹配请求统计信息。"""
    print("\n" + "=" * 50)
    print("语义匹配请求统计")
    print("=" * 50)
    print(f"模式: {'Mock（本地相似度）' if USE_MOCK_LLM else 'LLM（真实裁判模型）'}")
    print(f"总请求数: {llm_request_count}")
    print("=" * 50 + "\n")
