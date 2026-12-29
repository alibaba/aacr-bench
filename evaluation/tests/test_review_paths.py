"""Offline regression tests for repository-relative paths in saved reviews."""

import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import config
import evaluate
import judge
from schema import ReferenceComment, ReviewInstance


class ReviewPathTest(unittest.IsolatedAsyncioTestCase):
    async def test_relative_aliases_share_matches_and_duplicate_accounting(self):
        note = "The first element is accessed before checking the list length."
        references = [{"path": "./src/items.py", "note": note}]
        generated = [
            {"path": path, "note": note}
            for path in (r".\src\.\items.py", "src/items.py", "././src//items.py")
        ]
        with patch.object(judge, "USE_MOCK_LLM", True):
            covered, hits, records = await judge.evaluate_file_level_semantics(
                references, generated
            )

        self.assertEqual((covered, hits), (1, 1))
        self.assertEqual([r["matched_gt_indices"] for r in records], [[0], [0], [0]])
        self.assertEqual([r["hit_new_gt"] for r in records], [True, False, False])

    async def test_distinct_paths_are_not_merged(self):
        references = [{"path": "src/items.py", "note": "same"}]
        generated = [
            {"path": path, "note": "same"}
            for path in (".src/items.py", "../src/items.py", "/src/items.py", "Src/items.py")
        ]
        with patch.object(judge, "match_llm_file_level") as match:
            covered, hits, records = await judge.evaluate_file_level_semantics(
                references, generated
            )

        match.assert_not_called()
        self.assertEqual((covered, hits, len(records)), (0, 0, 4))

    def test_empty_paths_do_not_become_filenames(self):
        for path in ("", ".", "./", ".\\"):
            self.assertEqual(judge._normalize_path(path), "")

    async def test_saved_review_and_cached_metrics_agree(self):
        note = "The first element is accessed before checking the list length."
        instance = ReviewInstance(
            instance_id="test-1",
            repo="example/project",
            base_commit="base",
            head_commit="head",
            reference_comments=[ReferenceComment("src/items.py", note)],
        )
        with tempfile.TemporaryDirectory() as tmp, patch.object(judge, "USE_MOCK_LLM", True):
            root = Path(tmp)
            path = config.result_path(root, instance.instance_id)
            path.parent.mkdir()
            path.write_text(
                json.dumps({"review_output": [{"file": "./src/items.py", "summary": note}]}),
                encoding="utf-8",
            )
            # Simulate a cached miss from before path normalization.
            old = evaluate._shard_fingerprint(root, "codex", instance, 1, False)
            old.pop("path_normalization", None)
            missed = {"instance_id": instance.instance_id, "missing": True}
            evaluate._persist_shard(root, 1, instance.instance_id, old, missed)

            result = await evaluate.evaluate([instance], root, "codex", root)
            with patch.object(judge, "match_llm_file_level") as match:
                cached = await evaluate.evaluate([instance], root, "codex", root)
            match.assert_not_called()
            self.assertEqual(result["summary"], cached["summary"])
            self.assertEqual(result["summary"]["balanced_score"], 1.0)
