import unittest, tempfile, os
from pathlib import Path
from unittest.mock import patch, Mock
import dup_core as c
import dup_finder_app as gui

class Safety(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory(dir=os.getcwd())
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        for name in ('a','b'):
            for i in range(3):
                (self.root/(name+str(i))).write_text(name)
        self.plan = c.find_duplicates(str(self.root)).plan

    def test_journal_stop(self):
        for method in ('trash','permanent'):
            with c.DeletionJournal(str(self.root/method)) as journal, \
                    patch.object(c,'_remove_permanently',return_value=''), \
                    patch.object(c,'trash_unavailable_reason',return_value=''), \
                    patch.object(c,'_send_to_trash',side_effect=lambda paths,h:{p:'' for p in paths}) as send:
                journal._file.close()
                result = c.verify_and_delete(self.plan,method=method,journal=journal)
                self.assertTrue(result.delete.journal_error)
                self.assertEqual(result.delete.attempted,1)
                if method=='trash':
                    self.assertEqual(len(send.call_args.args[0]),1)

    def test_cancel_after_first(self):
        token=c.CancelToken()
        real=c.verify_items
        def verify(group, **kw):
            if group[0].cluster_id != self.plan[0].cluster_id:
                token.cancel()
            return real(group,**kw)
        with patch.object(c,'verify_items',verify):
            run=c.verify_and_delete(self.plan,method='permanent',cancel=token)
        self.assertEqual(len(run.delete.removed),2)
        app=Mock(plan=self.plan)
        gui.DupFinderApp._after_delete_run(app,run)
        self.assertEqual(len(app.plan),3)
        self.assertIn('중지',app.status_var.set.call_args.args[0])
