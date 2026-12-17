import gc
import tempfile
import time
import tkinter as tk
import unittest
from pathlib import Path
from unittest.mock import patch
import dup_finder_app as gui
import scan_state as state


class Resume(unittest.TestCase):
    def test_restart(self):
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp)
            folders = [base/'a',base/'b']
            for d in folders:
                d.mkdir()
                (d/'copy').write_bytes(b'abc')
            roots = list(map(str,folders))
            job = dict(roots=roots, identities=state.root_ids(roots), combined=True,
                       protect=False, excluded='.tmp', id='sample')
            cache = state.Cache
            with patch.object(state,'BASE',base), patch.object(state,'SESSION',base/'job.json'), \
                 patch.object(state,'Cache',lambda paths:cache(paths,base)), \
                 patch.object(gui.messagebox,'showerror') as error, \
                 patch.object(gui.messagebox,'showwarning') as warn:
                state.checkpoint(job)
                self.addCleanup(gc.collect)   # 닫은 화면 객체를 메인 스레드에서 정리
                root = tk.Tk()
                root.withdraw()
                try:
                    app = gui.DupFinderApp(root)
                    app._resume()
                    until = time.monotonic()+8
                    while app._busy and time.monotonic()<until:
                        root.update()
                        time.sleep(.01)
                    root.update()
                    error.assert_not_called()
                    warn.assert_not_called()
                    self.assertFalse(app._busy)
                    self.assertEqual(len(app.plan),2)
                    self.assertEqual(sum(i.keep for i in app.plan), 1)
                    self.assertFalse(app._protect.get())
                    self.assertFalse(state.pending())
                    self.assertEqual(app._pages,1)
                finally:
                    root.destroy()

