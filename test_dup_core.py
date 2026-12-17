# -*- coding: utf-8 -*-
"""dup_core 단위 테스트.

실행:  python -m unittest -v test_dup_core      (dupfinder 폴더 안에서)
"""

from __future__ import annotations

import csv
import hashlib
import os
import stat
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import dup_core as core  # noqa: E402
from unittest import mock  # noqa: E402

_ORIGINAL_RULES = core.default_protection_rules


def _rules_for_tests() -> core.ProtectionRules:
    """보통 PC와 CI의 임시 폴더는 AppData 아래라서 기본 규칙이면 테스트 파일이
    모두 보호 대상이 된다. 임시 폴더를 덮는 규칙만 빼고 나머지는 그대로 쓴다."""
    rules = _ORIGINAL_RULES()
    temp = tempfile.gettempdir()
    temp_keys = {os.path.normcase(os.path.abspath(temp)),
                 os.path.normcase(os.path.realpath(temp))}
    if not any(rules.path_reason(t, is_dir=True) for t in temp_keys):
        return rules
    return core.ProtectionRules(
        names=rules.names - {"appdata"},
        root_names=rules.root_names,
        system_dirs=tuple(k for k in rules.system_dirs
                          if not any(core._is_under(t, k) for t in temp_keys)))


def setUpModule() -> None:
    core.default_protection_rules = _rules_for_tests


def tearDownModule() -> None:
    core.default_protection_rules = _ORIGINAL_RULES


