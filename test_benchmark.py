"""benchmark.py 스모크 테스트: 읽기만 하고, 보고서에 파일 목록·경로를 남기지 않는다."""
import contextlib
import io
import json
import os
import tempfile
import unittest
from pathlib import Path

import benchmark


class BenchmarkSmoke(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.base = Path(temp.name)
        self.roots = []
        for side in ("first", "second"):
            folder = self.base / side
            folder.mkdir()
            self.roots.append(str(folder))
        data = os.urandom(2 * benchmark.MiB)
        for i in range(4):
            (self.base / "first" / f"big{i}.bin").write_bytes(data[:-(i + 1)])
            (self.base / "second" / f"big{i}.bin").write_bytes(data[:-(i + 1)])
        for i in range(5):
            (self.base / "first" / f"small{i}.txt").write_bytes(b"x" * (100 + i))

    def snapshot(self):
        return {str(p): (p.stat().st_size, p.stat().st_mtime_ns)
                for p in self.base.rglob("*") if p.is_file()}

    def test_run_writes_reports_and_changes_nothing(self):
        before = self.snapshot()
        out = self.base.parent / (self.base.name + "-out")
        self.addCleanup(lambda: [p.unlink() for p in out.glob("*")] and out.rmdir())
        with contextlib.redirect_stdout(io.StringIO()):
            code = benchmark.main([*self.roots, "--sample-mb", "2",
                                   "--partial-files", "5", "--out", str(out)])
        self.assertEqual(code, 0)
        self.assertEqual(self.snapshot(), before)

        reports = sorted(out.glob("benchmark-*"))
        self.assertEqual([p.suffix for p in reports], [".json", ".md"])
        data = json.loads(reports[0].read_text("utf-8"))
        self.assertEqual(len(data["roots"]), 2)
        self.assertNotIn("entries", data["roots"][0]["scan"])
        self.assertIn("first", data["pipeline"])
        self.assertGreater(data["pipeline"]["with_history"]["history_hits"], 0)
        text = reports[0].read_text("utf-8") + reports[1].read_text("utf-8")
        self.assertNotIn(self.base.name, text)      # 기본은 경로를 남기지 않음
        self.assertIn("1순위", reports[1].read_text("utf-8"))

    def test_rejects_missing_folder(self):
        with contextlib.redirect_stdout(io.StringIO()):
            code = benchmark.main([str(self.base / "nope")])
        self.assertEqual(code, 2)


if __name__ == "__main__":
    unittest.main()
