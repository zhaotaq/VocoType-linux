from __future__ import annotations

import importlib.util
import json
from pathlib import Path
import sys
import tempfile
import unittest

MODULE_PATH = Path(__file__).resolve().parents[1] / "app" / "dictation_history.py"
SPEC = importlib.util.spec_from_file_location("vocotype_dictation_history", MODULE_PATH)
assert SPEC and SPEC.loader
dictation_history = importlib.util.module_from_spec(SPEC)
sys.modules[SPEC.name] = dictation_history
SPEC.loader.exec_module(dictation_history)
DictationHistory = dictation_history.DictationHistory
HistoryEntry = dictation_history.HistoryEntry


class DictationHistoryTests(unittest.TestCase):
    def test_keeps_bounded_in_memory_history(self):
        history = DictationHistory(2)
        history.remember("第一条")
        history.remember("第二条")
        history.remember("第三条")
        self.assertEqual(history.snapshot(), ("第二条", "第三条"))
        self.assertEqual(history.latest(), "第三条")

    def test_collapses_consecutive_duplicates(self):
        history = DictationHistory(5)
        self.assertTrue(history.remember("同一条"))
        self.assertFalse(history.remember("同一条"))
        self.assertEqual(history.snapshot(), ("同一条",))

    def test_empty_text_is_not_remembered(self):
        history = DictationHistory(5)
        self.assertFalse(history.remember(""))
        self.assertEqual(history.latest(), "")

    def test_optional_persistence_is_private_and_reloads(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            path = Path(temp_dir) / "state" / "history.json"
            history = DictationHistory(3, persist_path=str(path))
            history.remember("第一条")
            history.remember("第二条")
            self.assertTrue(history.flush())
            self.assertEqual(path.stat().st_mode & 0o777, 0o600)

            reloaded = DictationHistory(3, persist_path=str(path))
            self.assertEqual(reloaded.snapshot(), ("第一条", "第二条"))
            self.assertEqual(
                [entry.mode for entry in reloaded.entries_snapshot()],
                ["unknown", "unknown"],
            )
            self.assertEqual(json.loads(path.read_text())["version"], 2)

    def test_persistent_clear_writes_empty_history(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            path = Path(temp_dir) / "history.json"
            history = DictationHistory(3, persist_path=str(path))
            history.remember("敏感文本")
            self.assertTrue(history.flush())
            history.clear()
            self.assertEqual(
                DictationHistory(3, persist_path=str(path)).snapshot(),
                (),
            )

    def test_version_one_strings_migrate_without_losing_text(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            path = Path(temp_dir) / "history.json"
            path.write_text(
                json.dumps({"version": 1, "items": ["旧的第一条", "旧的第二条"]}),
                encoding="utf-8",
            )
            path.chmod(0o600)

            history = DictationHistory(5, persist_path=str(path))
            self.assertEqual(history.snapshot(), ("旧的第一条", "旧的第二条"))
            self.assertTrue(history.remember("新记录", "long"))
            self.assertTrue(history.flush())

            payload = json.loads(path.read_text(encoding="utf-8"))
            self.assertEqual(payload["version"], 2)
            self.assertEqual([item["text"] for item in payload["items"]], ["旧的第一条", "旧的第二条", "新记录"])
            self.assertEqual(payload["items"][-1]["mode"], "long")

    def test_legacy_delete_marker_does_not_retain_a_text_hash(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            path = Path(temp_dir) / "history.json"
            path.write_text(
                json.dumps({"version": 1, "items": ["容易猜到的敏感文字"]}),
                encoding="utf-8",
            )
            path.chmod(0o600)
            entry = dictation_history.load_persisted_history_entries(str(path), 10)[0]

            self.assertEqual(entry.entry_id, "legacy-0000")
            self.assertTrue(
                dictation_history.delete_persisted_history_entry(entry.entry_id, str(path))
            )
            payload = json.loads(path.read_text(encoding="utf-8"))
            self.assertEqual(payload["deleted_ids"], ["legacy-0000"])
            self.assertNotIn("容易猜到", path.read_text(encoding="utf-8"))

    def test_single_delete_marker_blocks_a_stale_engine_snapshot(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            path = Path(temp_dir) / "history.json"
            history = DictationHistory(10, persist_path=str(path))
            history.remember("不能复活的记录", "normal")
            self.assertTrue(history.flush())
            stale_snapshot = history.entries_snapshot()
            entry = stale_snapshot[0]

            self.assertTrue(
                dictation_history.delete_persisted_history_entry(
                    entry.entry_id,
                    str(path),
                )
            )
            history._queue_persist(stale_snapshot)
            self.assertTrue(history.flush())

            inspected = dictation_history.inspect_persisted_history(str(path), 10)
            self.assertEqual(inspected.entries, ())
            self.assertIn(
                entry.entry_id,
                json.loads(path.read_text(encoding="utf-8"))["deleted_ids"],
            )

    def test_deleted_entry_can_be_restored_without_changing_its_text(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            path = Path(temp_dir) / "history.json"
            history = DictationHistory(10, persist_path=str(path))
            history.remember("可撤销的内容", "submit")
            self.assertTrue(history.flush())
            entry = history.entries_snapshot()[0]
            self.assertTrue(
                dictation_history.delete_persisted_history_entry(entry.entry_id, str(path))
            )

            self.assertTrue(
                dictation_history.restore_persisted_history_entry(entry, str(path), 10)
            )
            restored = dictation_history.load_persisted_history_entries(str(path), 10)
            self.assertEqual(restored, (entry,))

    def test_clear_marker_blocks_all_old_rows_but_allows_new_dictation(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            path = Path(temp_dir) / "history.json"
            history = DictationHistory(10, persist_path=str(path))
            history.remember("旧内容", "normal")
            self.assertTrue(history.flush())
            stale_snapshot = history.entries_snapshot()

            dictation_history.clear_persisted_history(str(path))
            history._queue_persist(stale_snapshot)
            self.assertTrue(history.flush())
            self.assertEqual(
                dictation_history.load_persisted_history_entries(str(path), 10),
                (),
            )

            history.remember("清空后的新内容", "ask")
            self.assertTrue(history.flush())
            self.assertEqual(
                dictation_history.load_persisted_history(str(path), 10),
                ("清空后的新内容",),
            )

    def test_untrusted_symlink_and_open_permissions_are_never_read_or_replaced(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir)
            secret = root / "other.txt"
            secret.write_text("不应被当作历史", encoding="utf-8")
            link = root / "history.json"
            link.symlink_to(secret)

            inspected = dictation_history.inspect_persisted_history(str(link), 10)
            self.assertEqual(inspected.error, "symlink")
            with self.assertRaises(dictation_history.HistoryStorageError):
                dictation_history.clear_persisted_history(str(link))
            self.assertEqual(secret.read_text(encoding="utf-8"), "不应被当作历史")

            link.unlink()
            link.write_text('{"version":1,"items":["秘密"]}', encoding="utf-8")
            link.chmod(0o644)
            inspected = dictation_history.inspect_persisted_history(str(link), 10)
            self.assertEqual(inspected.error, "permissions_too_open")
            self.assertEqual(inspected.entries, ())
            self.assertTrue(
                dictation_history.repair_persisted_history_permissions(str(link))
            )
            self.assertEqual(link.stat().st_mode & 0o777, 0o600)
            self.assertEqual(
                dictation_history.load_persisted_history(str(link), 10),
                ("秘密",),
            )

    def test_malformed_existing_file_is_not_silently_overwritten(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            path = Path(temp_dir) / "history.json"
            path.write_text("not-json", encoding="utf-8")
            path.chmod(0o600)
            before = path.read_bytes()

            history = DictationHistory(10, persist_path=str(path))
            history.remember("新内容", "normal")

            self.assertFalse(history.flush())
            self.assertEqual(history.persistence_error(), "invalid_json")
            self.assertEqual(path.read_bytes(), before)

    def test_future_schema_is_not_silently_overwritten(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            path = Path(temp_dir) / "history.json"
            path.write_text(
                json.dumps({"version": 99, "items": ["未来数据"]}),
                encoding="utf-8",
            )
            path.chmod(0o600)
            before = path.read_bytes()
            history = DictationHistory(10, persist_path=str(path))

            history.remember("当前数据")

            self.assertFalse(history.flush())
            self.assertEqual(history.persistence_error(), "invalid_schema")
            self.assertEqual(path.read_bytes(), before)

    def test_unexpected_writer_failure_is_bounded_and_does_not_break_memory_history(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            path = Path(temp_dir) / "history.json"
            history = DictationHistory(10, persist_path=str(path))
            history._write_snapshot = lambda _snapshot: (_ for _ in ()).throw(
                RuntimeError("private /home/alice/path")
            )

            self.assertTrue(history.remember("内存仍可用"))

            self.assertFalse(history.flush())
            self.assertEqual(history.snapshot(), ("内存仍可用",))
            self.assertEqual(history.persistence_error(), "unexpected_error")

    def test_invalid_deletion_markers_are_not_carried_into_next_write(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            path = Path(temp_dir) / "history.json"
            path.write_text(
                json.dumps(
                    {
                        "version": 2,
                        "items": [],
                        "deleted_ids": [
                            "valid-marker",
                            "../../private",
                            {"token": "do-not-copy"},
                        ],
                    }
                ),
                encoding="utf-8",
            )
            path.chmod(0o600)
            history = DictationHistory(10, persist_path=str(path))
            history.remember("新内容")
            self.assertTrue(history.flush())
            payload = json.loads(path.read_text(encoding="utf-8"))

            self.assertEqual(payload["deleted_ids"], ["valid-marker"])
            self.assertNotIn("do-not-copy", path.read_text(encoding="utf-8"))

    def test_writer_evicts_oldest_rows_before_exceeding_file_limit(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            path = Path(temp_dir) / "history.json"
            original_limit = dictation_history.MAX_HISTORY_FILE_BYTES
            dictation_history.MAX_HISTORY_FILE_BYTES = 700
            try:
                history = DictationHistory(10, persist_path=str(path))
                for index in range(8):
                    history.remember(f"{index}-" + ("语" * 90))
                self.assertTrue(history.flush())
                entries = dictation_history.load_persisted_history_entries(
                    str(path),
                    10,
                )
            finally:
                dictation_history.MAX_HISTORY_FILE_BYTES = original_limit

            self.assertLessEqual(path.stat().st_size, 700)
            self.assertTrue(entries)
            self.assertEqual(entries[-1].text[:2], "7-")
            self.assertLess(len(entries), 8)

    def test_existing_custom_parent_permissions_are_not_changed(self):
        with tempfile.TemporaryDirectory() as temp_dir:
            parent = Path(temp_dir) / "custom"
            parent.mkdir(mode=0o755)
            path = parent / "history.json"
            before_mode = parent.stat().st_mode & 0o777
            history = DictationHistory(2, persist_path=str(path))
            history.remember("内容")
            self.assertTrue(history.flush())

            self.assertEqual(parent.stat().st_mode & 0o777, before_mode)
            self.assertEqual(path.stat().st_mode & 0o777, 0o600)
            lock = parent / ".history.json.lock"
            self.assertEqual(lock.stat().st_mode & 0o777, 0o600)

    def test_invalid_path_is_reported_without_touching_the_filesystem(self):
        inspected = dictation_history.inspect_persisted_history("bad\x00path", 10)

        self.assertEqual(inspected.entries, ())
        self.assertEqual(inspected.error, "invalid_path")


if __name__ == "__main__":
    unittest.main()
