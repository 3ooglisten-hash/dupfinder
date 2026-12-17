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
        for i in range(50):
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
                                   "--partial-files", "5", "--threads", "1,4",
                                   "--small-files", "20", "--out", str(out)])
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
        conc = data["roots"][0]["concurrency"]
        self.assertEqual([r["threads"] for r in conc["levels"]], [1, 4])
        self.assertEqual(conc["files_per_level"], 20)
        self.assertEqual(sum(r["files"] for r in conc["levels"]), 40)
        self.assertIsNone(data["roots"][1]["concurrency"])   # 작은 파일 없음
        self.assertIn("작은 파일 동시 열기", reports[1].read_text("utf-8"))

    def test_samples_do_not_overlap(self):
        entries = benchmark.core.scan_files(self.roots[0]).entries
        sets, partial, pool = benchmark.split_samples(entries, 4 * benchmark.MiB,
                                                      10, 0)
        groups = [*sets, partial, pool]
        seen = [p for group in groups for p in group]
        self.assertEqual(len(seen), len(set(seen)))
        self.assertEqual(len(partial), 10)
        sizes = {e.path: e.size for e in entries}
        self.assertTrue(all(sizes[p] <= benchmark.SMALL_FILE for p in pool))

    def test_concurrency_shrinks_or_skips_when_files_are_few(self):
        paths = [str(p) for p in (self.base / "first").glob("small*.txt")]
        result = benchmark.small_concurrency(paths, [1, 2], 1000)
        self.assertEqual(result["files_per_level"], 25)
        self.assertIsNone(benchmark.small_concurrency(paths[:30], [1, 2], 1000))

    def test_thread_levels_are_checked(self):
        self.assertEqual(benchmark.parse_levels("8, 1,2,2"), [1, 2, 8])
        for bad in ("0,2", "a", "", "128"):
            with self.assertRaises(Exception):
                benchmark.parse_levels(bad)

    def test_rejects_missing_folder(self):
        with contextlib.redirect_stdout(io.StringIO()):
            code = benchmark.main([str(self.base / "nope")])
        self.assertEqual(code, 2)


if __name__ == "__main__":
    unittest.main()
