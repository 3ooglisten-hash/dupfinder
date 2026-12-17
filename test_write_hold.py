"""검증부터 삭제까지 파일을 쓰기 금지로 붙잡는지(WriteHold) 확인한다."""
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import dup_core as core

WINDOWS = sys.platform == "win32"


def _overwrite_same_size(path: str) -> bool:
    """같은 크기의 다른 내용으로 덮어쓰고 수정 시간을 되돌린다. 성공하면 True."""
    st = os.stat(path)
    try:
        with open(path, "r+b") as f:
            f.write(b"X" * st.st_size)
    except PermissionError:
        return False
    os.utime(path, ns=(st.st_atime_ns, st.st_mtime_ns))
    return True


@unittest.skipUnless(WINDOWS, "Windows 공유 모드")
class WriteHoldTest(unittest.TestCase):
    def setUp(self):
        t = tempfile.TemporaryDirectory(dir=os.getcwd())
        self.addCleanup(t.cleanup)
        self.root = Path(t.name)
        for name in ("a.bin", "b.bin"):
            (self.root / name).write_bytes(b"same content " * 100)
        self.plan = core.find_duplicates(str(self.root)).plan
        self.keeper = next(it.path for it in self.plan if it.keep)
        self.target = next(it.path for it in self.plan if not it.keep)

    def _run(self, method="permanent", journal=None):
        return core.verify_and_delete(self.plan, method=method, journal=journal)

    def test_overwrite_between_verify_and_delete_is_blocked(self):
        """검증이 끝난 뒤 내용을 바꾸려 해도 삭제가 끝날 때까지 쓸 수 없다."""
        original = core.verify_items
        attempts = []

        def verify_then_tamper(*args, **kw):
            result = original(*args, **kw)
            attempts.append(_overwrite_same_size(self.keeper))
            attempts.append(_overwrite_same_size(self.target))
            return result

        with patch.object(core, "verify_items", verify_then_tamper):
            run = self._run()
        self.assertEqual(attempts, [False, False])
        self.assertEqual(run.delete.deleted, 1)
        self.assertFalse(os.path.exists(self.target))
        self.assertEqual(Path(self.keeper).read_bytes(), b"same content " * 100)

    def test_other_process_cannot_write_while_held(self):
        with core.WriteHold([self.keeper]) as hold:
            self.assertFalse(hold.busy)
            code = f"open({self.keeper!r}, 'ab').write(b'x')"
            done = subprocess.run([sys.executable, "-c", code], capture_output=True)
            self.assertNotEqual(done.returncode, 0)
            self.assertEqual(Path(self.keeper).read_bytes(), b"same content " * 100)
        # 놓은 뒤에는 다시 쓸 수 있다.
        with open(self.keeper, "ab"):
            pass

    def test_target_open_for_writing_is_skipped(self):
        logs = self.root / "logs"
        with open(self.target, "r+b"), core.DeletionJournal(str(logs)) as journal:
            run = self._run(journal=journal)
        self.assertEqual([it.path for it in run.verify.busy], [self.target])
        self.assertEqual(run.delete.deleted, 0)
        self.assertTrue(os.path.exists(self.target))
        self.assertIn(core.BUSY_REASON, Path(journal.path).read_text("utf-8-sig"))

    def test_keeper_open_for_writing_blocks_group(self):
        with open(self.keeper, "r+b"):
            run = self._run()
        self.assertEqual(len(run.verify.blocked), 1)
        self.assertIn(core.BUSY_REASON, run.verify.blocked[0].reason)
        self.assertTrue(os.path.exists(self.target))

    def test_quarantine_works_while_held(self):
        with core.DeletionJournal(str(self.root / "logs")) as journal:
            run = self._run(method="quarantine", journal=journal)
        self.assertEqual(run.delete.deleted, 1)
        self.assertFalse(os.path.exists(self.target))
        with open(self.keeper, "ab"):      # 핸들을 놓았는지
            pass

    def test_long_path(self):
        deep = self.root
        while len(str(deep)) < 280:
            deep = deep / ("d" * 40)
        os.makedirs("\\\\?\\" + str(deep))
        for name in ("x.bin", "y.bin"):
            with open("\\\\?\\" + str(deep / name), "wb") as f:
                f.write(b"long path " * 10)
        paths = [str(deep / "x.bin"), str(deep / "y.bin")]
        with core.WriteHold(paths) as hold:
            self.assertEqual(len(hold._handles), 2)

    @unittest.skipUnless(os.environ.get("DUPFINDER_REAL_TRASH") == "1",
                         "실제 휴지통 사용 (DUPFINDER_REAL_TRASH=1일 때만)")
    def test_real_trash_while_held(self):
        run = self._run(method="trash")
        self.assertEqual(run.delete.deleted, 1, run.delete.failures)
        self.assertFalse(os.path.exists(self.target))


if __name__ == "__main__":
    unittest.main()
