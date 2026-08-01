from __future__ import annotations

import importlib.util
from pathlib import Path
import sys
import unittest

MODULE_PATH = Path(__file__).resolve().parents[1] / "app" / "workflows.py"
SPEC = importlib.util.spec_from_file_location("vocotype_workflows", MODULE_PATH)
assert SPEC and SPEC.loader
workflows = importlib.util.module_from_spec(SPEC)
sys.modules[SPEC.name] = workflows
SPEC.loader.exec_module(workflows)
WorkflowManager = workflows.WorkflowManager


class WorkflowManagerTests(unittest.TestCase):
    def test_disabled_manager_preserves_default_decision(self):
        decision = WorkflowManager(
            {
                "enabled": False,
                "default_profile": "safe",
                "rules": [{"profile": "code", "match": {"contains": ["terminal"]}}],
            }
        ).resolve("window=class='terminal'")
        self.assertEqual(decision.name, "default")
        self.assertIsNone(decision.prompt_profile)
        self.assertEqual(decision.glossary, ())

    def test_matching_rule_selects_profile_and_glossary(self):
        manager = WorkflowManager(
            {
                "enabled": True,
                "default_profile": "safe",
                "rules": [
                    {
                        "name": "terminal",
                        "match": {"classes": ["Alacritty", "kitty"]},
                        "profile": "code",
                        "glossary": ["kubectl", "VoCoType", "VoCoType"],
                    }
                ],
            }
        )
        decision = manager.resolve("window=id=0x1 class='Alacritty/alacritty' title='shell'")
        self.assertEqual(decision.name, "terminal")
        self.assertEqual(decision.prompt_profile, "code")
        self.assertEqual(decision.glossary, ("kubectl", "VoCoType"))

    def test_default_workflow_applies_when_no_rule_matches(self):
        decision = WorkflowManager(
            {
                "enabled": True,
                "default_profile": "chat",
                "glossary": ["DeepSeek"],
                "rules": [],
            }
        ).resolve("window=class='browser'")
        self.assertEqual(decision.name, "default")
        self.assertEqual(decision.prompt_profile, "chat")
        self.assertEqual(decision.glossary, ("DeepSeek",))

    def test_runtime_caps_rule_count_before_matching(self):
        rules = [
            {"name": f"ignored-{index}", "match": {"contains": [f"app-{index}"]}}
            for index in range(50)
        ]
        rules.append(
            {"name": "too-late", "match": {"contains": ["only-after-limit"]}}
        )

        decision = WorkflowManager({"enabled": True, "rules": rules}).resolve(
            "only-after-limit"
        )

        self.assertEqual(decision.name, "default")


if __name__ == "__main__":
    unittest.main()
