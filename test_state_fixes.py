"""검사 기록 실패 대비, 기록 정리, 원본 보호 안내, 유지 파일 1개 보장 테스트."""
import gc
import sqlite3
import tempfile
import time
import tkinter as tk
import unittest
from pathlib import Path
from unittest.mock import patch

import dup_core as core
import dup_finder_app as gui
import scan_state as state


class CacheFallback(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.base = Path(temp.name)
        self.root = self.base / "data"
        self.root.mkdir()
        for name in "12":
            (self.root / name).write_bytes(b"same" * 100)

    def test_locked_database_does_not_stop_scan(self):
        db_dir = self.base / "db"
        cache = state.Cache([str(self.root)], db_dir)
        other = sqlite3.connect(str(db_dir / state.DB_NAME), timeout=0,
                                isolation_level=None)
        other.execute("BEGIN EXCLUSIVE")
        cache.db.execute("PRAGMA busy_timeout=50")
        try:
            result = core.find_duplicates(str(self.root), cache=cache)
        finally:
            other.rollback()
            other.close()
            cache.close()
        self.assertEqual(len(result.plan), 2)
        self.assertTrue(cache.error)
        self.assertFalse(cache.enabled)

    def test_unusable_directory_does_not_stop_scan(self):
        blocker = self.base / "not-a-dir"
        blocker.write_text("x")
        cache = state.Cache([str(self.root)], blocker)
        self.assertFalse(cache.enabled)
        self.assertTrue(cache.error)
        result = core.find_duplicates(str(self.root), cache=cache)
        self.assertEqual(len(result.plan), 2)

    def test_old_records_are_upgraded_and_pruned(self):
        db_dir = self.base / "old"
        db_dir.mkdir()
        db = sqlite3.connect(str(db_dir / state.DB_NAME))
        db.execute("CREATE TABLE hashes (path TEXT, stage TEXT, stamp TEXT, "
                   "digest TEXT, PRIMARY KEY(path,stage))")
        db.execute("INSERT INTO hashes VALUES('old','s','k','d')")
        db.commit()
        db.close()
        cache = state.Cache([str(self.root)], db_dir)
        try:
            self.assertTrue(cache.enabled)
            rows = cache.db.execute("SELECT COUNT(*) FROM hashes").fetchone()[0]
            self.assertEqual(rows, 0)   # 마지막 사용 시각이 없는 이전 기록은 정리
            cache.db.execute("INSERT INTO hashes VALUES('fresh','s','k','d',?)",
                             (int(time.time()),))
        finally:
            cache.close()
        cache = state.Cache([str(self.root)], db_dir)
        try:
            rows = cache.db.execute("SELECT path FROM hashes").fetchall()
            self.assertEqual(rows, [("fresh",)])
        finally:
            cache.close()

    def test_clear_history(self):
        db_dir = self.base / "clear"
        cache = state.Cache([str(self.root)], db_dir)
        core.find_duplicates(str(self.root), cache=cache)
        cache.close()
        (db_dir / state.SESSION.name).write_text("{}")
        self.assertGreater(state.history_size(db_dir), 0)
        self.assertEqual(state.clear_history(db_dir), [])
        self.assertEqual(state.history_size(db_dir), 0)


class SingleKeeper(unittest.TestCase):
    def test_outside_keeper_is_not_passed_to_delete(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            files = []
            for name in ("a", "b", "c"):
                f = base / name
                f.write_bytes(b"same")
                files.append(str(f))
            guard = state.Protection(tmp)
            outside = files[2]
            real_contains = guard.contains
            guard.contains = lambda p: p != outside and real_contains(p)
            plan = [core.PlanItem(files[0], 4, 1, 1, 1, "", True),
                    core.PlanItem(files[1], 4, 1, 1, 1, "", True),
                    core.PlanItem(outside, 4, 1, 1, 1, "", True)]
            subset = state.deletion_plan(plan, guard)
            self.assertEqual([i.path for i in subset], [files[0]])
            self.assertEqual(sum(i.keep for i in subset), 1)


class GuiFixes(unittest.TestCase):
    def setUp(self):
        self.root = tk.Tk()
        self.root.withdraw()
        self.app = gui.DupFinderApp(self.root)
        self.addCleanup(self.close)

    def close(self):
        for timer in self.root.tk.splitlist(self.root.tk.call("after", "info")):
            self.root.after_cancel(timer)
        self.root.destroy()
        # 닫은 화면 객체를 메인 스레드에서 정리한다. 남겨 두면 나중 테스트의
        # 작업 스레드가 정리하다가 Tcl이 멈춘다.
        self.app = self.root = None
        gc.collect()

    def test_toggle_follows_busy_state(self):
        toggle = self.app._buttons["protect"]
        toggle.configure(state="disabled")
        self.assertFalse(toggle._enabled)
        toggle.configure(state="normal")
        self.assertTrue(toggle._enabled)

    def test_protect_with_nothing_deletable_is_refused(self):
        with tempfile.TemporaryDirectory() as tmp:
            self.app._set_folder(tmp)
            self.app.compare_dirs = []
            self.app._protect.set(True)
            with patch.object(gui.messagebox, "showwarning") as warn, \
                    patch.object(self.app, "_start_task") as start:
                self.app.on_find()
            warn.assert_called_once()
            start.assert_not_called()
            self.assertIn("지울 수 있는 파일이 없습니다", warn.call_args.args[1])

    def test_page_nav_hidden_for_single_page(self):
        self.app.plan = [core.PlanItem(f"C:/x/{i}", 1, 1, 1, 1, "a" * 64, i == 0)
                         for i in range(2)]
        self.app._show_plan(True)
        self.assertFalse(self.app._page_nav.winfo_manager())
        with patch.object(gui, "TREE_DISPLAY_LIMIT", 1):
            self.app._show_plan(True)
        self.assertEqual(self.app._page_nav.winfo_manager(), "pack")


if __name__ == "__main__":
    unittest.main()
