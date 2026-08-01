from __future__ import annotations

import importlib.util
from pathlib import Path
import sys
import unittest

MODULE_PATH = Path(__file__).resolve().parents[1] / "app" / "voice_commands.py"
SPEC = importlib.util.spec_from_file_location("vocotype_voice_commands", MODULE_PATH)
assert SPEC and SPEC.loader
voice_commands = importlib.util.module_from_spec(SPEC)
sys.modules[SPEC.name] = voice_commands
SPEC.loader.exec_module(voice_commands)
VoiceCommandProcessor = voice_commands.VoiceCommandProcessor


class VoiceCommandProcessorTests(unittest.TestCase):
    def test_disabled_processor_preserves_text(self):
        result = VoiceCommandProcessor({"enabled": False}).process(
            "第一项换行符第二项",
            mode="normal",
        )
        self.assertEqual(result.text, "第一项换行符第二项")
        self.assertFalse(result.changed)

    def test_embedded_explicit_markers(self):
        result = VoiceCommandProcessor({"enabled": True}).process(
            "第一项句号符第二项换行符第三项",
            mode="long",
        )
        self.assertEqual(result.text, "第一项。第二项\n第三项")
        self.assertTrue(result.changed)
        self.assertEqual(result.command_count, 2)

    def test_short_command_requires_whole_transcription(self):
        processor = VoiceCommandProcessor({"enabled": True})
        self.assertEqual(processor.process("换行。", mode="normal").text, "\n")
        self.assertEqual(
            processor.process("这里需要换行处理", mode="normal").text,
            "这里需要换行处理",
        )

    def test_edit_mode_is_not_intercepted(self):
        result = VoiceCommandProcessor({"enabled": True}).process(
            "换行符",
            mode="edit",
        )
        self.assertEqual(result.text, "换行符")
        self.assertFalse(result.changed)


if __name__ == "__main__":
    unittest.main()
