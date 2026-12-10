import hashlib
import json
import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import config
import judge

with patch("dotenv.load_dotenv"):
    import evaluate

from schema import ReferenceComment, ReviewInstance


def _client(*, response_text=None, error=None):
    client = MagicMock()
    if error is not None:
        client.chat.completions.create = AsyncMock(side_effect=error)
    else:
        response = SimpleNamespace(
            choices=[
                SimpleNamespace(
                    message=SimpleNamespace(content=response_text),
                )
            ]
        )
        client.chat.completions.create = AsyncMock(return_value=response)
    return client


class FileLevelJudgeResponseTests(unittest.IsolatedAsyncioTestCase):
    async def _match(self, response_text, *, structured=False, client=None, reasoning_effort=None):
        if client is None:
            client = _client(response_text=response_text)
        with (
            patch.dict(os.environ, {}, clear=False) as env,
            patch.object(judge, "USE_MOCK_LLM", False),
            patch.object(judge, "_get_llm_client", return_value=client),
        ):
            if structured:
                env[config.JUDGE_STRUCTURED_VAR] = "true"
            else:
                env.pop(config.JUDGE_STRUCTURED_VAR, None)
            env.pop(config.JUDGE_REASONING_EFFORT_VAR, None)
            if reasoning_effort is not None:
                env[config.JUDGE_REASONING_EFFORT_VAR] = reasoning_effort
            return await judge.match_llm_file_level(
                "generated note",
                "1-1",
                ["first reference", "second reference"],
                ["1-1", "2-2"],
                "example.py",
            )

    async def test_transport_error_propagates(self):
        for structured in (False, True):
            with self.subTest(structured=structured):
                client = _client(error=RuntimeError("judge transport unavailable"))
                with self.assertRaisesRegex(RuntimeError, "judge transport unavailable"):
                    await self._match(None, structured=structured, client=client)

    async def test_missing_or_malformed_final_array_is_an_error(self):
        responses = (
            "",
            "No array was returned",
            "[1,]",
            "[1 2]",
            "[1, 2",
            "[]\ntrailing prose",
        )
        for response_text in responses:
            with self.subTest(response_text=response_text):
                with self.assertRaises(ValueError):
                    await self._match(response_text)

    async def test_invalid_index_shapes_are_errors(self):
        responses = (
            "[[1]]",
            '["1"]',
            "[1.0]",
            "[true]",
            "[0]",
            "[-1]",
            "[3]",
            '{"matched": []}',
        )
        for response_text in responses:
            with self.subTest(response_text=response_text):
                with self.assertRaises(ValueError):
                    await self._match(response_text)

    async def test_valid_empty_array_is_a_no_match(self):
        result = await self._match("Neither reference matches.\n[]")
        self.assertEqual(result["matched"], [])
        self.assertEqual(result["reason"], "Neither reference matches.\n[]")

    async def test_valid_matches_are_unchanged(self):
        result = await self._match("Both references match.\n[1, 2]")
        self.assertEqual(result["matched"], [1, 2])

    async def test_default_request_and_prompt_are_unchanged(self):
        client = _client(response_text="Both references match.\n[1, 2]")
        result = await self._match(None, client=client)
        kwargs = client.chat.completions.create.await_args.kwargs
        self.assertEqual(result["matched"], [1, 2])
        self.assertEqual(
            set(kwargs),
            {"model", "messages", "temperature", "max_tokens", "top_p", "extra_body"},
        )
        self.assertNotIn("response_format", kwargs)
        self.assertNotIn("reasoning_effort", kwargs)
        self.assertEqual(
            kwargs["extra_body"],
            {"chat_template_kwargs": {"enable_thinking": False}},
        )
        prompt = kwargs["messages"][0]["content"]
        # SHA-256 of the legacy prompt for these exact inputs.
        self.assertEqual(
            hashlib.sha256(prompt.encode("utf-8")).hexdigest(),
            "cd46131966723f892c59c62efc612603d817114ab0582b96d25d1c336ae09807",
        )

    async def test_structured_request_uses_strict_json_schema(self):
        client = _client(
            response_text='{"reason":"Both match.","matched":[1,2]}'
        )
        await self._match(None, structured=True, client=client)
        kwargs = client.chat.completions.create.await_args.kwargs
        self.assertEqual(
            kwargs["response_format"],
            {
                "type": "json_schema",
                "json_schema": {
                    "name": "file_level_judge_result",
                    "strict": True,
                    "schema": {
                        "type": "object",
                        "properties": {
                            "reason": {"type": "string"},
                            "matched": {
                                "type": "array",
                                "items": {
                                    "type": "integer",
                                    "minimum": 1,
                                    "maximum": 2,
                                },
                            },
                        },
                        "required": ["reason", "matched"],
                        "additionalProperties": False,
                    },
                },
            },
        )
        matched_schema = kwargs["response_format"]["json_schema"]["schema"][
            "properties"
        ]["matched"]
        self.assertNotIn("uniqueItems", matched_schema)
        self.assertNotIn("reasoning_effort", kwargs)
        prompt = kwargs["messages"][0]["content"]
        self.assertIn("Return only a JSON object with exactly these fields:", prompt)
        self.assertNotIn("Then return a JSON array", prompt)

    async def test_reasoning_effort_is_opt_in(self):
        client = _client(
            response_text='{"reason":"Both match.","matched":[1,2]}'
        )
        await self._match(None, structured=True, client=client, reasoning_effort="low")
        kwargs = client.chat.completions.create.await_args.kwargs
        self.assertEqual(kwargs["reasoning_effort"], "low")
        self.assertEqual(
            set(kwargs),
            {
                "model",
                "messages",
                "temperature",
                "max_tokens",
                "top_p",
                "response_format",
                "reasoning_effort",
            },
        )
        self.assertNotIn("extra_body", kwargs)

    async def test_valid_structured_objects_preserve_reason_and_matches(self):
        cases = (
            (
                '{"reason":"Only the second matches.","matched":[2]}',
                {"reason": "Only the second matches.", "matched": [2]},
            ),
            (
                '{"reason":"No shared concern.","matched":[]}',
                {"reason": "No shared concern.", "matched": []},
            ),
        )
        for response_text, expected in cases:
            with self.subTest(response_text=response_text):
                result = await self._match(response_text, structured=True)
                self.assertEqual(result, expected)

    async def test_malformed_or_invalid_structured_objects_are_errors(self):
        responses = (
            None,
            "",
            "not JSON",
            "```json\n{\"reason\":\"ok\",\"matched\":[1]}\n```",
            '{"reason":"ok","matched":[1]}\ntrailing prose',
            "[]",
            '{"matched":[]}',
            '{"reason":"none"}',
            '{"reason":"ok","matched":[],"extra":null}',
            '{"reason":false,"matched":[]}',
            '{"reason":"ok","matched":{}}',
            '{"reason":"ok","matched":["1"]}',
            '{"reason":"ok","matched":[1.0]}',
            '{"reason":"ok","matched":[true]}',
            '{"reason":"ok","matched":[0]}',
            '{"reason":"ok","matched":[-1]}',
            '{"reason":"ok","matched":[3]}',
            '{"reason":"ok","matched":[1,1]}',
        )
        for response_text in responses:
            with self.subTest(response_text=response_text):
                with self.assertRaises(ValueError):
                    await self._match(response_text, structured=True)


class EvaluationFailureCacheTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.environment = patch.dict(os.environ, {}, clear=False)
        self.environment.start()
        self.addCleanup(self.environment.stop)
        os.environ.pop(config.JUDGE_STRUCTURED_VAR, None)
        os.environ.pop(config.JUDGE_REASONING_EFFORT_VAR, None)
        self.instance = ReviewInstance(
            instance_id="instance-1",
            repo="example/repo",
            base_commit="base",
            head_commit="head",
            reference_comments=[
                ReferenceComment(
                    path="example.py",
                    text="reference note",
                    start_line=1,
                    end_line=1,
                )
            ],
        )

    def _write_generated_result(self, results_dir):
        result_path = config.result_path(results_dir, self.instance.instance_id)
        result_path.parent.mkdir(parents=True, exist_ok=True)
        result_path.write_text(
            json.dumps(
                {
                    "review_output": [
                        {
                            "file": "example.py",
                            "line": 1,
                            "summary": "generated note",
                            "failure_scenario": "",
                        }
                    ]
                }
            ),
            encoding="utf-8",
        )

    def _judge_patches(self, client):
        return (
            patch.object(judge, "USE_MOCK_LLM", False),
            patch.object(evaluate, "USE_MOCK_LLM", False),
            patch.object(judge, "_get_llm_client", return_value=client),
        )

    def test_protocol_options_change_fingerprint(self):
        with patch.dict(os.environ, {}, clear=False) as env:
            env.pop(config.JUDGE_STRUCTURED_VAR, None)
            env.pop(config.JUDGE_REASONING_EFFORT_VAR, None)
            baseline = evaluate._shard_fingerprint(
                Path("/tmp/results"), "ocr", self.instance, 1, False
            )
            env[config.JUDGE_STRUCTURED_VAR] = "true"
            structured = evaluate._shard_fingerprint(
                Path("/tmp/results"), "ocr", self.instance, 1, False
            )
            env[config.JUDGE_REASONING_EFFORT_VAR] = "low"
            low_effort = evaluate._shard_fingerprint(
                Path("/tmp/results"), "ocr", self.instance, 1, False
            )
        self.assertNotEqual(baseline, structured)
        self.assertNotEqual(structured, low_effort)

    async def test_pre_fix_shard_is_not_reused(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            results_dir = root / "results"
            output_dir = root / "metrics"
            fingerprint = evaluate._shard_fingerprint(
                results_dir, "claude", self.instance, 1, False
            )
            shard_path = evaluate._shard_path(
                output_dir, 1, self.instance.instance_id
            )
            shard_path.parent.mkdir(parents=True, exist_ok=True)
            legacy_shard = {
                "instance_id": self.instance.instance_id,
                "missing": False,
                "cr_stats": {},
                "generated_count": 1,
                "matched_generated_count": 0,
                "usage": {},
                "entry": {
                    "generated_comments": [
                        {
                            "matched_gt_indices": [],
                            "judge_reason": "评估过程出错: judge transport unavailable",
                        }
                    ]
                },
            }
            shard_path.write_text(
                json.dumps(
                    {
                        "schema_version": "eval_instance/v1",
                        "round": 1,
                        "instance_id": self.instance.instance_id,
                        "fingerprint": fingerprint,
                        "shard": legacy_shard,
                    }
                ),
                encoding="utf-8",
            )

            evaluation = AsyncMock(side_effect=RuntimeError("reevaluation failed"))
            with patch.object(evaluate, "evaluate_instance", new=evaluation):
                with self.assertRaisesRegex(RuntimeError, "reevaluation failed"):
                    await evaluate.evaluate_instance_cached(
                        self.instance, results_dir, "claude", output_dir
                    )
            evaluation.assert_awaited_once()

    async def test_failed_judgment_aborts_without_caching_then_valid_empty_is_cached(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            results_dir = root / "results"
            output_dir = root / "metrics"
            self._write_generated_result(results_dir)
            shard_path = evaluate._shard_path(
                output_dir, 1, self.instance.instance_id
            )

            failing_client = _client(error=RuntimeError("judge transport unavailable"))
            patches = self._judge_patches(failing_client)
            with patches[0], patches[1], patches[2]:
                with self.assertRaisesRegex(RuntimeError, "judge transport unavailable"):
                    await evaluate.evaluate(
                        [self.instance], results_dir, "claude", output_dir
                    )
            self.assertFalse(shard_path.exists())
            self.assertEqual(list(output_dir.glob("metrics_*.json")), [])

            empty_client = _client(response_text="No match.\n[]")
            patches = self._judge_patches(empty_client)
            with patches[0], patches[1], patches[2]:
                result = await evaluate.evaluate(
                    [self.instance], results_dir, "claude", output_dir
                )
            self.assertEqual(result["summary"]["matched_file_semantic_notes"], 0)
            self.assertTrue(shard_path.is_file())
            empty_client.chat.completions.create.assert_awaited_once()

            cached_client = _client(error=AssertionError("cache was not used"))
            patches = self._judge_patches(cached_client)
            with patches[0], patches[1], patches[2]:
                cached_result = await evaluate.evaluate(
                    [self.instance], results_dir, "claude", output_dir
                )
            self.assertEqual(cached_result["summary"], result["summary"])
            cached_client.chat.completions.create.assert_not_awaited()

    async def test_deprecated_failure_aborts_without_caching_then_valid_result_is_cached(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            results_dir = root / "results"
            output_dir = root / "metrics"
            self._write_generated_result(results_dir)
            shard_path = evaluate._shard_path(
                output_dir, 1, self.instance.instance_id
            )

            failing_client = _client(error=RuntimeError("judge transport unavailable"))
            patches = self._judge_patches(failing_client)
            with patches[0], patches[1], patches[2]:
                with self.assertRaisesRegex(RuntimeError, "judge transport unavailable"):
                    await evaluate.evaluate(
                        [self.instance],
                        results_dir,
                        "claude",
                        output_dir,
                        use_deprecated_score=True,
                    )
            self.assertFalse(shard_path.exists())
            self.assertEqual(list(output_dir.glob("metrics_*.json")), [])

            malformed_client = _client(response_text=None)
            patches = self._judge_patches(malformed_client)
            with patches[0], patches[1], patches[2]:
                with self.assertRaises(AttributeError):
                    await evaluate.evaluate(
                        [self.instance],
                        results_dir,
                        "claude",
                        output_dir,
                        use_deprecated_score=True,
                    )
            self.assertFalse(shard_path.exists())
            self.assertEqual(list(output_dir.glob("metrics_*.json")), [])

            valid_client = _client(response_text="yes")
            patches = self._judge_patches(valid_client)
            with patches[0], patches[1], patches[2]:
                result = await evaluate.evaluate(
                    [self.instance],
                    results_dir,
                    "claude",
                    output_dir,
                    use_deprecated_score=True,
                )
            self.assertEqual(result["summary"]["matched_semantic_notes"], 1)
            self.assertTrue(result["eval_res"][0]["comments"][0]["semantic_match"])
            self.assertTrue(shard_path.is_file())
            valid_client.chat.completions.create.assert_awaited_once()

            cached_client = _client(error=AssertionError("cache was not used"))
            patches = self._judge_patches(cached_client)
            with patches[0], patches[1], patches[2]:
                cached_result = await evaluate.evaluate(
                    [self.instance],
                    results_dir,
                    "claude",
                    output_dir,
                    use_deprecated_score=True,
                )
            self.assertEqual(cached_result["summary"], result["summary"])
            cached_client.chat.completions.create.assert_not_awaited()

    async def test_structured_invalid_response_aborts_without_caching(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            results_dir = root / "results"
            output_dir = root / "metrics"
            self._write_generated_result(results_dir)
            shard_path = evaluate._shard_path(
                output_dir, 1, self.instance.instance_id
            )

            client = _client(
                response_text='{"reason":"duplicate","matched":[1,1]}'
            )
            patches = self._judge_patches(client)
            with (
                patch.dict(os.environ, {config.JUDGE_STRUCTURED_VAR: "true"}),
                patches[0],
                patches[1],
                patches[2],
                self.assertRaises(ValueError),
            ):
                await evaluate.evaluate(
                    [self.instance], results_dir, "claude", output_dir
                )
            self.assertFalse(shard_path.exists())
            self.assertEqual(list(output_dir.glob("metrics_*.json")), [])


if __name__ == "__main__":
    unittest.main()
