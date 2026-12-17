import gc
import os
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch, Mock
import dup_core as core
import next_features as nf
import scan_state as state


class Next(unittest.TestCase):
    def setUp(self):
        t = tempfile.TemporaryDirectory(dir=os.getcwd())
        self.addCleanup(t.cleanup)
        self.base = Path(t.name)
        self.root = self.base / 'data'
        self.root.mkdir()
        for name in ('a','b'):
            (self.root/name).write_bytes(b'abc')
        self.plan = core.find_duplicates(str(self.root)).plan

    def test_precise_reloads_and_repairs(self):
        cache = state.Cache([str(self.root)],self.base)
        self.addCleanup(cache.close)
        def scan():
            return core.find_duplicates(str(self.root),cache=cache).plan
        self.assertEqual(len(scan()),2)
        f = self.root/'b'
        old = f.stat()
        f.write_bytes(b'xyz')
        os.utime(f,ns=(old.st_atime_ns,old.st_mtime_ns))
        cache.precise=True
        with patch.object(cache,'_lookup',side_effect=AssertionError):
            self.assertFalse(scan())
        cache.precise=False
        self.assertFalse(scan())

    def test_recover(self):
        roots=[str(self.root)]
        job=nf.recover(dict(roots=roots,identities=state.root_ids(roots)))
        self.assertTrue(job['protect'] and job['precise'])
        self.assertFalse(job['combined'])
        for bad in (None,{},dict(roots=roots,identities=[[0,0]])):
            with self.assertRaises(ValueError):
                nf.recover(bad)

    def test_parallel_fairness(self):
        gate=threading.Barrier(2,timeout=3)
        original=core.scan_files
        roots=[]
        for i in range(5):
            p=self.base/str(i)
            p.mkdir()
            roots.append(str(p))
        def scan(path,**kw):
            if path in (roots[0],roots[-1]):
                gate.wait()
            return original(path,**kw)
        with patch.object(core,'scan_files',scan):
            core._parallel_scan(roots,report=None,cache=Mock(devices=[1,1,1,1,2]))

    def test_pause_resume_and_cancel(self):
        for stop in [False,True]:
            token=core.CancelToken()
            token.pause()
            results=[]
            t=threading.Thread(target=lambda: results.append(core.scan_files(str(self.root),cancel=token)))
            t.start()
            t.join(.06)
            self.assertTrue(t.is_alive())
            token.cancel() if stop else token.resume()
            t.join(3)
            self.assertEqual(results[0].cancelled,stop)

    def test_quarantine(self):
        with core.DeletionJournal(str(self.base/'logs')) as journal:
            result=core.verify_and_delete(self.plan,method='quarantine',journal=journal)
        self.assertEqual(result.delete.deleted,1)
        moved=list((self.root/nf.VAULT).glob('*/*'))
        self.assertEqual(len(moved),1)
        self.assertEqual(moved[0].read_bytes(),b'abc')
        self.assertIn(str(moved[0]),Path(journal.path).read_text('utf-8-sig'))
        self.assertFalse(core.find_duplicates(str(self.root)).plan)
        self.assertEqual(len(core.scan_files(str(self.root)).entries),1)

    def test_guard_and_log_failure(self):
        with core.DeletionJournal(str(self.base/'logs')) as journal:
            result=core.verify_and_delete(self.plan,method='quarantine',journal=journal,
                                          protection=state.Protection(self.root))
            self.assertFalse(result.delete.removed)
            journal._file.close()
            result=core.verify_and_delete(self.plan,method='quarantine',journal=journal)
            self.assertTrue(result.delete.journal_error)
        self.assertTrue(all(Path(i.path).exists() for i in self.plan))

    def test_totals(self):
        self.assertEqual(nf.totals(self.plan,{1})[0][1:],(1,2,6,3,3))

    def test_preferences_and_dashboard(self):
        import tkinter as tk
        import dup_finder_app as gui
        import review_tools
        root=tk.Tk()
        root.withdraw()
        self.addCleanup(gc.collect)
        try:
            with patch.object(state,'BASE',self.base):
                a=gui.DupFinderApp(root)
                a._set_folder(str(self.root))
                a.precise.set(True)
                a.use_trash_var.set(False)
                nf.save(a)
                a.precise.set(False)
                a.use_trash_var.set(True)
                nf.restore(a)
                self.assertTrue(a.precise.get() and a.use_trash_var.get())
                a.plan=self.plan
                review_tools.dashboard(a)
                root.update()
                self.assertTrue(any(isinstance(w,tk.Toplevel) for w in root.winfo_children()))
        finally:
            for timer in root.tk.splitlist(root.tk.call('after','info')):
                root.after_cancel(timer)
            root.destroy()

    def test_broken_json_backup(self):
        with patch.object(state,'BASE',self.base), patch.object(state,'SESSION',self.base/'legacy.json'):
            job=dict(id='new',roots=[str(self.root)],identities=state.root_ids([str(self.root)]))
            state.checkpoint(job)
            state._session_path('new').write_text('{',encoding='utf8')
            self.assertEqual(state.pending(),job)
            state.finish('new')
            self.assertIsNone(state.pending())

    def test_image_zoom(self):
        try:
            from PIL import Image
        except ImportError:
            self.skipTest("optional Pillow")
        import tkinter as tk
        from tkinter import ttk
        import review_tools
        pic=self.root/'img.png'
        Image.new("RGB",(900,600)).save(pic)
        (self.root/'copy.png').write_bytes(pic.read_bytes())
        pair=[it for it in core.find_duplicates(str(self.root)).plan if it.path.endswith('.png')]
        root=tk.Tk()
        root.withdraw()
        self.addCleanup(gc.collect)
        try:
            review_tools.compare(Mock(root=root,_busy=False,_context_item=pair[0],
                                      _all_groups={pair[0].cluster_id:pair}))
            end=time.monotonic()+4
            while time.monotonic()<end:
                root.update()
                widgets=[w for win in root.winfo_children() for pane in win.winfo_children() for w in pane.winfo_children()]
                views=[w for w in widgets if isinstance(w,tk.Canvas)]
                if len(views)==2:
                    break
                time.sleep(.02)
            self.assertEqual(len(views),2)
            before=[v.photo.width() for v in views]
            next(w for w in widgets if isinstance(w,ttk.Button) and w.cget('text')=='200%').invoke()
            self.assertEqual([v.photo.width() for v in views],[x*2 for x in before])
        finally:
            root.destroy()
