from __future__ import annotations

import importlib.util
from pathlib import Path
import sys
import unittest

MODULE_PATH = Path(__file__).resolve().parents[1] / "app" / "text_corrections.py"
SPEC = importlib.util.spec_from_file_location("vocotype_text_corrections", MODULE_PATH)
assert SPEC and SPEC.loader
text_corrections = importlib.util.module_from_spec(SPEC)
sys.modules[SPEC.name] = text_corrections
SPEC.loader.exec_module(text_corrections)
TextCorrectionManager = text_corrections.TextCorrectionManager


class TextCorrectionManagerTests(unittest.TestCase):
    def test_disabled_manager_preserves_text(self):
        result = TextCorrectionManager(
            {"enabled": False, "rules": [{"from": "深度西科", "to": "DeepSeek"}]}
        ).apply("使用深度西科")
        self.assertEqual(result.text, "使用深度西科")
        self.assertFalse(result.changed)

    def test_confirmed_chinese_correction(self):
        result = TextCorrectionManager(
            {"enabled": True, "rules": [{"from": "深度西科", "to": "DeepSeek"}]}
        ).apply("使用深度西科，深度西科很好用")
        self.assertEqual(result.text, "使用DeepSeek，DeepSeek很好用")
        self.assertEqual(result.replacement_count, 2)

    def test_case_insensitive_whole_word_correction(self):
        manager = TextCorrectionManager(
            {
                "enabled": True,
                "rules": [
                    {
                        "from": "vocotype",
                        "to": "VoCoType",
                        "case_sensitive": False,
                        "whole_word": True,
                    }
                ],
            }
        )
        result = manager.apply("vocotype and VOCOTYPE, not vocotypes")
        self.assertEqual(result.text, "VoCoType and VoCoType, not vocotypes")
        self.assertEqual(result.replacement_count, 2)

    def test_unbounded_rules_are_ignored_for_runtime_safety(self):
        rules = [{"from": f"bad-{i:03d}", "to": "正确"} for i in range(105)]
        rules.append({"from": "x" * 2001, "to": "y"})
        manager = TextCorrectionManager({"enabled": True, "rules": rules})
        self.assertLessEqual(len(manager.rules), 100)
        self.assertEqual(manager.apply("bad-099").text, "正确")
        self.assertEqual(manager.apply("bad-104").text, "bad-104")

    def test_empty_target_is_ignored_instead_of_deleting_recognized_text(self):
        manager = TextCorrectionManager(
            {"enabled": True, "rules": [{"from": "不要删除", "to": ""}]}
        )

        self.assertEqual(manager.rules, [])
        self.assertEqual(manager.apply("请不要删除这句话").text, "请不要删除这句话")


if __name__ == "__main__":
    unittest.main()
