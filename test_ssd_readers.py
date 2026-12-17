"""SSD에서 작은 파일 부분 해시를 동시에 여는 동작 테스트."""
import os
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

import dup_core as core
import scan_state as state


class Spy:
    """동시에 몇 개가 실행되는지 센다."""

    def __init__(self, original, delay=0.03):
        self.original = original
        self.delay = delay
        self.active = self.peak = self.calls = 0
        self.lock = threading.Lock()

    def __call__(self, *args, **kwargs):
        with self.lock:
            self.active += 1
            self.calls += 1
            self.peak = max(self.peak, self.active)
        time.sleep(self.delay)
        try:
            return self.original(*args, **kwargs)
        finally:
            with self.lock:
                self.active -= 1


class SsdReaders(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.base = Path(temp.name)
        self.root = self.base / "data"
        self.root.mkdir()
        # 크기별로 3개씩 같은 내용 = 그룹 8개, 파일 24개
        for i in range(8):
            data = os.urandom(1000 + i)
            for j in range(3):
                (self.root / f"g{i}_{j}.bin").write_bytes(data)
        # 크기는 같지만 내용이 다른 파일(부분 해시에서 걸러짐)
        (self.root / "lonely_a.bin").write_bytes(b"a" * 5000)
        (self.root / "lonely_b.bin").write_bytes(b"b" * 5000)
        self.count = 0

    def run_scan(self, readers, **options):
        self.count += 1
        with patch.object(state, "disk_readers", return_value=readers):
            cache = state.Cache([str(self.root)], self.base / f"history{self.count}")
        try:
            return core.find_duplicates(str(self.root), cache=cache, **options)
        finally:
            cache.close()

    @staticmethod
    def summary(result):
        return sorted((c.size, c.digest, tuple(e.path for e in c.entries))
                      for c in result.clusters)

    def test_ssd_opens_several_files_at_once_with_same_result(self):
        one = self.run_scan(1)
        spy = Spy(core.partial_digest)
        with patch.object(core, "partial_digest", spy):
            many = self.run_scan(3)
        self.assertGreater(spy.peak, 1)
        self.assertLessEqual(spy.peak, 3)
        self.assertEqual(spy.calls, 26)
        self.assertEqual(self.summary(many), self.summary(one))
        self.assertEqual(len(many.clusters), 8)
        self.assertEqual(many.hash_errors, [])

    def test_hdd_keeps_one_file_at_a_time(self):
        spy = Spy(core.partial_digest)
        with patch.object(core, "partial_digest", spy):
            result = self.run_scan(1)
        self.assertEqual(spy.peak, 1)
        self.assertEqual(len(result.clusters), 8)

    def test_full_hash_of_big_files_stays_one_at_a_time(self):
        big = os.urandom(2 * core.CHUNK_SIZE + 10)
        for j in range(3):
            (self.root / f"big{j}.bin").write_bytes(big)
        spy = Spy(core.full_digest, delay=0.02)
        with patch.object(core, "full_digest", spy):
            result = self.run_scan(4)
        self.assertEqual(spy.calls, 3)
        self.assertEqual(spy.peak, 1)
        sizes = {c.size for c in result.clusters}
        self.assertIn(len(big), sizes)

    def test_progress_reaches_total(self):
        seen = []
        self.run_scan(4, report=lambda p: seen.append((p.phase, p.done, p.total)))
        partial = [s for s in seen if s[0] == "partial"]
        self.assertEqual(partial[-1][1], partial[-1][2])
        self.assertEqual(partial[-1][1], 26)

    def test_failure_of_one_file_is_recorded_and_others_continue(self):
        broken = str(self.root / "g0_0.bin")
        original = core.partial_digest

        def flaky(path, *args, **kwargs):
            if path == broken:
                raise OSError("읽을 수 없음")
            return original(path, *args, **kwargs)

        with patch.object(core, "partial_digest", flaky):
            result = self.run_scan(4)
        self.assertEqual([p for p, _ in result.hash_errors], [broken])
        self.assertEqual(len(result.clusters), 8)   # g0은 2개로 남는다
        g0 = [c for c in result.clusters if any("g0_" in e.path for e in c.entries)]
        self.assertEqual(len(g0[0].entries), 2)

    def test_cancel_during_concurrent_partial_hash(self):
        token = core.CancelToken()

        def report(progress):
            if progress.phase == "partial":
                token.cancel()

        spy = Spy(core.partial_digest, delay=0.02)
        with patch.object(core, "partial_digest", spy):
            result = self.run_scan(4, cancel=token, report=report)
        self.assertTrue(result.cancelled)
        self.assertLess(spy.calls, 26)

    def test_readers_follow_disk_type(self):
        with patch.object(state, "seek_penalty", return_value=False):
            self.assertEqual(state.disk_readers("x"), state.SSD_READERS)
        for value in (True, None):
            with patch.object(state, "seek_penalty", return_value=value):
                self.assertEqual(state.disk_readers("x"), 1)

    def test_same_disk_gets_one_value(self):
        other = self.base / "other"
        other.mkdir()
        with patch.object(state, "disk_key", return_value=("disk", 7)), \
                patch.object(state, "disk_readers", side_effect=[5, 1]):
            cache = state.Cache([str(self.root), str(other)], self.base / "h")
        try:
            self.assertEqual(cache.readers, {("disk", 7): 5})
        finally:
            cache.close()

    @unittest.skipUnless(os.name == "nt", "Windows 전용")
    def test_seek_penalty_on_real_volume_does_not_raise(self):
        self.assertIn(state.seek_penalty(str(self.root)), (True, False, None))


if __name__ == "__main__":
    unittest.main()
