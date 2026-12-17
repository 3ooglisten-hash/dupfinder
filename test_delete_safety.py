"""삭제 직전 파일 교체 감지, 기본 휴지통, 재검증 취소, 그룹별 검증→삭제,
이어하기 기록 실패 대비·검사별 분리 테스트."""
import gc
import inspect
import os
import tempfile
import time
import tkinter as tk
import unittest
from pathlib import Path
from unittest.mock import patch

import dup_core as core
import dup_finder_app as gui
import scan_state as state


def _swap_same_stamp(path: str, content: bytes) -> None:
    """같은 크기·같은 수정 시간을 가진 다른 내용의 파일로 바꿔치기한다."""
    st = os.stat(path)
    tmp = path + ".swap"
    with open(tmp, "wb") as f:
        f.write(content)
    os.utime(tmp, ns=(st.st_atime_ns, st.st_mtime_ns))
    os.replace(tmp, path)
    after = os.stat(path)
    assert (after.st_size, after.st_mtime_ns) == (st.st_size, st.st_mtime_ns)


class Base(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = temp.name

    def write(self, name: str, data: bytes) -> str:
        path = os.path.join(self.root, name)
        with open(path, "wb") as f:
            f.write(data)
        return path

    def dupset(self):
        keep = self.write("keep.bin", b"A" * 4096)
        target = self.write("copy.bin", b"A" * 4096)
        plan = core.find_duplicates(self.root).plan
        for it in plan:
            it.keep = it.path == keep
        return keep, target, plan


class SwapDetection(Base):
    def test_keeper_swapped_after_verify_blocks_group(self):
        keep, target, plan = self.dupset()
        verify = core.verify_items(plan)
        self.assertEqual([i.path for i in verify.ok], [target])
        _swap_same_stamp(keep, b"B" * 4096)
        res = core.delete_files(verify.ok, keepers=verify.keepers,
                                stamps=verify.stamps, method="permanent")
        self.assertEqual(res.deleted, 0)
        self.assertEqual(res.skipped, 1)
        self.assertTrue(os.path.exists(target))

    def test_target_swapped_after_verify_is_skipped(self):
        keep, target, plan = self.dupset()
        verify = core.verify_items(plan)
        _swap_same_stamp(target, b"C" * 4096)
        res = core.delete_files(verify.ok, keepers=verify.keepers,
                                stamps=verify.stamps, method="permanent")
        self.assertEqual(res.deleted, 0)
        self.assertIn("다른 파일로 바뀌었습니다", res.skips[0][1])
        self.assertTrue(os.path.exists(target))

    def test_file_swapped_while_hashing_is_rejected(self):
        keep, target, plan = self.dupset()
        real = core.full_digest

        def swapping(path, algo=core.DEFAULT_HASH_ALGO, cancel=None):
            digest = real(path, algo, cancel)
            if path == target:
                _swap_same_stamp(target, b"D" * 4096)
            return digest

        with patch.object(core, "full_digest", swapping):
            verify = core.verify_items(plan)
        self.assertFalse(verify.ok)
        self.assertEqual([i.path for i in verify.changed], [target])

    def test_keeper_swapped_while_hashing_blocks_group(self):
        keep, target, plan = self.dupset()
        real = core.full_digest

        def swapping(path, algo=core.DEFAULT_HASH_ALGO, cancel=None):
            digest = real(path, algo, cancel)
            if path == keep:
                _swap_same_stamp(keep, b"E" * 4096)
            return digest

        with patch.object(core, "full_digest", swapping):
            verify = core.verify_items(plan)
        self.assertFalse(verify.ok)
        self.assertEqual(len(verify.blocked), 1)
        self.assertIn("검증 중에 바뀌었습니다", verify.blocked[0].reason)

    def test_verify_and_delete_end_to_end_stays_safe(self):
        keep, target, plan = self.dupset()
        run = core.verify_and_delete(plan, method="permanent")
        self.assertEqual(run.delete.deleted, 1)
        self.assertTrue(os.path.exists(keep))
        self.assertFalse(os.path.exists(target))


class Defaults(unittest.TestCase):
    def test_trash_is_the_default(self):
        for func in (core.delete_files, core.verify_and_delete):
            default = inspect.signature(func).parameters["method"].default
            self.assertEqual(default, "trash", func.__name__)
        self.assertEqual(core.DeleteResult().method, "trash")


class _LateCancel:
    """몇 번 확인한 뒤부터 취소된 것으로 보이는 토큰."""

    def __init__(self, after: int):
        self.after = after
        self.checks = 0

    @property
    def cancelled(self):
        self.checks += 1
        return self.checks > self.after


class VerifyCancel(Base):
    def test_cancel_reaches_hash_inside_verify(self):
        big = b"x" * (core.CHUNK_SIZE * 4)
        keep = self.write("keep.bin", big)
        self.write("copy.bin", big)
        plan = core.find_duplicates(self.root).plan
        for it in plan:
            it.keep = it.path == keep
        token = _LateCancel(after=2)   # 유지 파일을 읽는 도중 취소
        verify = core.verify_items(plan, cancel=token)
        self.assertTrue(verify.cancelled)
        self.assertFalse(verify.errors)
        self.assertFalse(verify.blocked)
        self.assertFalse(verify.ok)
        self.assertLess(token.checks, 10)


class PerGroup(Base):
    def test_each_group_is_deleted_right_after_its_verify(self):
        for g in ("1", "2"):
            for n in ("a", "b"):
                self.write(f"{g}{n}.bin", g.encode() * 2048)
        plan = core.find_duplicates(self.root).plan
        calls = []
        real_verify, real_delete = core.verify_items, core.delete_files

        def verify(items, **kw):
            calls.append(("verify", items[0].cluster_id))
            return real_verify(items, **kw)

        def delete(items, **kw):
            calls.append(("delete", items[0].cluster_id))
            self.assertIn("stamps", kw)
            return real_delete(items, **kw)

        with patch.object(core, "verify_items", verify), \
                patch.object(core, "delete_files", delete):
            run = core.verify_and_delete(plan, method="permanent")
        self.assertEqual([c[0] for c in calls],
                         ["verify", "delete", "verify", "delete"])
        self.assertEqual(run.delete.deleted, 2)
        self.assertEqual(len(run.verify.ok), 2)


class Sessions(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        base = Path(temp.name)
        for name, value in (("BASE", base), ("SESSION", base / "unfinished.json")):
            p = patch.object(state, name, value)
            p.start()
            self.addCleanup(p.stop)
        self.base = base

    def test_two_scans_keep_separate_resume_records(self):
        state.checkpoint({"id": "first", "roots": ["a"]})
        time.sleep(0.02)
        state.checkpoint({"id": "second", "roots": ["b"]})
        self.assertEqual(state.pending()["id"], "second")
        state.finish("second")
        self.assertEqual(state.pending()["id"], "first")
        state.finish("first")
        self.assertIsNone(state.pending())

    def test_legacy_single_file_is_still_read(self):
        state.SESSION.write_text('{"id": "old", "roots": ["c"]}', "utf8")
        self.assertEqual(state.pending()["id"], "old")
        state.finish("other")
        self.assertTrue(state.SESSION.exists())
        state.finish("old")
        self.assertFalse(state.SESSION.exists())

    def test_clear_history_removes_resume_records(self):
        state.checkpoint({"id": "x"})
        self.assertGreater(state.history_size(self.base), 0)
        self.assertEqual(state.clear_history(self.base), [])
        self.assertIsNone(state.pending())


class CheckpointFailure(unittest.TestCase):
    def test_scan_continues_when_resume_record_cannot_be_saved(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            data = base / "data"
            data.mkdir()
            for n in "12":
                (data / n).write_bytes(b"same" * 100)
            self.addCleanup(gc.collect)   # 닫은 화면 객체를 메인 스레드에서 정리
            root = tk.Tk()
            root.withdraw()
            try:
                with patch.object(state, "BASE", base / "state"), \
                        patch.object(state, "checkpoint",
                                     side_effect=OSError("디스크 가득 참")), \
                        patch.object(gui.messagebox, "showerror") as error:
                    app = gui.DupFinderApp(root)
                    app._set_folder(str(data))
                    app.on_find()
                    until = time.monotonic() + 8
                    while app._busy and time.monotonic() < until:
                        root.update()
                        time.sleep(0.01)
                    root.update()
                    error.assert_not_called()
                    self.assertEqual(len(app.plan), 2)
                    log = app.log.get("1.0", "end")
                    self.assertIn("이어하기 정보를 저장하지 못했습니다", log)
            finally:
                for timer in root.tk.splitlist(root.tk.call("after", "info")):
                    root.after_cancel(timer)
                root.destroy()


if __name__ == "__main__":
    unittest.main()
