from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Barrier
import unittest
from unittest.mock import patch
import os
import dup_core as core


class Combined(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.a, self.b = [Path(temp.name)/n for n in 'ab']
        self.a.mkdir()
        self.b.mkdir()

    def run_scan(self, **kwargs):
        return core.compare_folders(str(self.a), str(self.b), combined=True, **kwargs)

    def test_mixed(self):
        for folder, values in [(self.a,'aaxmm'), (self.b,'bbxmu')]:
            for i, value in enumerate(values):
                (folder/str(i)).write_text(value)
        result = self.run_scan()
        self.assertEqual(sorted(len(c.entries) for c in result.clusters), [2,2,2,3])
        self.assertEqual(len(result.plan), 9)
        self.assertEqual(sorted(e.side for e in result.plan if e.keep), [0,0,0,1])
        self.assertEqual(len(core.compare_folders(str(self.a), str(self.b)).plan), 4)

    def test_parallel_stages(self):
        def synced(func):
            barrier = Barrier(2, timeout=5)
            def call(*args, **kwargs):
                barrier.wait()
                return func(*args, **kwargs)
            return call
        for folder in (self.a,self.b):
            (folder/'large').write_bytes(b'x'*(core.CHUNK_SIZE*3))
        with patch.object(core,'scan_files',synced(core.scan_files)), patch.object(
                core,'partial_digest',synced(core.partial_digest)), patch.object(
                core,'full_digest',synced(core.full_digest)):
            self.assertEqual(len(self.run_scan(report=lambda p: None).plan),2)

    def test_hardlink(self):
        (self.a/'a').write_bytes(b'a')
        os.link(self.a/'a',self.b/'link')
        self.assertFalse(self.run_scan().plan)

    def test_cancel(self):
        c = core.CancelToken()
        for folder in (self.a,self.b):
            (folder/'file').write_bytes(b'a')
        result = self.run_scan(cancel=c, report=lambda p: c.cancel() if p.phase=='partial' else None)
        self.assertTrue(result.cancelled)
        self.assertFalse(result.plan)

    def test_different_middle(self):
        edge = b'x'*core.CHUNK_SIZE
        for folder in (self.a,self.b):
            (folder/'file').write_bytes(edge+folder.name.encode()+edge)
        self.assertFalse(self.run_scan().plan)

