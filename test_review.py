import gc
import tkinter as tk
import unittest
from unittest.mock import patch, MagicMock
import dup_finder_app as gui
import dup_core as core


class Review(unittest.TestCase):
    def setUp(self):
        self.root = tk.Tk()
        self.root.withdraw()
        self.addCleanup(self.close)
        a = self.app = gui.DupFinderApp(self.root)
        a._compare_roots = ('D:/','E:/')
        for cid, sides in enumerate(((0,0),(0,1),(0,0,1)),1):
            for n, side in enumerate(sides):
                path = a._compare_roots[side] + f'file{cid}-{n}'
                a.plan.append(core.PlanItem(path, cid*1048576,1,1,cid,'a'*64,n==0,side=side))
        a._show_plan(True)

    def close(self):
        for timer in self.root.tk.splitlist(self.root.tk.call("after", "info")):
            self.root.after_cancel(timer)
        self.root.destroy()
        # 닫은 화면 객체를 메인 스레드에서 정리한다. 남겨 두면 나중 테스트의
        # 작업 스레드가 정리하다가 Tcl이 멈춘다.
        self.app = self.root = None
        gc.collect()

    def test_filter(self):
        a = self.app
        for scope, cid in [('내부만',1),('폴더 간만',2),('혼합',3)]:
            a._scope.set(scope)
            a._on_filter_change()
            self.assertFalse(a._chosen())
            a._pick('match')
            self.assertEqual({it.cluster_id for it in a._chosen()}, {cid})
        a._clear_filter()
        a._minimum.set('2')
        a._sort.set(True)
        a._on_filter_change()
        self.assertEqual([cid for cid,_ in a._tree_ops],[3,2])

    def test_selection_boundary(self):
        a = self.app
        self.assertFalse(a._chosen())
        a._query.set('FILE2-1')
        a._on_filter_change()
        a._pick('match')
        with patch.object(gui.messagebox,'askyesno',return_value=True), \
                patch.object(a,'_start_task') as start, \
                patch.object(core,'DeletionJournal'), \
                patch.object(core,'verify_and_delete') as verify:
            a.on_delete()
            start.call_args.args[1](MagicMock(),core.CancelToken())
            self.assertEqual([it.path for it in verify.call_args.args[0]],['D:/file2-0','E:/file2-1'])
            self.assertTrue(verify.call_args.kwargs['deep'])

    def test_pages(self):
        a = self.app
        with patch.object(gui,'TREE_DISPLAY_LIMIT',3):
            a._show_plan(True)
            a._pick('page')
            self.assertEqual(a._picked,{1,2})
            a._turn(1)
            self.assertEqual(len(a._chosen()),4)
            a._pick('clear')
            self.assertFalse(a._chosen())

