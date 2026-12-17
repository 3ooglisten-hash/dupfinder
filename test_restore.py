"""격리한 파일을 원래 자리로 되돌리는 기능."""
import csv
import os
import tempfile
import unittest
from pathlib import Path

import dup_core as core
import next_features as nf

CONTENT = b"quarantine me " * 50


class RestoreTest(unittest.TestCase):
    def setUp(self):
        t = tempfile.TemporaryDirectory(dir=os.getcwd())
        self.addCleanup(t.cleanup)
        self.base = Path(t.name)
        self.root = self.base / "data"
        self.root.mkdir()
        for name in ("a.bin", "b.bin"):
            (self.root / name).write_bytes(CONTENT)
        self.logs = self.base / "logs"
        plan = core.find_duplicates(str(self.root)).plan
        self.target = next(it.path for it in plan if not it.keep)
        with core.DeletionJournal(str(self.logs)) as journal:
            run = core.verify_and_delete(plan, method="quarantine", journal=journal)
        self.assertEqual(run.delete.deleted, 1)
        self.assertFalse(os.path.exists(self.target))

    def _rows(self):
        rows = []
        for log in self.logs.glob("*.csv"):
            with open(log, encoding="utf-8-sig", newline="") as f:
                rows.extend(csv.DictReader(f))
        return rows

    def test_lists_and_restores(self):
        entries = nf.quarantined(str(self.logs))
        self.assertEqual(len(entries), 1)
        entry = entries[0]
        self.assertEqual(os.path.normcase(entry.original), os.path.normcase(self.target))
        self.assertTrue(os.path.exists(entry.moved))

        done, failed = nf.restore_quarantined(entries, str(self.logs))
        self.assertEqual((len(done), failed), (1, []))
        self.assertEqual(Path(self.target).read_bytes(), CONTENT)
        self.assertFalse((self.root / nf.VAULT).exists())   # 빈 격리 폴더 정리
        self.assertEqual(nf.quarantined(str(self.logs)), [])
        self.assertIn("복원", [r["result"] for r in self._rows()])

    def test_never_overwrites_existing_file(self):
        Path(self.target).write_bytes(b"new file at the same place")
        entry = nf.quarantined(str(self.logs))[0]
        done, failed = nf.restore_quarantined([entry], str(self.logs))
        self.assertEqual(done, [])
        self.assertEqual(len(failed), 1)
        self.assertEqual(Path(self.target).read_bytes(), b"new file at the same place")
        self.assertEqual(Path(entry.moved).read_bytes(), CONTENT)

    def test_ignores_rows_outside_vault(self):
        """손으로 고친 기록이 임의의 파일을 옮기게 하지 않는다."""
        other = self.base / "elsewhere.txt"
        other.write_bytes(b"not quarantined")
        fake = self.logs / "delete-fake.csv"
        with open(fake, "w", encoding="utf-8-sig", newline="") as f:
            w = csv.writer(f)
            w.writerow(core.JOURNAL_FIELDS)
            w.writerow(["t", "격리 예정", "격리", str(self.root / "x.txt"), 3, "", 1, "",
                        str(other)])
        self.assertEqual(len(nf.quarantined(str(self.logs))), 1)
        bad = nf.Quarantined(str(self.root / "x.txt"), str(other), 3, "t", str(fake))
        done, failed = nf.restore_quarantined([bad], str(self.logs))
        self.assertEqual(done, [])
        self.assertTrue(other.exists())
        self.assertFalse((self.root / "x.txt").exists())

    def test_lists_move_without_success_row(self):
        """옮긴 직후 앱이 꺼져 성공 줄이 없어도, 옮겨진 파일이 있으면 보인다."""
        for log in self.logs.glob("*.csv"):
            with open(log, encoding="utf-8-sig", newline="") as f:
                rows = [r for r in csv.reader(f) if r[1:2] != ["격리"]]
            with open(log, "w", encoding="utf-8-sig", newline="") as f:
                csv.writer(f).writerows(rows)
        self.assertEqual(len(nf.quarantined(str(self.logs))), 1)

    def test_already_moved_back_is_not_listed(self):
        entry = nf.quarantined(str(self.logs))[0]
        os.rename(entry.moved, self.target)
        self.assertEqual(nf.quarantined(str(self.logs)), [])

    def test_restore_window(self):
        import gc
        import tkinter as tk
        from unittest.mock import patch
        import dup_finder_app as gui
        import review_tools
        import scan_state as state
        root = tk.Tk()
        root.withdraw()
        self.addCleanup(gc.collect)
        try:
            with patch.object(state, "BASE", self.base / "state"), \
                    patch.object(review_tools.messagebox, "askyesno", return_value=True), \
                    patch.object(review_tools.messagebox, "showinfo") as info:
                app = gui.DupFinderApp(root)
                self.assertIn("restore", app._buttons)
                win = review_tools.quarantine_restore(app, str(self.logs))
                box = next(w for w in win.winfo_children() if isinstance(w, tk.Listbox))
                self.assertEqual(box.size(), 1)
                box.selection_set(0, "end")
                win.restore_run()
                self.assertIn("성공 1개", info.call_args[0][1])
                self.assertEqual(Path(self.target).read_bytes(), CONTENT)
                self.assertIn("격리 폴더에 남아 있는 파일이 없습니다", box.get(0))
                win.destroy()
        finally:
            for timer in root.tk.splitlist(root.tk.call("after", "info")):
                try:
                    root.after_cancel(str(timer))
                except (TypeError, tk.TclError):
                    pass
            root.destroy()

    def test_missing_log_folder(self):
        self.assertEqual(nf.quarantined(str(self.base / "none")), [])


if __name__ == "__main__":
    unittest.main()
