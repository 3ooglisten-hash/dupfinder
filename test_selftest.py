"""배포용 EXE 점검 모드(--self-test)가 소스에서도 통과하는지."""
import os
import tempfile
import unittest
from pathlib import Path

import selftest


class SelfTest(unittest.TestCase):
    def test_passes_and_writes_report(self):
        with tempfile.TemporaryDirectory(dir=os.getcwd()) as t:
            report = Path(t) / "report.txt"
            self.assertEqual(selftest.run(str(report)), 0)
            text = report.read_text("utf-8")
        for step in ("화면 생성 OK", "Pillow OK", "중복 검사 OK", "격리 OK", "복원 OK",
                     "SELF-TEST PASSED"):
            self.assertIn(step, text)

    def test_report_arg(self):
        self.assertEqual(selftest.report_arg(["app", "--self-test", "r.txt"]), "r.txt")
        self.assertIsNone(selftest.report_arg(["app", "--self-test"]))
        self.assertIsNone(selftest.report_arg(["app", "--self-test", "--x"]))


if __name__ == "__main__":
    unittest.main()
