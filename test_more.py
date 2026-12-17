import gc
import tempfile
import os
from pathlib import Path
from unittest import TestCase
from unittest.mock import patch, Mock
import dup_core as core
import scan_state as state
import monitoring
import review_tools
import dup_finder_app as gui


class Features(TestCase):
    def setUp(self):
        t=tempfile.TemporaryDirectory(dir=os.getcwd())
        self.addCleanup(t.cleanup)
        self.base=Path(t.name)
        self.a=self.base/'a'
        self.b=self.base/'b'
        self.a.mkdir()
        self.b.mkdir()

    def test_exclusion(self):
        for folder in [self.a/'skip', self.a/'skip2', self.b]:
            folder.mkdir(exist_ok=True)
            (folder/'same').write_bytes(b'abc')
        args=dict(excluded_dirs=[str(self.a/'skip')])
        for combined in (True,False):
            result=core.compare_folders(str(self.a),str(self.b),combined=combined,**args)
            self.assertEqual(len(result.plan),2)
            self.assertIn(str(self.a/'skip2'/'same'),[e.path for e in result.plan])
        self.assertFalse(core.find_duplicates(str(self.a),**args).plan)

    def test_empty(self):
        (self.a/'skip'/'nested').mkdir(parents=True)
        self.assertEqual(core.find_empty_dirs(str(self.base),excluded_dirs=[str(self.a/'skip')]),[str(self.b)])

    def test_limit(self):
        active=peak=0
        class Pool:
            def submit(self, func, value):
                nonlocal active,peak
                active+=1
                peak=max(active,peak)
                def finish():
                    nonlocal active
                    active-=1
                    return func(value)
                return Mock(result=finish)
        self.assertEqual(core.bounded_read(Pool(),str,range(1000),12,None),list(map(str,range(1000))))
        self.assertEqual(peak,12)

    def test_sessions(self):
        with patch.object(state,'BASE',self.base),patch.object(state,'SESSION',self.base/'legacy.json'):
            for key in ['one','two']:
                state.checkpoint(dict(id=key,roots=[str(self.a)],excluded_dirs=[str(self.b)]))
            self.assertEqual(len(state.sessions()),2)
            state.finish('one')
            self.assertEqual(state.pending()['id'],'two')
            self.assertEqual(state.pending()['excluded_dirs'],[str(self.b)])

    def test_meter(self):
        with patch.object(monitoring.time,'monotonic',side_effect=[10,12]):
            monitoring.reset(['D:/','E:/'],[1,1])
            monitoring.add('D:/1',2000000)
            monitoring.add('E:/2',4000000)
            self.assertIn('3.0 MB/s',monitoring.sample())
        if os.name=='nt':
            self.assertGreater(monitoring.memory(),0)

    def test_preview(self):
        f=self.a/'sample.txt'
        f.write_text('한글',encoding='utf8')
        self.assertEqual(review_tools.preview(f)[0],'한글')
        f.write_bytes(b'\x00\xff'*1000)
        self.assertIn('00 ff',review_tools.preview(f)[0])
        pic=self.b/'image.png'
        try:
            from PIL import Image
        except ImportError:
            pic.touch()
            self.assertIn('Pillow', review_tools.preview(pic)[0])
            return
        Image.new('RGB',(800,600)).save(pic)
        self.assertLessEqual(review_tools.preview(pic)[1].width,370)

    def test_gui(self):
        import tkinter as tk
        import time
        root=tk.Tk()
        root.withdraw()
        self.addCleanup(gc.collect)
        try:
            app=gui.DupFinderApp(root)
            for d in [self.a,self.b]:
                (d/'text').write_text('sample')
            app.plan=core.find_duplicates(str(self.base)).plan
            app._show_plan(True)
            app._context_item=app.plan[0]
            review_tools.compare(app)
            end=time.monotonic()+3
            while time.monotonic()<end:
                root.update()
                views=[v for t in root.winfo_children() if isinstance(t,tk.Toplevel)
                       for pane in t.winfo_children() for v in pane.winfo_children() if isinstance(v,tk.Text)]
                if len(views)==2 and all('sample' in v.get('1.0','end') for v in views):
                    break
            else:
                self.fail('preview timeout')
            with patch.object(app,'on_find') as start:
                app._resume(dict(id='one',roots=[str(self.a)],identities=state.root_ids([str(self.a)]),
                                 combined=False,protect=False,excluded='',excluded_dirs=[str(self.b)]))
                start.assert_called_once()
                self.assertEqual(app.exclusions,[str(self.b)])
        finally:
            for timer in root.tk.splitlist(root.tk.call('after','info')):
                root.after_cancel(timer)
            root.destroy()
