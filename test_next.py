import gc
import json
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

    def _full_job(self):
        roots = [str(self.root)]
        return dict(id='job1', roots=roots, identities=state.root_ids(roots),
                    combined=False, protect=True, precise=False, excluded='.tmp',
                    excluded_dirs=[str(self.root / 'skip')])

    def test_damaged_types_use_backup(self):
        """항목이 빠지거나 자료형이 깨지면, 온전한 백업으로 이어한다."""
        def no_dirs(job):
            del job['excluded_dirs']
        def roots_str(job):
            job['roots'] = job['roots'][0]
        def flag_str(job):
            job['protect'] = 'yes'
        with patch.object(state, 'BASE', self.base), \
                patch.object(state, 'SESSION', self.base / 'legacy.json'):
            for damage in (no_dirs, roots_str, flag_str):
                job = self._full_job()
                state.checkpoint(job)
                broken = dict(job)
                damage(broken)
                state._session_path('job1').write_text(json.dumps(broken), encoding='utf8')
                self.assertEqual(state.pending(), job, damage.__name__)
                self.assertEqual(nf.recover(state.pending())['excluded_dirs'],
                                 job['excluded_dirs'])
                state.finish('job1')

    def test_recover_refuses_new_format_without_exclusions(self):
        job = self._full_job()
        del job['excluded_dirs']
        with self.assertRaises(ValueError):
            nf.recover(job)
        legacy = self._full_job()
        del legacy['excluded_dirs'], legacy['precise']
        self.assertEqual(nf.recover(legacy)['excluded_dirs'], [])

    def test_resume_precise_only_for_that_scan(self):
        """예전 기록을 이어해도 정밀 검사 설정이 저장되어 남지 않는다."""
        import tkinter as tk
        import dup_finder_app as gui
        root = tk.Tk()
        root.withdraw()
        self.addCleanup(gc.collect)

        def jobs_of(started):
            return [c.cell_contents for c in started[0].__closure__
                    if isinstance(c.cell_contents, dict) and 'precise' in c.cell_contents]
        try:
            with patch.object(state, 'BASE', self.base), \
                    patch.object(gui.messagebox, 'showwarning', side_effect=AssertionError), \
                    patch.object(gui.messagebox, 'showinfo', side_effect=AssertionError):
                a = gui.DupFinderApp(root)
                a.precise.set(False)
                legacy = self._full_job()
                del legacy['precise'], legacy['excluded_dirs']   # 예전 형식 → 정밀 검사
                legacy['protect'] = False   # 폴더 하나만 보호하면 지울 게 없어 경고가 뜬다
                started = []
                with patch.object(a, '_start_task', lambda *x, **k: started.append(x[1])):
                    a._resume(legacy)
                self.assertFalse(a.precise.get())
                prefs = json.loads((self.base / 'preferences.json').read_text('utf8'))
                self.assertIs(prefs['precise'], False)
                self.assertIs(jobs_of(started)[0]['precise'], True)
                # 다음 일반 검사는 체크박스 값을 따른다.
                started.clear()
                with patch.object(a, '_start_task', lambda *x, **k: started.append(x[1])):
                    a.on_find()
                self.assertIs(jobs_of(started)[0]['precise'], False)
        finally:
            for timer in root.tk.splitlist(root.tk.call('after', 'info')):
                try:
                    root.after_cancel(str(timer))
                except (TypeError, tk.TclError):
                    pass
            root.destroy()

    def test_quarantine_failure_leaves_no_empty_folder(self):
        with core.DeletionJournal(str(self.base / 'logs')) as journal:
            with patch.object(Path, 'rename', side_effect=OSError('locked')):
                result = core.verify_and_delete(self.plan, method='quarantine', journal=journal)
        self.assertEqual(result.delete.failed, 1)
        self.assertFalse((self.root / nf.VAULT).exists())

    def test_quarantine_progress_says_quarantine(self):
        seen = []
        with core.DeletionJournal(str(self.base / 'logs')) as journal:
            core.verify_and_delete(self.plan, method='quarantine', journal=journal,
                                   report=lambda p: seen.append(p.message))
        self.assertTrue(seen)
        self.assertFalse([m for m in seen if '삭제' in m])
        self.assertTrue(any(m.startswith('격리') for m in seen))
        self.assertEqual(core.action_word('trash'), '삭제')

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
