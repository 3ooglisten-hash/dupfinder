import gc
import os
import tempfile
import threading
import time
import tkinter as tk
import unittest
from pathlib import Path
from unittest.mock import patch
import dup_core as core
import dup_finder_app as gui
import scan_state as state


class Plus(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.base = Path(temp.name)
        self.a, self.b = self.base/'a', self.base/'b'
        self.a.mkdir()
        self.b.mkdir()
        for f in (self.a/'1', self.a/'2', self.b/'3'):
            f.write_bytes(b'x'*3000000)
        self.roots = [str(self.a), str(self.b)]

    def scan(self, **options):
        cache = state.Cache(self.roots, self.base)
        try:
            result = core.compare_folders(*self.roots, cache=cache, combined=True, **options)
            return result, cache.hits
        finally:
            cache.close()

    def test_cache_reopen_and_change(self):
        self.assertEqual(self.scan()[1], 0)
        with patch.object(core, 'full_digest', side_effect=AssertionError):
            self.assertEqual(self.scan()[1], 6)
        f = self.b/'3'
        f.write_bytes(b'y'*3000000)
        os.utime(f, (1000000000, 1000000000))
        result, hits = self.scan()
        self.assertEqual(len(result.plan), 2)
        self.assertEqual(hits, 4)

    def test_resume_after_partial(self):
        token = core.CancelToken()
        result, _ = self.scan(cancel=token, report=lambda p: token.cancel() if p.phase=='partial' else None)
        self.assertTrue(result.cancelled)
        result, hits = self.scan()
        self.assertGreater(hits, 0)
        self.assertEqual(len(result.plan), 3)

    def test_devices(self):
        active = peak = 0
        lock = threading.Lock()
        original = core.partial_digest
        def spy(*args):
            nonlocal active, peak
            with lock:
                active += 1
                peak = max(active, peak)
            time.sleep(.07)
            try:
                return original(*args)
            finally:
                with lock:
                    active -= 1
        # HDD(또는 종류를 모르는 디스크)처럼 디스크마다 하나씩 읽는 경우
        with patch.object(core, 'partial_digest', spy), \
                patch.object(state, 'disk_readers', return_value=1):
            self.scan()
            self.assertEqual(peak, 1)
            with patch.object(state, 'disk_key', side_effect=[1,2]):
                cache = state.Cache(self.roots, self.base/'other')
                try:
                    core.compare_folders(*self.roots, cache=cache, combined=True)
                finally:
                    cache.close()
            self.assertEqual(peak, 2)

    def test_guard(self):
        result, _ = self.scan()
        guard = state.Protection(self.a)
        guard.apply(result.plan)
        self.assertTrue(all(i.keep for i in result.plan))
        guard.volume = -1  # simulate second volume
        guard.apply(result.plan)
        self.assertEqual(sum(i.keep for i in result.plan), 2)
        subset = state.deletion_plan(result.plan, guard)
        self.assertEqual([i.path for i in core.verify_items(subset).ok], [str(self.b/'3')])
        result.plan[0].keep = False
        with self.assertRaises(ValueError):
            state.deletion_plan(result.plan, guard)
        self.assertTrue(core._target_stamp_reason(result.plan[0], guard))

    def test_pages(self):
        self.addCleanup(gc.collect)   # 닫은 화면 객체를 메인 스레드에서 정리
        root = tk.Tk()
        root.withdraw()
        app = gui.DupFinderApp(root)
        self.addCleanup(root.destroy)
        def stop_callbacks():
            for timer in root.tk.splitlist(root.tk.call("after", "info")):
                root.after_cancel(timer)
        self.addCleanup(stop_callbacks)
        app.plan = [core.PlanItem(str(self.a/str(i)),1,1,1,1,'a'*64,i==0) for i in range(3002)]
        app._show_plan(True)
        app._turn(1)
        app._insert_tree_chunk(app._tree_gen)
        self.assertEqual(len(app._row_items), 2)
        app._make_keeper(app.plan[-1])
        self.assertEqual([i for i in app.plan if i.keep], [app.plan[-1]])
        app._turn(-1)
        self.assertEqual(len(app._tree_ops[0][1]),3000)

