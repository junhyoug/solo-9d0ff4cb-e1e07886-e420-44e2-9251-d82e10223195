"""班次范围收缩改造的专项自测。

覆盖任务要求的四类场景：

1. 文件读写范围：指定 ``shift`` 的查值/更正只打开、只写选中班次 CSV，
   其他班次以硬链接/符号链接沿用已有文件；
2. 必读段打不开：区间查询命中被剪枝保留但无法打开的段时，异常/HTTP
   错误必须带上班次名与实际文件路径；
3. 权限恢复：chmod 恢复后，直接从当前已发布版本查到该段；
4. 重启：新建 ``SnapshotStore`` / 新 Flask app 指向同一数据根，成功更正
   的读数仍可查到。

权限用例通过 ``chmod 000`` 制造真实 EACCES；若以 root 运行（DAC 绕过
权限位）则自动跳过——root 环境下请用 ``scripts/demo_permission.py`` 的
非 root 容器覆盖或 monkeypatch 模拟。
"""
from __future__ import annotations

import builtins
import os
import tempfile
import unittest
from unittest import mock

from app import create_app
from app.store import (
    RecordNotFound,
    SegmentReadError,
    SnapshotStore,
    UnknownShift,
)

AS_ROOT = os.geteuid() == 0


class ShiftTestBase(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.data_root = os.path.join(self.tmp.name, "data")
        self.store = SnapshotStore(self.data_root)

    def seg(self, snap, name: str):
        return next(s for s in snap.segments if s.name == name)

    def deny(self, paths) -> None:
        for path in paths:
            os.chmod(path, 0o000)

    def allow(self, paths) -> None:
        for path in paths:
            os.chmod(path, 0o644)


class ShiftScopedReadTests(ShiftTestBase):
    def test_lookup_with_shift_reads_only_that_segment(self):
        record = self.store.get_record("R0012", shift="夜班")
        self.assertIsNotNone(record)
        self.assertEqual(record["vibration"], 9.1)
        self.assertEqual(record["segment"], "夜班")
        self.assertTrue(record["path"].endswith("night.csv"))

        # 记录号属于白班，却在夜班范围内查 → None（不扫描其他段）
        self.assertIsNone(self.store.get_record("R0001", shift="夜班"))
        self.assertIsNone(self.store.get_record("R0012", shift="白班"))

    def test_unknown_shift_raises(self):
        with self.assertRaises(UnknownShift):
            self.store.get_record("R0001", shift="台风班")
        with self.assertRaises(UnknownShift):
            self.store.correct("R0001", 1.0, shift="台风班")
        self.assertEqual(self.store.current().version, 1)

    def test_read_scope_spy_only_selected_csv_opened(self):
        base_night = self.seg(self.store.current(), "夜班").path
        reads: list[str] = []
        orig_read_csv = SnapshotStore._read_csv

        def spy(path):
            reads.append(os.path.abspath(path))
            return orig_read_csv(path)

        with mock.patch.object(SnapshotStore, "_read_csv", staticmethod(spy)):
            info = self.store.correct("R0012", 9.3, shift="夜班")

        self.assertEqual(info["version"], 2)
        # 更正过程中唯一被读取的 CSV 就是基线 v1 的选中夜班段
        self.assertEqual(reads, [os.path.abspath(base_night)], reads)
        self.assertTrue(reads[0].endswith(os.path.join("v000001", "night.csv")))

    def test_write_scope_spy_only_selected_csv_written(self):
        writes: list[str] = []
        real_open = builtins.open

        def recording_open(file, mode="r", *args, **kwargs):  # type: ignore[no-untyped-def]
            if any(flag in str(mode) for flag in ("w", "a", "x")):
                writes.append(os.path.abspath(os.fspath(file)))
            return real_open(file, mode, *args, **kwargs)

        with mock.patch("builtins.open", recording_open):
            self.store.correct("R0012", 9.3, shift="夜班")

        csv_writes = [p for p in writes if p.endswith(".csv")]
        self.assertEqual(len(csv_writes), 1, writes)
        self.assertTrue(csv_writes[0].endswith("night.csv"), csv_writes)
        self.assertIn(".v000002.tmp-", csv_writes[0], csv_writes)
        self.assertFalse(any(p.endswith(("day.csv", "evening.csv")) for p in writes), writes)
        # manifest 临时文件与 CURRENT 指针临时文件各写一次
        self.assertTrue(any(p.endswith("manifest.json.tmp") for p in writes), writes)
        self.assertTrue(any(os.path.basename(p).startswith(".CURRENT.tmp.") for p in writes), writes)


class ShiftScopedCorrectionTests(ShiftTestBase):
    @unittest.skipIf(AS_ROOT, "root 绕过 chmod 权限位，无法真实模拟 EACCES")
    def test_correct_night_succeeds_while_day_and_evening_unreadable(self):
        base = self.store.current()
        day_path = self.seg(base, "白班").path
        evening_path = self.seg(base, "晚班").path
        night_path = self.seg(base, "夜班").path
        self.deny([day_path, evening_path])
        self.addCleanup(self.allow, [day_path, evening_path, night_path])

        # 其他班次不可读：带 shift 的查值仍只碰夜班
        record = self.store.get_record("R0012", shift="夜班")
        self.assertEqual(record["vibration"], 9.1)

        info = self.store.correct("R0012", 9.3, shift="夜班")
        self.assertEqual(info["version"], 2)
        self.assertEqual(info["old_value"], 9.1)
        self.assertEqual(info["new_value"], 9.3)
        self.assertEqual(info["shift"], "夜班")
        self.assertEqual(info["written_files"], ["night.csv"])
        self.assertEqual({f["name"] for f in info["reused_files"]}, {"白班", "晚班"})

        new_snap = self.store.current()
        self.assertEqual(new_snap.version, 2)
        # 新版夜班正文确实是新值
        night_new = self.seg(new_snap, "夜班").path
        rows = self.store._read_csv(night_new)
        r9 = next(r for r in rows if r["record_id"] == "R0012")
        self.assertEqual(float(r9["vibration"]), 9.3)
        self.assertEqual(len(rows), 4)

        # 其他班次在新版目录中仍有目录项，且沿用基线同一文件（硬链接同 inode，
        # 或回退为指向基线的相对符号链接），内容逐字节不变。
        for name, base_path in (("白班", day_path), ("晚班", evening_path)):
            new_path = self.seg(new_snap, name).path
            self.assertTrue(os.path.exists(new_path) or os.path.islink(new_path))
            if os.path.islink(new_path):
                self.assertEqual(os.path.realpath(new_path), os.path.realpath(base_path))
            else:
                self.assertEqual(os.stat(new_path).st_ino, os.stat(base_path).st_ino, name)

        # 夜班段范围随更正重算：max 9.3
        night_seg = self.seg(new_snap, "夜班")
        self.assertEqual((night_seg.min_value, night_seg.max_value), (5.9, 9.3))
        # 其他段范围原样沿用
        self.assertEqual((self.seg(new_snap, "白班").min_value, self.seg(new_snap, "白班").max_value), (2.4, 6.2))
        self.assertEqual((self.seg(new_snap, "晚班").min_value, self.seg(new_snap, "晚班").max_value), (3.6, 7.1))

        # 只查夜班区间 [7.5,10]：白班/晚班按范围剪枝，不打开不可读文件，查询照常
        result = self.store.query(7.5, 10.0)
        self.assertEqual(result.version, 2)
        self.assertEqual([s["name"] for s in result.skipped_segments], ["白班", "晚班"])
        self.assertEqual(len(result.opened_files), 1)
        self.assertTrue(result.opened_files[0].endswith("night.csv"))
        self.assertEqual({h["record_id"] for h in result.hits}, {"R0011", "R0012"})
        r9_hit = next(h for h in result.hits if h["record_id"] == "R0012")
        self.assertEqual(r9_hit["vibration"], 9.3)

    @unittest.skipIf(AS_ROOT, "root 绕过 chmod 权限位")
    def test_required_unreadable_segment_reports_shift_and_path(self):
        base = self.store.current()
        day_path = self.seg(base, "白班").path
        self.deny([day_path])
        self.addCleanup(self.allow, [day_path])

        # [3,5] 与白班 [2.4,6.2]、晚班 [3.6,7.1] 都相交；按 manifest 顺序
        # 白班是第一个必读段，打开即 EACCES。
        with self.assertRaises(SegmentReadError) as ctx:
            self.store.query(3.0, 5.0)
        err = ctx.exception
        self.assertEqual(err.shift, "白班")
        self.assertTrue(err.path.endswith(os.path.join("v000001", "day.csv")), err.path)
        self.assertIn("白班", str(err))
        self.assertIn(err.path, str(err))

        # 带 shift 的查值若选中的正是不可读段，同样报出班次与路径，且不发布
        with self.assertRaises(SegmentReadError):
            self.store.get_record("R0001", shift="白班")
        self.assertEqual(self.store.current().version, 1)

    @unittest.skipIf(AS_ROOT, "root 绕过 chmod 权限位")
    def test_permission_restored_query_from_published_version(self):
        base = self.store.current()
        day_path = self.seg(base, "白班").path
        evening_path = self.seg(base, "晚班").path
        self.deny([day_path, evening_path])
        self.addCleanup(self.allow, [day_path, evening_path])

        # 先在其他班次不可读时更正夜班（发布 v2，白班/晚班以链接沿用 v1 文件）
        self.store.correct("R0012", 9.3, shift="夜班")
        self.assertEqual(self.store.current().version, 2)

        # 权限仍未恢复：查与白班相交的区间必须明确报错
        with self.assertRaises(SegmentReadError) as ctx:
            self.store.query(3.0, 5.0)
        self.assertEqual(ctx.exception.shift, "白班")

        # 恢复读权限（恢复的是被 chmod 的已发布文件路径；硬链接同 inode）
        self.allow([day_path, evening_path])

        # 直接从当前已发布版本 v2 查到白班段数据
        result = self.store.query(3.0, 5.0)
        self.assertEqual(result.version, 2)
        ids = {h["record_id"] for h in result.hits}
        self.assertIn("R0002", ids)  # 白班 R0002=3.1
        self.assertIn("R0005", ids)  # 晚班 R0005=3.6
        self.assertIn("R0006", ids)  # 晚班 R0006=4.2
        day_hit = next(h for h in result.hits if h["record_id"] == "R0002")
        self.assertEqual(day_hit["vibration"], 3.1)
        # 实际打开的文件包含 v2 发布目录下的白班/晚班目录项
        self.assertTrue(any(p.endswith("day.csv") for p in result.opened_files))
        self.assertTrue(any(p.endswith("evening.csv") for p in result.opened_files))

    @unittest.skipIf(AS_ROOT, "root 绕过 chmod 权限位")
    def test_selected_shift_unreadable_keeps_old_version(self):
        night_path = self.seg(self.store.current(), "夜班").path
        self.deny([night_path])
        self.addCleanup(self.allow, [night_path])

        with self.assertRaises(SegmentReadError) as ctx:
            self.store.correct("R0012", 9.3, shift="夜班")
        self.assertEqual(ctx.exception.shift, "夜班")
        # 更正未生效：版本指针仍是 v1，半成品临时目录已清理
        self.assertEqual(self.store.current().version, 1)
        self.assertEqual(
            sorted(os.listdir(os.path.join(self.data_root, "versions"))),
            ["v000001"],
        )
        with open(os.path.join(self.data_root, "CURRENT"), encoding="utf-8") as f:
            self.assertEqual(f.read().strip(), "1")

        # 恢复权限后旧读数原样还在
        self.allow([night_path])
        record = self.store.get_record("R0012", shift="夜班")
        self.assertEqual(record["vibration"], 9.1)

    def test_scoped_record_not_found_in_selected_shift(self):
        with self.assertRaises(RecordNotFound) as ctx:
            self.store.correct("R0001", 1.0, shift="夜班")
        self.assertIn("夜班", str(ctx.exception))
        self.assertIn("night.csv", str(ctx.exception))
        self.assertEqual(self.store.current().version, 1)

    def test_restart_reloads_corrected_reading_from_volume(self):
        self.store.correct("R0012", 9.3, shift="夜班")
        # 模拟进程重启：同一数据根新建存储，从 CURRENT + 各版本目录重新加载
        restarted = SnapshotStore(self.data_root)
        self.assertEqual(restarted.current().version, 2)
        record = restarted.get_record("R0012", shift="夜班")
        self.assertIsNotNone(record)
        self.assertEqual(record["vibration"], 9.3)
        night = self.seg(restarted.current(), "夜班")
        self.assertEqual((night.min_value, night.max_value), (5.9, 9.3))
        # 重启后区间查询与独立文件复核一致
        result = restarted.query(7.5, 10.0)
        self.assertEqual({h["record_id"] for h in result.hits}, {"R0011", "R0012"})


class ShiftHttpApiTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.data_root = os.path.join(self.tmp.name, "data")
        self.app = create_app(data_root=self.data_root)
        self.client = self.app.test_client()

    def test_page_and_static_include_shift_picker(self):
        with self.client.get("/") as page:
            self.assertEqual(page.status_code, 200)
            self.assertIn('id="c-shift"', page.get_data(as_text=True))
        with self.client.get("/static/app.js") as js:
            self.assertEqual(js.status_code, 200)
            self.assertIn("shift=", js.get_data(as_text=True))

    def test_shift_scoped_record_api(self):
        resp = self.client.get("/api/records/R0012?shift=%E5%A4%9C%E7%8F%AD")
        self.assertEqual(resp.status_code, 200)
        data = resp.get_json()
        self.assertEqual(data["record"]["vibration"], 9.1)
        self.assertEqual(data["record"]["segment"], "夜班")

        resp = self.client.get("/api/records/R0001?shift=夜班")
        self.assertEqual(resp.status_code, 404)
        self.assertIn("夜班", resp.get_json()["error"])

        resp = self.client.get("/api/records/R0001?shift=unknown")
        self.assertEqual(resp.status_code, 400)
        self.assertEqual(resp.get_json()["kind"], "unknown_shift")

    @unittest.skipIf(AS_ROOT, "root 绕过 chmod 权限位")
    def test_http_permission_scenario_and_restart(self):
        seg = self.client.get("/api/segments").get_json()
        paths = {s["name"]: s["path"] for s in seg["segments"]}
        os.chmod(paths["白班"], 0o000)
        os.chmod(paths["晚班"], 0o000)
        self.addCleanup(os.chmod, paths["白班"], 0o644)
        self.addCleanup(os.chmod, paths["晚班"], 0o644)

        # 其他班次不可读：夜班查值与更正都成功
        resp = self.client.get("/api/records/R0012?shift=夜班")
        self.assertEqual(resp.status_code, 200, resp.get_data(as_text=True))

        resp = self.client.post(
            "/api/correct",
            json={"record_id": "R0012", "new_value": 9.3, "shift": "夜班"},
        )
        self.assertEqual(resp.status_code, 200, resp.get_data(as_text=True))
        body = resp.get_json()
        self.assertEqual(body["version"], 2)
        self.assertEqual(body["written_files"], ["night.csv"])

        # 区间查询碰到不可读的白班段：400 + kind + 班次 + 路径
        resp = self.client.get("/api/query?low=3&high=5")
        self.assertEqual(resp.status_code, 400)
        err = resp.get_json()
        self.assertEqual(err["kind"], "segment_unreadable")
        self.assertEqual(err["shift"], "白班")
        self.assertTrue(err["path"].endswith("day.csv"))
        self.assertIn("白班", err["error"])
        self.assertIn(err["path"], err["error"])

        # 夜班专属区间不受其他班次权限影响
        resp = self.client.get("/api/query?low=7.5&high=10")
        self.assertEqual(resp.status_code, 200)
        ids = {h["record_id"] for h in resp.get_json()["hits"]}
        self.assertEqual(ids, {"R0011", "R0012"})

        # 恢复权限 → 从已发布 v2 查到白班段
        os.chmod(paths["白班"], 0o644)
        os.chmod(paths["晚班"], 0o644)
        resp = self.client.get("/api/query?low=3&high=5")
        self.assertEqual(resp.status_code, 200, resp.get_data(as_text=True))
        data = resp.get_json()
        self.assertEqual(data["version"], 2)
        self.assertIn("R0002", {h["record_id"] for h in data["hits"]})

        # 重启（新 app/新 store 指向同一卷）后更正仍在
        app2 = create_app(data_root=self.data_root)
        client2 = app2.test_client()
        resp = client2.get("/api/records/R0012?shift=夜班")
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.get_json()["record"]["vibration"], 9.3)
        resp = client2.get("/api/segments")
        self.assertEqual(resp.get_json()["version"], 2)


if __name__ == "__main__":
    unittest.main(verbosity=2)