class TempDirTestCase(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = self._tmp.name

    def tearDown(self) -> None:
        # 읽기 전용 파일이 남아 있어도 정리되도록 속성을 풀어준다.
        for dirpath, _dirnames, filenames in os.walk(self.root):
            for name in filenames:
                try:
                    os.chmod(os.path.join(dirpath, name), stat.S_IWRITE)
                except OSError:
                    pass
        self._tmp.cleanup()

    def write(self, rel: str, data: bytes, mtime: float | None = None) -> str:
        path = os.path.join(self.root, rel)
        parent = os.path.dirname(path)
        if parent:
            os.makedirs(parent, exist_ok=True)
        with open(path, "wb") as f:
            f.write(data)
        if mtime is not None:
            os.utime(path, (mtime, mtime))
        # 코어는 os.path.join 결과(백슬래시)를 쓰므로 테스트도 맞춰준다.
        return os.path.normpath(path)

    def make_dupset(self) -> dict[str, str]:
        """hello x3 (mtime 1000/2000/3000), 다른 내용 1개."""
        return {
            "a": self.write("dir/a.txt", b"hello", 1000),
            "b": self.write("dir/b.txt", b"hello", 2000),
            "keep": self.write("dir/sub/d.txt", b"hello", 3000),
            "other": self.write("dir/c.txt", b"hello2", 1500),
        }


class TestScanAndGroup(TempDirTestCase):
    def test_scan_skips_empty_and_excluded(self) -> None:
        self.write("a.txt", b"x")
        self.write("empty.txt", b"")
        self.write("b.html", b"y")
        self.write("sub/c.bin", b"z")

        res = core.scan_files(self.root, excluded_exts={".html"})

        names = sorted(os.path.basename(e.path) for e in res.entries)
        self.assertEqual(names, ["a.txt", "c.bin"])
        self.assertEqual(res.excluded, 1)
        self.assertEqual(res.skipped_empty, 1)
        self.assertFalse(res.cancelled)
        self.assertEqual(res.errors, [])

    def test_group_by_size_drops_singletons(self) -> None:
        entries = [
            core.FileEntry("a", 10, 0, 0),
            core.FileEntry("b", 10, 0, 0),
            core.FileEntry("c", 20, 0, 0),
        ]
        groups = core.group_by_size(entries)
        self.assertEqual(list(groups), [10])
        self.assertEqual(len(groups[10]), 2)

    def test_parse_excluded_exts(self) -> None:
        self.assertEqual(core.parse_excluded_exts(""), set())
        self.assertEqual(core.parse_excluded_exts(" .HTML, htm "),
                         {".html", ".htm"})

    def test_hardlinks_are_counted_once(self) -> None:
        first = self.write("a.bin", b"x" * 64)
        os.link(first, os.path.join(self.root, "b.bin"))

        res = core.scan_files(self.root)

        self.assertEqual(len(res.entries), 1)
        self.assertEqual(res.skipped_hardlinks, 1)

    def test_hardlink_pair_is_not_a_duplicate(self) -> None:
        first = self.write("a.bin", b"x" * 64)
        os.link(first, os.path.join(self.root, "b.bin"))

        res = core.find_duplicates(self.root)

        self.assertEqual(res.clusters, [])
        self.assertEqual(res.scan.skipped_hardlinks, 1)


class TestHashing(TempDirTestCase):
    def test_partial_matches_full_when_whole_file_covered(self) -> None:
        # 1MB 이하, 1.5MB(앞/뒤가 겹치지 않게 이어짐), 2MB 경계
        for size in (1000, 1024 * 1024, int(1.5 * 1024 * 1024),
                     2 * 1024 * 1024):
            path = self.write(f"f{size}.bin", b"x" * size)
            digest, covers_all = core.partial_digest(path, size)
            self.assertTrue(covers_all, f"size={size}는 전체를 읽어야 함")
            self.assertEqual(digest, core.full_digest(path), f"size={size}")

    def test_partial_can_skip_middle_of_large_file(self) -> None:
        size = 3 * 1024 * 1024
        head, tail = b"A" * core.CHUNK_SIZE, b"B" * core.CHUNK_SIZE
        middle = b"M" * (size - 2 * core.CHUNK_SIZE)
        path = self.write("big.bin", head + middle + tail)
        _digest, covers_all = core.partial_digest(path, size)
        self.assertFalse(covers_all)

    def test_partial_collision_is_resolved_by_full_hash(self) -> None:
        """앞/뒤 1MB가 같고 가운데만 다른 두 파일은 중복이 아니어야 한다.

        부분 해시 필터의 존재 이유(오탐 방지)를 검증하는 핵심 테스트.
        """
        size = 3 * 1024 * 1024
        head = b"A" * core.CHUNK_SIZE
        tail = b"B" * core.CHUNK_SIZE

        def middle(fill: bytes) -> bytes:
            block = fill * (core.CHUNK_SIZE // len(fill))
            return (block * 4)[:size - 2 * core.CHUNK_SIZE]

        p1 = self.write("same1.bin", head + middle(b"1") + tail)
        p2 = self.write("same2.bin", head + middle(b"2") + tail)

        d1, _ = core.partial_digest(p1, size)
        d2, _ = core.partial_digest(p2, size)
        self.assertEqual(d1, d2, "테스트 전제: 부분 해시는 같아야 함")
        self.assertNotEqual(core.full_digest(p1), core.full_digest(p2))

        result = core.find_duplicates(self.root)
        self.assertEqual(len(result.clusters), 0)
        self.assertEqual(result.plan, [])


class TestFindAndPlan(TempDirTestCase):
    def test_find_duplicates_and_keep_newest(self) -> None:
        files = self.make_dupset()

        result = core.find_duplicates(self.root)

        self.assertFalse(result.cancelled)
        self.assertEqual(len(result.clusters), 1)
        cluster = result.clusters[0]
        self.assertEqual(cluster.size, 5)
        self.assertEqual(cluster.digest, hashlib.sha256(b"hello").hexdigest())

        plan = result.plan
        self.assertEqual(len(plan), 3)
        kept = [it.path for it in plan if it.keep]
        self.assertEqual(kept, [files["keep"]])
        self.assertEqual(sorted(it.path for it in result.delete_targets),
                         sorted([files["a"], files["b"]]))

    def test_same_size_different_content_is_not_grouped(self) -> None:
        self.write("x.dat", b"abc")
        self.write("y.dat", b"abd")
        result = core.find_duplicates(self.root)
        self.assertEqual(result.clusters, [])

    def test_excluded_extensions_are_skipped(self) -> None:
        self.write("a.txt", b"same")
        self.write("b.txt", b"same")
        self.write("c.tmp", b"same")

        result = core.find_duplicates(self.root, excluded_exts={".tmp"})
        self.assertEqual(len(result.plan), 2)
        self.assertEqual(result.scan.excluded, 1)

    def test_plan_tie_break_is_deterministic(self) -> None:
        self.write("p1.bin", b"tie", 5000)
        self.write("p2.bin", b"tie", 5000)
        result = core.find_duplicates(self.root)
        kept = [it.path for it in result.plan if it.keep]
        self.assertEqual(len(kept), 1)
        self.assertEqual(kept[0], max(it.path for it in result.plan))

    def test_cancel_returns_cancelled(self) -> None:
        self.write("a.bin", b"x")
        token = core.CancelToken()
        token.cancel()
        result = core.find_duplicates(self.root, cancel=token)
        self.assertTrue(result.cancelled)

    def test_summary_contains_counts(self) -> None:
        self.make_dupset()
        summary = core.summarize_find(core.find_duplicates(self.root))
        self.assertIn("3개 파일", summary)


class TestCsvAndVerify(TempDirTestCase):
    def _export(self, name: str = "plan.csv"):
        self.make_dupset()
        result = core.find_duplicates(self.root)
        path = os.path.join(self.root, name)
        core.export_plan_csv(path, result.plan)
        return path, result

    def test_csv_roundtrip_preserves_keep_flags(self) -> None:
        path, result = self._export()

        imported = core.import_plan_csv(path)

        self.assertEqual(imported.skipped_rows, 0)
        self.assertEqual(imported.missing_sha256, 0)
        self.assertEqual(len(imported.items), len(result.plan))
        self.assertEqual(
            {it.path: it.keep for it in imported.items},
            {it.path: it.keep for it in result.plan})
        self.assertTrue(all(it.digest for it in imported.items))
        self.assertTrue(all(it.mtime_ns for it in imported.items))

    def test_csv_header_is_stable(self) -> None:
        path, _ = self._export()
        with open(path, encoding="utf-8-sig") as f:
            header = next(csv.reader(f))
        self.assertEqual(header, core.CSV_FIELDS)

    def test_export_refuses_to_overwrite_a_plan_file(self) -> None:
        _path, result = self._export()
        target = result.plan[0].path

        with self.assertRaises(ValueError):
            core.export_plan_csv(target, result.plan)

        self.assertTrue(os.path.exists(target))

    def test_verify_detects_changed_content(self) -> None:
        path, _ = self._export()
        imported = core.import_plan_csv(path)
        keeper = next(it for it in imported.items if it.keep)
        target = next(it for it in imported.items if not it.keep)
        # 크기는 그대로, 내용만 바꾼다 -> 해시 검증에서만 잡힌다.
        with open(target.path, "wb") as f:
            f.write(b"HELLO")

        res = core.verify_items(imported.items, deep=True)

        self.assertEqual([it.path for it in res.changed], [target.path])
        self.assertEqual(len(res.ok), len(imported.items) - 2)
        self.assertNotIn(keeper.path, [it.path for it in res.ok])

    def test_verify_detects_missing_file(self) -> None:
        path, _ = self._export()
        imported = core.import_plan_csv(path)
        target = next(it for it in imported.items if not it.keep)
        os.remove(target.path)

        res = core.verify_items(imported.items, deep=True)

        self.assertEqual([it.path for it in res.missing], [target.path])
        self.assertEqual(len(res.ok), len(imported.items) - 2)

    def test_verify_blocks_group_when_keeper_missing(self) -> None:
        path, _ = self._export()
        imported = core.import_plan_csv(path)
        keeper = next(it for it in imported.items if it.keep)
        os.remove(keeper.path)

        res = core.verify_items(imported.items, deep=True)

        self.assertEqual(res.ok, [])
        self.assertEqual(len(res.blocked), 1)
        self.assertEqual(res.blocked[0].cluster_id, keeper.cluster_id)
        self.assertEqual(res.blocked[0].targets, len(imported.items) - 1)
        self.assertIn("없습니다", res.blocked[0].reason)

    def test_verify_blocks_group_when_keeper_changed(self) -> None:
        path, _ = self._export()
        imported = core.import_plan_csv(path)
        keeper = next(it for it in imported.items if it.keep)
        with open(keeper.path, "wb") as f:
            f.write(b"HELLO")       # 크기는 같고 내용만 다르게

        res = core.verify_items(imported.items, deep=True)

        self.assertEqual(res.ok, [])
        self.assertEqual(len(res.blocked), 1)
        self.assertIn("해시", res.blocked[0].reason)

    def test_legacy_csv_without_hash_still_compares_content(self) -> None:
        # 예전 8열 CSV: sha256이 비어 있어도 유지 파일과 내용을 대조한다.
        keeper = self.write("legacy_keep.bin", b"payload", 3000)
        target = self.write("legacy_target.bin", b"payload", 1000)
        plan = [
            core.PlanItem(keeper, 7, 0, 0, 9, "", True),
            core.PlanItem(target, 7, 0, 0, 9, "", False),
        ]
        with open(target, "wb") as f:
            f.write(b"PAYLOAD")     # 크기 동일, 내용만 변경

        res = core.verify_items(plan, deep=True)

        self.assertEqual(res.ok, [])
        self.assertEqual([it.path for it in res.changed], [target])

    def test_verify_size_only_when_deep_disabled(self) -> None:
        keeper = self.write("shallow_keep.bin", b"payload", 3000)
        target = self.write("shallow_target.bin", b"payload", 1000)
        plan = [
            core.PlanItem(keeper, 7, 0, 0, 9, "", True),
            core.PlanItem(target, 7, 0, 0, 9, "", False),
        ]

        res = core.verify_items(plan, deep=False)

        self.assertEqual([it.path for it in res.ok], [target])
        self.assertEqual(res.size_only, 1)

    def test_verify_skips_hardlink_of_keeper(self) -> None:
        # 스캔 이후에 만들어진 하드링크도 삭제 대상에서 제외한다.
        keeper = self.write("link_keep.bin", b"payload")
        target = os.path.join(self.root, "link_target.bin")
        os.link(keeper, target)
        plan = [
            core.PlanItem(keeper, 7, 0, 0, 9, "", True),
            core.PlanItem(target, 7, 0, 0, 9, "", False),
        ]

        res = core.verify_items(plan, deep=True)

        self.assertEqual(res.ok, [])
        self.assertEqual([it.path for it in res.links], [target])

    def test_import_legacy_csv_without_sha256(self) -> None:
        self.make_dupset()
        legacy = os.path.join(self.root, "legacy.csv")
        with open(legacy, "w", newline="", encoding="utf-8-sig") as f:
            w = csv.writer(f)
            w.writerow(["cluster_id", "size_group", "path", "size", "type",
                        "ctime", "mtime", "plan"])
            w.writerow([1, 5, os.path.join(self.root, "dir", "a.txt"), 5,
                        "doc", "", "", "delete"])
            w.writerow([1, 5, "", 5, "doc", "", "", "delete"])  # 빈 경로

        res = core.import_plan_csv(legacy)

        self.assertEqual(len(res.items), 1)
        self.assertEqual(res.skipped_rows, 1)
        self.assertEqual(res.missing_sha256, 1)
        self.assertFalse(res.items[0].keep)

    def test_import_rejects_foreign_csv(self) -> None:
        bad = os.path.join(self.root, "bad.csv")
        with open(bad, "w", newline="", encoding="utf-8-sig") as f:
            csv.writer(f).writerow(["name", "value"])
        with self.assertRaises(core.CsvFormatError):
            core.import_plan_csv(bad)

    def test_import_deduplicates_paths(self) -> None:
        self.make_dupset()
        p = os.path.join(self.root, "dir", "a.txt")
        dup = os.path.join(self.root, "dup.csv")
        with open(dup, "w", newline="", encoding="utf-8-sig") as f:
            w = csv.writer(f)
            w.writerow(["path", "size", "plan"])
            w.writerow([p, 5, "delete"])
            w.writerow([p, 5, "delete"])
        res = core.import_plan_csv(dup)
        self.assertEqual(len(res.items), 1)
        self.assertEqual(res.duplicate_rows, 1)


class TestDelete(TempDirTestCase):
    def test_delete_files_handles_readonly(self) -> None:
        path = self.write("ro.bin", b"data")
        os.chmod(path, stat.S_IREAD)
        item = core.PlanItem(path, 4, 0, 0, 1, "", False)

        res = core.delete_files([item], method="permanent")

        self.assertEqual(res.deleted, 1)
        self.assertEqual(res.failed, 0)
        self.assertFalse(os.path.exists(path))

    def test_delete_reports_missing_file(self) -> None:
        item = core.PlanItem(os.path.join(self.root, "nope.bin"),
                             1, 0, 0, 1, "", False)
        res = core.delete_files([item], method="permanent")
        self.assertEqual(res.deleted, 0)
        self.assertEqual(res.skipped, 1)
        self.assertEqual(res.failed, 0)
        self.assertEqual(len(res.skips), 1)

    def test_delete_skips_file_changed_after_verification(self) -> None:
        paths = [self.write("a.bin", b"hello"), self.write("b.bin", b"hello")]
        items = []
        for path in paths:
            st = os.stat(path)
            items.append(core.PlanItem(path, st.st_size, 0, 0, 1, "",
                                       False, st.st_mtime_ns))
        with open(paths[0], "ab") as f:      # 검증 이후 크기/시간 변경
            f.write(b"x")

        res = core.delete_files(items, method="permanent")

        self.assertEqual(res.deleted, 1)
        self.assertEqual(res.skipped, 1)
        self.assertEqual(len(res.skips), 1)
        self.assertTrue(os.path.exists(paths[0]))

    def test_verify_and_delete_removes_only_targets(self) -> None:
        files = self.make_dupset()
        find = core.find_duplicates(self.root)

        run = core.verify_and_delete(find.plan, deep=True, method="permanent")

        self.assertEqual(run.delete.deleted, 2)
        self.assertEqual(run.delete.skipped, 0)
        self.assertEqual(run.delete.failed, 0)
        self.assertTrue(os.path.exists(files["keep"]))
        self.assertFalse(os.path.exists(files["a"]))
        self.assertFalse(os.path.exists(files["b"]))
        self.assertTrue(os.path.exists(files["other"]))

    def test_verify_and_delete_keeps_group_when_keeper_missing(self) -> None:
        files = self.make_dupset()
        find = core.find_duplicates(self.root)
        os.remove(files["keep"])

        run = core.verify_and_delete(find.plan, deep=True, method="permanent")

        self.assertEqual(run.delete.deleted, 0)
        self.assertEqual(len(run.verify.blocked), 1)
        self.assertTrue(os.path.exists(files["a"]))
        self.assertTrue(os.path.exists(files["b"]))

    def test_delete_honours_cancel(self) -> None:
        paths = [self.write(f"f{i}.bin", b"d") for i in range(3)]
        token = core.CancelToken()
        token.cancel()
        items = [core.PlanItem(p, 1, 0, 0, 1, "", False) for p in paths]
        res = core.delete_files(items, cancel=token, method="permanent")
        self.assertTrue(res.cancelled)
        self.assertEqual(res.attempted, 0)
        self.assertTrue(all(os.path.exists(p) for p in paths))


class TestHumanSize(unittest.TestCase):
    def test_units(self) -> None:
        self.assertEqual(core.human_size(0), "0 B")
        self.assertEqual(core.human_size(1023), "1,023 B")
        self.assertEqual(core.human_size(1024), "1 KB")
        self.assertEqual(core.human_size(1536), "1.5 KB")
        self.assertEqual(core.human_size(1024 ** 2), "1 MB")
        self.assertEqual(core.human_size(1024 ** 3), "1 GB")
        self.assertEqual(core.human_size(10_057_355_061), "9.37 GB")

    def test_rounding_does_not_overflow_unit(self) -> None:
        self.assertEqual(core.human_size(1024 ** 2 - 1), "1,023 KB")


class TestEmptyDirs(TempDirTestCase):
    def test_find_and_delete_nested_empty_dirs(self) -> None:
        # root/a/b/c 는 전부 빈 폴더, root/a/d 에는 파일이 있음
        os.makedirs(os.path.join(self.root, "a", "b", "c"))
        os.makedirs(os.path.join(self.root, "a", "d"))
        self.write(os.path.join("a", "d", "keep.txt"), b"x")

        dirs = core.find_empty_dirs(self.root)

        names = [os.path.basename(d) for d in dirs]
        self.assertEqual(names, ["c", "b"])          # 깊은 폴더부터
        self.assertNotIn(os.path.normpath(self.root),
                         [os.path.normpath(d) for d in dirs])
        self.assertNotIn(self.root, dirs)

        res = core.delete_empty_dirs(dirs)

        self.assertEqual((res.deleted, res.failed), (2, 0))
        self.assertFalse(os.path.exists(os.path.join(self.root, "a", "b")))
        self.assertTrue(os.path.exists(os.path.join(self.root, "a", "d",
                                                    "keep.txt")))

    def test_empty_dir_scan_cancel(self) -> None:
        os.makedirs(os.path.join(self.root, "a", "b"))
        token = core.CancelToken()
        token.cancel()
        self.assertEqual(core.find_empty_dirs(self.root, cancel=token), [])


def _make_junction(link: str, target: str) -> bool:
    """Windows 정션 생성. 만들 수 없는 환경이면 False."""
    if os.name != "nt":
        return False
    import subprocess
    res = subprocess.run(["cmd", "/c", "mklink", "/J", link, target],
                         capture_output=True)
    return res.returncode == 0 and os.path.isdir(link)


class TestJunctions(TempDirTestCase):
    """정션 안쪽(사용자가 고르지 않은 바깥 폴더)은 검사·삭제하지 않는다."""

    def setUp(self) -> None:
        super().setUp()
        self.inside = os.path.join(self.root, "inside")
        self.outside = os.path.join(self.root, "outside")
        os.makedirs(self.inside)
        os.makedirs(self.outside)
        self.link = os.path.join(self.inside, "jn")
        if not _make_junction(self.link, self.outside):
            self.skipTest("정션을 만들 수 없는 환경")

    def tearDown(self) -> None:
        if os.path.isdir(self.link):
            os.rmdir(self.link)           # 정션만 제거(대상 폴더는 그대로)
        super().tearDown()

    def test_scan_does_not_follow_junction(self) -> None:
        self.write("inside/a.txt", b"same")
        self.write("outside/b.txt", b"same")
        res = core.find_duplicates(self.inside)
        self.assertEqual(res.plan, [])
        self.assertEqual(res.scan.skipped_links, 1)

    def test_empty_dirs_ignore_junction_and_its_target(self) -> None:
        os.makedirs(os.path.join(self.outside, "empty_out"))
        os.makedirs(os.path.join(self.inside, "empty_in"))
        dirs = [os.path.basename(d) for d in core.find_empty_dirs(self.inside)]
        self.assertEqual(dirs, ["empty_in"])

    def test_self_referencing_junction_does_not_loop(self) -> None:
        loop = os.path.join(self.inside, "loop")
        self.assertTrue(_make_junction(loop, self.inside))
        try:
            self.write("inside/x.txt", b"data")
            res = core.find_duplicates(self.inside)
            self.assertEqual(len(res.scan.entries), 1)
        finally:
            os.rmdir(loop)


class TestReviewFixes(TempDirTestCase):
    def test_verify_skips_target_that_is_keeper_under_other_spelling(self) -> None:
        keep = self.write("dir/k.txt", b"same")
        alias = os.path.join(os.path.dirname(keep), "..",
                             "dir", os.path.basename(keep).upper())
        items = [core.PlanItem(keep, 4, 0, 0, 1, "", True),
                 core.PlanItem(alias, 4, 0, 0, 1, "", False)]
        res = core.verify_items(items)
        self.assertEqual(res.ok, [])
        self.assertEqual(len(res.links), 1)

    def test_import_skips_relative_paths(self) -> None:
        csv_path = os.path.join(self.root, "plan.csv")
        with open(csv_path, "w", newline="", encoding="utf-8-sig") as f:
            w = csv.writer(f)
            w.writerow(core.CSV_FIELDS)
            w.writerow([1, 4, "relative\\a.txt", 4, "doc", "", "", "", "delete", ""])
            w.writerow([1, 4, os.path.join(self.root, "b.txt"), 4, "doc",
                        "", "", "", "keep", ""])
        res = core.import_plan_csv(csv_path)
        self.assertEqual(len(res.items), 1)
        self.assertEqual(res.skipped_rows, 1)


class TestCompareFolders(TempDirTestCase):
    """두 폴더(예: C:\\사진 과 D:\\백업) 사이에 겹치는 파일 찾기."""

    def setUp(self) -> None:
        super().setUp()
        self.a = os.path.normpath(os.path.join(self.root, "A"))
        self.b = os.path.normpath(os.path.join(self.root, "B"))
        os.makedirs(self.a)
        os.makedirs(self.b)

    def test_only_cross_folder_duplicates_are_reported(self) -> None:
        shared_a = self.write("A/photo.jpg", b"shared", 1000)
        shared_b = self.write("B/old/photo_copy.jpg", b"shared", 5000)
        self.write("A/x1.txt", b"only-in-a", 1000)     # A 안에서만 중복
        self.write("A/x2.txt", b"only-in-a", 2000)
        self.write("B/y1.txt", b"only-in-b", 1000)     # B 안에서만 중복
        self.write("B/y2.txt", b"only-in-b", 2000)
        self.write("B/unique.txt", b"unique!!", 1000)

        res = core.compare_folders(self.a, self.b)

        self.assertFalse(res.cancelled)
        self.assertEqual(len(res.clusters), 1)
        self.assertEqual({it.path for it in res.plan}, {shared_a, shared_b})
        self.assertEqual(res.roots, (self.a, self.b))

    def test_first_folder_copy_is_kept_even_if_older(self) -> None:
        keep = self.write("A/doc.pdf", b"same-bytes", 1000)
        drop1 = self.write("B/doc.pdf", b"same-bytes", 9000)
        drop2 = self.write("B/sub/doc (2).pdf", b"same-bytes", 9500)

        res = core.compare_folders(self.a, self.b)

        plan = {it.path: it.keep for it in res.plan}
        self.assertEqual(plan, {keep: True, drop1: False, drop2: False})

    def test_extra_copies_inside_first_folder_are_left_out(self) -> None:
        newer = self.write("A/one.bin", b"dupdata", 2000)
        older = self.write("A/two.bin", b"dupdata", 1000)
        other = self.write("B/three.bin", b"dupdata", 3000)

        res = core.compare_folders(self.a, self.b)

        paths = {it.path for it in res.plan}
        self.assertEqual(paths, {newer, other})
        self.assertNotIn(older, paths)          # 첫 폴더 안 중복은 건드리지 않음
        self.assertEqual(res.primary_extra, 1)
        # 계획은 그룹마다 유지 파일이 정확히 1개 (verify_items 조건)
        self.assertEqual(sum(1 for it in res.plan if it.keep), 1)

    def test_plan_passes_verification_and_deletes_only_second_side(self) -> None:
        keep = self.write("A/k.txt", b"payload", 1000)
        drop = self.write("B/k.txt", b"payload", 2000)

        res = core.compare_folders(self.a, self.b)
        run = core.verify_and_delete(res.plan, method="permanent")

        self.assertEqual(run.delete.deleted, 1)
        self.assertTrue(os.path.exists(keep))
        self.assertFalse(os.path.exists(drop))

    def test_side_of(self) -> None:
        roots = (self.a, self.b)
        self.assertEqual(core.side_of(os.path.join(self.a, "s", "f"), roots), 0)
        self.assertEqual(core.side_of(os.path.join(self.b, "f"), roots), 1)
        self.assertEqual(core.side_of(os.path.join(self.root, "f"), roots), -1)
        # 이름이 앞부분만 같은 형제 폴더(A vs AB)는 A 소속이 아니다.
        self.assertEqual(core.side_of(self.a + "B" + os.sep + "f", roots), -1)

    def test_plan_items_record_their_folder(self) -> None:
        self.write("A/s.txt", b"side-data", 1000)
        self.write("B/s.txt", b"side-data", 2000)
        res = core.compare_folders(self.a, self.b)
        sides = {os.path.basename(os.path.dirname(it.path)): it.side
                 for it in res.plan}
        self.assertEqual(sides, {"A": 0, "B": 1})

    def test_plan_keep_first_skips_groups_without_first_folder(self) -> None:
        e1 = core.FileEntry("x1", 3, 0, 1, side=1)
        e2 = core.FileEntry("x2", 3, 0, 2, side=1)
        cluster = core.Cluster(1, 3, "d", [e1, e2])
        self.assertEqual(core.plan_keep_first([cluster]), [])

    def test_sibling_folder_with_same_prefix_is_not_nested(self) -> None:
        sibling = os.path.normpath(self.a + "B")      # ...\A 와 ...\AB
        os.makedirs(sibling)
        self.write("A/p.txt", b"prefix", 1000)
        self.write("AB/p.txt", b"prefix", 2000)
        res = core.compare_folders(self.a, sibling)
        self.assertEqual(len(res.clusters), 1)

    def test_rejects_same_or_nested_folders(self) -> None:
        with self.assertRaises(ValueError):
            core.compare_folders(self.a, self.a)
        nested = os.path.join(self.a, "inner")
        os.makedirs(nested)
        with self.assertRaises(ValueError):
            core.compare_folders(self.a, nested)
        with self.assertRaises(ValueError):
            core.compare_folders(nested, self.a)
        with self.assertRaises(ValueError):
            core.compare_folders(self.a, os.path.join(self.root, "missing"))

    def test_no_overlap_returns_empty_plan(self) -> None:
        self.write("A/a.txt", b"aaaa")
        self.write("B/b.txt", b"bbbb")
        res = core.compare_folders(self.a, self.b)
        self.assertEqual(res.plan, [])
        self.assertEqual(res.clusters, [])

    def test_three_folders_keep_highest_priority_copy(self) -> None:
        c = os.path.normpath(os.path.join(self.root, "C"))
        os.makedirs(c)
        # B와 C에만 있는 파일: A가 없으므로 B(우선순위 2)가 유지된다.
        bc_b = self.write("B/bc.txt", b"in-b-and-c", 1000)
        bc_c = self.write("C/bc.txt", b"in-b-and-c", 9000)
        # 세 폴더 모두에 있는 파일: A가 유지된다.
        all_a = self.write("A/all.txt", b"everywhere", 1000)
        all_b = self.write("B/all.txt", b"everywhere", 5000)
        all_c = self.write("C/all.txt", b"everywhere", 9000)
        # C 안에서만 겹치는 파일은 결과에 없다.
        self.write("C/x1.txt", b"only-c", 1000)
        self.write("C/x2.txt", b"only-c", 2000)

        res = core.compare_folders(self.a, self.b, c)

        plan = {it.path: (it.keep, it.side) for it in res.plan}
        self.assertEqual(plan, {
            bc_b: (True, 1), bc_c: (False, 2),
            all_a: (True, 0), all_b: (False, 1), all_c: (False, 2),
        })
        self.assertEqual(res.roots, (self.a, self.b, c))
        self.assertEqual(len(res.clusters), 2)

    def test_three_folders_reject_any_nested_pair(self) -> None:
        inner = os.path.join(self.b, "inner")
        os.makedirs(inner)
        with self.assertRaises(ValueError):
            core.compare_folders(self.a, self.b, inner)

    def test_needs_at_least_two_folders(self) -> None:
        with self.assertRaises(ValueError):
            core.compare_folders(self.a)

    def test_cancel(self) -> None:
        self.write("A/a.txt", b"same")
        self.write("B/a.txt", b"same")
        token = core.CancelToken()
        token.cancel()
        res = core.compare_folders(self.a, self.b, cancel=token)
        self.assertTrue(res.cancelled)


def _set_offline(path: str) -> bool:
    """클라우드 전용 파일 흉내(오프라인 속성). 설정할 수 없으면 False."""
    if os.name != "nt":
        return False
    import ctypes
    attrs = ctypes.windll.kernel32.GetFileAttributesW(path)
    if attrs == 0xFFFFFFFF:
        return False
    ok = ctypes.windll.kernel32.SetFileAttributesW(
        path, attrs | core.FILE_ATTRIBUTE_OFFLINE)
    return bool(ok) and core._is_cloud_only(os.lstat(path))


class TestProtection(TempDirTestCase):
    def test_scan_skips_protected_folders(self) -> None:
        a = self.write("proj/a.bin", b"same")
        b = self.write("proj/b.bin", b"same")
        self.write("proj/.git/objects/x.bin", b"same")
        self.write("proj/node_modules/pkg/y.bin", b"same")
        res = core.find_duplicates(self.root)
        self.assertEqual(sorted(it.path for it in res.plan), sorted([a, b]))
        self.assertEqual(res.scan.skipped_protected, 2)

    def test_scan_skips_system_folder_given_by_environment(self) -> None:
        fake_pf = os.path.join(self.root, "pf")
        self.write("pf/app1/same.dll", b"dll")
        self.write("pf/app2/same.dll", b"dll")
        rules = core.ProtectionRules(system_dirs=(core._abs_key(fake_pf),))
        res = core.find_duplicates(self.root, rules=rules)
        self.assertEqual(res.plan, [])
        self.assertEqual(res.scan.skipped_protected, 1)

    def test_root_level_names_are_only_protected_at_drive_root(self) -> None:
        rules = core.ProtectionRules()
        self.assertEqual(rules.path_reason(r"D:\backup\windows\a.jpg"), "")
        self.assertNotEqual(rules.path_reason(r"D:\Windows\a.dll"), "")
        self.assertNotEqual(
            rules.path_reason(r"C:\Program Files\app\x.dll"), "")
        self.assertNotEqual(
            rules.path_reason(r"E:\work\site\node_modules\x\i.js"), "")
        self.assertEqual(rules.path_reason(r"E:\work\node_modules.txt"), "")

    def test_check_scan_root(self) -> None:
        self.assertEqual(core.check_scan_root(self.root), "")
        self.assertNotEqual(
            core.check_scan_root(os.path.join(self.root, "x", ".git")), "")
        self.assertNotEqual(core.check_scan_root(r"C:\Program Files"), "")

    def test_verify_refuses_target_in_protected_folder(self) -> None:
        keep = self.write("k.bin", b"same")
        target = self.write("repo/.git/t.bin", b"same")
        items = [core.PlanItem(keep, 4, 0, 0, 1, "", True),
                 core.PlanItem(target, 4, 0, 0, 1, "", False)]
        res = core.verify_items(items)
        self.assertEqual(res.ok, [])
        self.assertEqual([it.path for it in res.protected], [target])

    def test_empty_dirs_leave_git_internals_alone(self) -> None:
        os.makedirs(os.path.join(self.root, "repo", ".git", "refs", "heads"))
        os.makedirs(os.path.join(self.root, "empty"))
        dirs = [os.path.relpath(d, self.root)
                for d in core.find_empty_dirs(self.root)]
        self.assertEqual(dirs, ["empty"])

    def test_onedrive_detection(self) -> None:
        inside = os.path.join(self.root, "od", "사진", "a.jpg")
        roots = (core._abs_key(os.path.join(self.root, "od")),)
        self.assertTrue(core.in_onedrive(inside, roots))
        self.assertFalse(core.in_onedrive(
            os.path.join(self.root, "odx", "a.jpg"), roots))

    @unittest.skipUnless(os.name == "nt", "Windows 전용")
    def test_known_folder_returns_existing_folder(self) -> None:
        path = core.known_folder("downloads")
        self.assertTrue(os.path.isabs(path))


class TestCloudFiles(TempDirTestCase):
    def test_scan_skips_cloud_only_files(self) -> None:
        a = self.write("a.bin", b"same")
        b = self.write("b.bin", b"same")
        cloud = self.write("c.bin", b"same")
        if not _set_offline(cloud):
            self.skipTest("오프라인 속성을 설정할 수 없는 환경")
        res = core.find_duplicates(self.root)
        self.assertEqual(sorted(it.path for it in res.plan), sorted([a, b]))
        self.assertEqual(res.scan.skipped_cloud, 1)

    def test_verify_skips_cloud_target_and_blocks_cloud_keeper(self) -> None:
        keep = self.write("k.bin", b"same")
        target = self.write("t.bin", b"same")
        if not _set_offline(target):
            self.skipTest("오프라인 속성을 설정할 수 없는 환경")
        items = [core.PlanItem(keep, 4, 0, 0, 1, "", True),
                 core.PlanItem(target, 4, 0, 0, 1, "", False)]
        res = core.verify_items(items)
        self.assertEqual([it.path for it in res.cloud], [target])
        self.assertEqual(res.ok, [])

        swapped = [core.PlanItem(target, 4, 0, 0, 2, "", True),
                   core.PlanItem(keep, 4, 0, 0, 2, "", False)]
        res = core.verify_items(swapped)
        self.assertEqual(len(res.blocked), 1)
        self.assertEqual(res.ok, [])


class TestKeeperRecheck(TempDirTestCase):
    def _verified(self):
        files = self.make_dupset()
        plan = core.find_duplicates(self.root).plan
        verify = core.verify_items(plan)
        self.assertEqual(len(verify.ok), 2)
        return files, verify

    def test_group_is_kept_when_keeper_disappears_after_verify(self) -> None:
        files, verify = self._verified()
        os.remove(files["keep"])           # 다른 프로그램·동기화가 지움
        res = core.delete_files(verify.ok, keepers=verify.keepers, method="permanent")
        self.assertEqual(res.deleted, 0)
        self.assertEqual(res.skipped, 2)
        self.assertTrue(os.path.exists(files["a"]))
        self.assertTrue(os.path.exists(files["b"]))

    def test_group_is_kept_when_keeper_changes_after_verify(self) -> None:
        files, verify = self._verified()
        with open(files["keep"], "ab") as f:
            f.write(b"!")
        res = core.delete_files(verify.ok, keepers=verify.keepers, method="permanent")
        self.assertEqual(res.deleted, 0)
        self.assertTrue(all("유지 파일" in reason for _p, reason in res.skips))

    def test_verify_records_keeper_for_passed_groups(self) -> None:
        files, verify = self._verified()
        self.assertEqual([s.path for s in verify.keepers.values()],
                         [files["keep"]])


class TestJournal(TempDirTestCase):
    def _rows(self, path: str):
        with open(path, newline="", encoding="utf-8-sig") as f:
            return list(csv.DictReader(f))

    def test_journal_records_deleted_and_skipped_files(self) -> None:
        files = self.make_dupset()
        plan = core.find_duplicates(self.root).plan
        verify = core.verify_items(plan)
        with open(files["a"], "ab") as f:          # 검증 이후 바뀐 대상
            f.write(b"!")
        log_dir = os.path.join(self.root, "logs")
        with core.DeletionJournal(log_dir) as journal:
            res = core.delete_files(verify.ok, keepers=verify.keepers,
                                    journal=journal, method="permanent")
        self.assertEqual((res.deleted, res.skipped), (1, 1))
        rows = self._rows(journal.path)
        self.assertEqual(list(rows[0].keys()), core.JOURNAL_FIELDS)
        by_path = {r["path"]: r for r in rows}
        self.assertEqual(by_path[files["b"]]["result"], "영구 삭제")
        self.assertEqual(by_path[files["b"]]["keeper_path"], files["keep"])
        self.assertEqual(by_path[files["a"]]["result"], "건너뜀")
        self.assertTrue(by_path[files["a"]]["reason"])

    def test_empty_journal_leaves_no_file(self) -> None:
        log_dir = os.path.join(self.root, "logs")
        journal = core.DeletionJournal(log_dir)
        journal.close()
        self.assertEqual(journal.path, "")
        self.assertEqual(os.listdir(log_dir), [])


class TestDeleteMethods(TempDirTestCase):
    def _items(self):
        paths = [self.write("a.bin", b"x"), self.write("b.bin", b"x")]
        return paths, [core.PlanItem(p, 1, 0, 0, 1, "", False) for p in paths]

    def test_unknown_method_is_rejected(self) -> None:
        _paths, items = self._items()
        with self.assertRaises(ValueError):
            core.delete_files(items, method="shred")

    def test_trash_never_falls_back_to_permanent_delete(self) -> None:
        paths, items = self._items()
        with mock.patch.object(core, "trash_unavailable_reason",
                               return_value="휴지통이 없는 드라이브"), \
                mock.patch.object(core, "_send_to_trash",
                                  side_effect=AssertionError("호출 안 됨")):
            res = core.delete_files(items, method="trash")
        self.assertEqual((res.deleted, res.skipped), (0, 2))
        self.assertTrue(all(os.path.exists(p) for p in paths))

    def test_trash_reports_each_file(self) -> None:
        paths, items = self._items()
        outcome = {paths[0]: "", paths[1]: "휴지통으로 보내지 못했습니다"}
        with mock.patch.object(core, "trash_unavailable_reason",
                               return_value=""), \
                mock.patch.object(core, "_send_to_trash",
                                  return_value=outcome) as send:
            res = core.delete_files(items, method="trash")
        send.assert_called_once_with(paths, None)
        self.assertEqual((res.deleted, res.failed), (1, 1))
        self.assertEqual(res.removed, {paths[0]})

    @unittest.skipUnless(os.name == "nt", "Windows 전용")
    def test_failed_delete_does_not_make_file_read_only(self) -> None:
        path = self.write("locked.bin", b"x")
        with open(path, "rb"):                 # 열려 있으면 지울 수 없다
            error = core._remove_permanently(path)
        self.assertTrue(error)
        self.assertTrue(os.stat(path).st_mode & stat.S_IWRITE)

    @unittest.skipUnless(os.environ.get("DUPFINDER_REAL_TRASH") == "1",
                         "실제 휴지통 사용 (DUPFINDER_REAL_TRASH=1일 때만)")
    def test_real_recycle_bin(self) -> None:
        path = self.write("dupfinder-trash-test.txt", b"dupfinder test")
        if core.trash_unavailable_reason(path):
            self.skipTest("휴지통이 없는 드라이브")
        self.assertEqual(core._send_to_trash([path]), {path: ""})
        self.assertFalse(os.path.exists(path))


class TestReviewFollowUps(TempDirTestCase):
    def test_journal_write_failure_stops_before_next_group(self) -> None:
        paths = [self.write(f"g{i}/{n}.bin", b"x") for i in (1, 2)
                 for n in ("k", "t")]
        items = [core.PlanItem(paths[1], 1, 0, 0, 1, "", False),
                 core.PlanItem(paths[3], 1, 0, 0, 2, "", False)]
        keepers = {1: core.KeeperStamp(paths[0], 1, 0),
                   2: core.KeeperStamp(paths[2], 1, 0)}
        journal = core.DeletionJournal(os.path.join(self.root, "logs"))
        journal._file.close()                  # 쓰기 실패 흉내
        res = core.delete_files(items, keepers=keepers, journal=journal, method="permanent")
        journal.close()
        self.assertTrue(res.journal_error)
        self.assertEqual(res.deleted, 1)        # 첫 그룹만 처리하고 멈춤
        self.assertTrue(os.path.exists(paths[3]))

    def test_cloud_keeper_blocks_group_even_without_deep_check(self) -> None:
        keep = self.write("k.bin", b"same")
        target = self.write("t.bin", b"same")
        if not _set_offline(keep):
            self.skipTest("오프라인 속성을 설정할 수 없는 환경")
        items = [core.PlanItem(keep, 4, 0, 0, 1, "", True),
                 core.PlanItem(target, 4, 0, 0, 1, "", False)]
        res = core.verify_items(items, deep=False)
        self.assertEqual(len(res.blocked), 1)
        self.assertEqual(res.ok, [])

    @unittest.skipUnless(os.name == "nt", "Windows 전용")
    def test_verify_refuses_system_attribute_target(self) -> None:
        import ctypes
        keep = self.write("k.ini", b"same")
        target = self.write("sub/desktop.ini", b"same")
        ctypes.windll.kernel32.SetFileAttributesW(
            target, core.FILE_ATTRIBUTE_SYSTEM)
        items = [core.PlanItem(keep, 4, 0, 0, 1, "", True),
                 core.PlanItem(target, 4, 0, 0, 1, "", False)]
        res = core.verify_items(items)
        self.assertEqual([it.path for it in res.protected], [target])

    @unittest.skipUnless(os.name == "nt", "Windows 전용")
    def test_temp_folder_is_on_a_trash_capable_or_reported_drive(self) -> None:
        path = self.write("x.bin", b"x")
        root = core._volume_root(path)
        self.assertTrue(root.endswith("\\"))
        self.assertIsInstance(core.trash_unavailable_reason(path), str)


if __name__ == "__main__":
    unittest.main(verbosity=2)
