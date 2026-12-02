#!/usr/bin/env python3
"""快照式数据存储（按班次限定更正读写范围）。

核心设计：每次更正生成一个*新版本*，但更正的读写范围被严格限定在值班员
选中的那一个班次段：

* 指定 ``shift`` 的更正/查值只打开并读取选中班次的 CSV，其他班次的 CSV
  既不读取也不重写——即使其他班次暂时没有读权限，选中班次的更正仍可提交；
* 新版本目录中只为选中班次写一份新 CSV 正文并重算该段 min/max；其他班次
  通过**硬链接**（无法建硬链接时回退为指向基线版本文件的相对符号链接）
  直接沿用基线版本的已有文件，manifest 中以 ``storage="reused"`` 溯源；
* 再用原子替换的 ``CURRENT`` 指针发布版本。查询在开始时固定读取一次当前
  快照（``Snapshot``），随后段范围（manifest）与实际 CSV 路径都指向同一
  个已发布版本目录（未改写段的目录项是指向基线文件的链接，内容即基线
  已发布正文），从而保证"每次查询的读数和段范围来自同一版"。

兼容：

* 旧接口 ``get_record(id)`` / ``correct(id, value)`` 不带 ``shift`` 时
  仍按记录号全局定位（会扫描各段），发布时依旧只重写命中段；
* 旧数据卷（v000001~v000003 这类 manifest 无 ``storage`` 字段、各段 CSV
  为普通文件的版本）可直接加载，不做任何迁移。

并发模型（单进程多线程 / 单 gunicorn worker 多线程）：

* 查询不持写锁，固定快照后只读不可变的版本目录，更正期间照常完成；
* 更正持有写锁串行化，写新目录不触碰旧目录正文，最后原子发布；
* 更正失败（含模拟失败、校验失败、所选段读/写失败）时清理半成品目录、
  不发布，旧快照与旧读数原样保留。
"""
from __future__ import annotations

import csv
import json
import os
import shutil
import tempfile
import threading
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

from .sample_data import COLUMNS, write_seed


class StoreError(Exception):
    """存储层基础异常。"""


class RecordNotFound(StoreError):
    """更正/查询的记录号在指定范围（班次或当前版本）中不存在。"""


class InvalidVibration(StoreError):
    """更正的读数不是有效数字。"""


class UnknownShift(StoreError):
    """指定的班次名不在当前版本的段列表中。"""


class SegmentReadError(StoreError):
    """某个必读班次段的 CSV 打不开（无权限、文件缺失或格式 IO 错误）。

    异常消息同时包含班次名与实际文件路径（含符号链接解析后的真实路径），
    便于值班员定位是哪个班次、哪个文件出了问题。
    """

    def __init__(self, shift: str, path: str, cause: Optional[OSError] = None) -> None:
        self.shift = shift
        self.path = path
        try:
            self.real_path = os.path.realpath(path)
        except OSError:
            self.real_path = path
        self.cause = cause
        detail = f"{type(cause).__name__}: {cause}" if cause is not None else "无法打开"
        if self.real_path != os.path.abspath(path):
            location = f"{path}（解析后实际文件：{self.real_path}）"
        else:
            location = path
        super().__init__(f"必读班次段「{shift}」的 CSV 无法打开：{location}；{detail}")


class SimulatedFailure(StoreError):
    """按请求模拟的更正失败。"""


@dataclass(frozen=True)
class Segment:
    name: str
    filename: str
    path: str
    min_value: float
    max_value: float
    record_count: int

    def disjoint(self, low: float, high: float) -> bool:
        """该段的当前最小/最大值与查询区间是否不相交。"""
        return self.max_value < low or self.min_value > high


@dataclass(frozen=True)
class Snapshot:
    version: int
    directory: str
    segments: List[Segment]


@dataclass(frozen=True)
class QueryResult:
    version: int
    low: float
    high: float
    hits: List[Dict[str, Any]]
    opened_files: List[str]
    skipped_segments: List[Dict[str, float]]
    considered_segments: List[Dict[str, float]]


class SnapshotStore:
    def __init__(self, data_root: str) -> None:
        self.data_root = os.path.abspath(data_root)
        self._lock = threading.Lock()
        os.makedirs(os.path.join(self.data_root, "versions"), exist_ok=True)
        if not os.path.exists(os.path.join(self.data_root, "CURRENT")):
            write_seed(self.data_root, version=1)
        self._snapshot = self._load_snapshot(self._read_current_version())

    # ------------------------------------------------------------------ 内部
    def _read_current_version(self) -> int:
        with open(os.path.join(self.data_root, "CURRENT"), "r", encoding="utf-8") as f:
            return int(f.read().strip())

    def _load_snapshot(self, version: int) -> Snapshot:
        vdir = os.path.join(self.data_root, "versions", f"v{version:06d}")
        with open(os.path.join(vdir, "manifest.json"), "r", encoding="utf-8") as f:
            manifest = json.load(f)
        if manifest["version"] != version:
            raise StoreError(f"manifest 版本号与目录不一致: {vdir}")
        segments = [
            Segment(
                name=item["name"],
                filename=item["filename"],
                path=os.path.join(vdir, item["filename"]),
                min_value=float(item["min_value"]),
                max_value=float(item["max_value"]),
                record_count=int(item["record_count"]),
            )
            for item in manifest["segments"]
        ]
        return Snapshot(version=version, directory=vdir, segments=segments)

    def _resolve_shift(self, snap: Snapshot, shift: str) -> Segment:
        """按班次名（白班/晚班/夜班）或段文件名定位唯一分段。"""
        wanted = str(shift).strip()
        if not wanted:
            raise StoreError("班次不能为空")
        seg = next(
            (s for s in snap.segments if s.name == wanted or s.filename == wanted),
            None,
        )
        if seg is None:
            available = "、".join(f"{s.name}({s.filename})" for s in snap.segments)
            raise UnknownShift(
                f"当前版本 v{snap.version} 中没有班次「{wanted}」；可选班次：{available}"
            )
        return seg

    @staticmethod
    def _read_csv(path: str) -> List[Dict[str, str]]:
        with open(path, "r", newline="", encoding="utf-8") as f:
            return list(csv.DictReader(f))

    def _read_segment_rows(self, seg: Segment) -> List[Dict[str, str]]:
        """读取一个班次段 CSV，并把打开失败翻译成带班次/路径的明确异常。"""
        try:
            return self._read_csv(seg.path)
        except OSError as exc:
            raise SegmentReadError(seg.name, seg.path, exc) from exc

    @staticmethod
    def _reuse_existing_file(src_path: str, dst_path: str) -> str:
        """让新版本目录中的未改写段沿用基线已有文件。

        优先硬链接（同一 inode，不读不写 CSV 正文，新旧版本路径下都能打开）；
        若运行环境禁止硬链接（如 protected_hardlinks 且非文件属主），回退为
        相对符号链接，同样不触碰文件正文。返回实际使用的复用方式。
        """
        try:
            os.link(src_path, dst_path)
            return "hardlink"
        except OSError:
            rel_target = os.path.relpath(src_path, os.path.dirname(dst_path))
            os.symlink(rel_target, dst_path)
            return "symlink"

    # ------------------------------------------------------------------ 只读
    def current(self) -> Snapshot:
        """返回当前不可变快照（引用原子可见，无需加锁）。"""
        return self._snapshot

    def shifts(self) -> List[Dict[str, Any]]:
        """当前版本可选班次（仅读 manifest，不打开任何 CSV）。"""
        snap = self._snapshot
        return [
            {
                "name": s.name,
                "filename": s.filename,
                "path": s.path,
                "min_value": s.min_value,
                "max_value": s.max_value,
                "record_count": s.record_count,
            }
            for s in snap.segments
        ]

    def get_record(
        self, record_id: str, shift: Optional[str] = None
    ) -> Optional[Dict[str, Any]]:
        """按记录号读取当前值。

        传入 ``shift`` 时只读取该班次段的 CSV（网页两步流程的第一步）；
        不传 ``shift`` 时保持旧行为：遍历当前版本全部段全局查找。
        """
        record_id = str(record_id).strip()
        snap = self._snapshot
        if shift is not None and str(shift).strip():
            seg = self._resolve_shift(snap, shift)
            for row in self._read_segment_rows(seg):
                if row["record_id"] == record_id:
                    result = dict(row)
                    result["segment"] = seg.name
                    result["path"] = seg.path
                    result["vibration"] = float(row["vibration"])
                    return result
            return None

        for seg in snap.segments:
            for row in self._read_segment_rows(seg):
                if row["record_id"] == record_id:
                    result = dict(row)
                    result["segment"] = seg.name
                    result["path"] = seg.path
                    result["vibration"] = float(row["vibration"])
                    return result
        return None

    def query(self, low: float, high: float) -> QueryResult:
        """振动值区间查询。

        先以当前快照中每段的 min/max 做剪枝（不相交的段根本不打开），
        再打开剩余段 CSV 逐行过滤。命中记录、实际打开文件、段范围全部来自
        同一快照。被剪枝保留（与区间相交）的段若打不开，抛出
        :class:`SegmentReadError`，消息带上班次名与实际文件路径。
        """
        if low > high:
            raise StoreError("查询下限不得大于上限")
        snap = self._snapshot  # 整次查询固定同一版
        hits: List[Dict[str, Any]] = []
        opened_files: List[str] = []
        skipped: List[Dict[str, float]] = []
        considered: List[Dict[str, float]] = []

        for seg in snap.segments:
            seg_info = {
                "name": seg.name,
                "filename": seg.filename,
                "min_value": seg.min_value,
                "max_value": seg.max_value,
            }
            if seg.disjoint(low, high):
                skipped.append(seg_info)
                continue
            considered.append(seg_info)
            opened_files.append(seg.path)
            for row in self._read_segment_rows(seg):
                value = float(row["vibration"])
                if low <= value <= high:
                    hits.append(
                        {
                            "record_id": row["record_id"],
                            "shift": row["shift"],
                            "vibration": value,
                            "note": row["note"],
                            "segment": seg.name,
                        }
                    )

        hits.sort(key=lambda r: r["record_id"])
        return QueryResult(
            version=snap.version,
            low=low,
            high=high,
            hits=hits,
            opened_files=opened_files,
            skipped_segments=skipped,
            considered_segments=considered,
        )

    # ------------------------------------------------------------------ 更正
    def correct(
        self,
        record_id: str,
        new_value: Any,
        simulate_failure: bool = False,
        shift: Optional[str] = None,
    ) -> Dict[str, Any]:
        """按记录号更正读数，成功则发布新版本；任何失败都保留旧版本不动。

        传入 ``shift`` 时，定位与读取只发生在该班次段内，新版本也只重写该段
        CSV；其余班次沿用基线文件。不传 ``shift`` 为旧接口兼容路径：全局
        扫描定位记录，但发布时同样只重写命中的那一个段。
        """
        try:
            new_value = float(new_value)
        except (TypeError, ValueError) as exc:
            raise InvalidVibration(f"读数必须是数字，收到: {new_value!r}") from exc

        record_id = str(record_id).strip()
        if not record_id:
            raise StoreError("记录号不能为空")

        with self._lock:
            base = self._snapshot  # 以当前最新版为基线
            scoped = bool(shift is not None and str(shift).strip())

            target_seg: Optional[Segment] = None
            target_rows: Optional[List[Dict[str, str]]] = None
            target_row: Optional[Dict[str, str]] = None

            if scoped:
                # 新流程：只解析、只读取值班员选中的那一个班次 CSV。
                assert shift is not None
                target_seg = self._resolve_shift(base, shift)
                target_rows = self._read_segment_rows(target_seg)
                target_row = next(
                    (row for row in target_rows if row["record_id"] == record_id),
                    None,
                )
                if target_row is None:
                    raise RecordNotFound(
                        f"班次「{target_seg.name}」文件 {target_seg.filename} "
                        f"（当前版本 v{base.version}）中找不到记录 {record_id}"
                    )
            else:
                # 旧接口兼容：未指定班次时遍历各段定位（读范围为全部段），
                # 一旦命中即停止，后续发布仍只重写命中段。
                for seg in base.segments:
                    rows = self._read_segment_rows(seg)
                    match = next(
                        (row for row in rows if row["record_id"] == record_id), None
                    )
                    if match is not None:
                        target_seg = seg
                        target_rows = rows
                        target_row = match
                        break
                if target_seg is None or target_row is None:
                    raise RecordNotFound(
                        f"当前版本 v{base.version} 中找不到记录 {record_id}"
                    )

            assert target_seg is not None and target_rows is not None and target_row is not None
            old_value = float(target_row["vibration"])
            target_shift = target_row.get("shift") or target_seg.name
            target_note = target_row.get("note", "")

            new_version = base.version + 1
            new_dir = os.path.join(
                self.data_root, "versions", f"v{new_version:06d}"
            )
            # 半成品放在临时目录，失败整体删除，绝不留下半版本
            tmp_dir = tempfile.mkdtemp(
                prefix=f".v{new_version:06d}.tmp-",
                dir=os.path.join(self.data_root, "versions"),
            )
            written_files: List[str] = []
            reused_files: List[Dict[str, str]] = []
            try:
                manifest_segments: List[Dict[str, Any]] = []
                for seg in base.segments:
                    out_path = os.path.join(tmp_dir, seg.filename)
                    if seg is target_seg:
                        # 唯一被重写正文的段：仅使用上面已读出的选中段行数据。
                        new_min: Optional[float] = None
                        new_max: Optional[float] = None
                        with open(out_path, "w", newline="", encoding="utf-8") as f:
                            writer = csv.DictWriter(f, fieldnames=COLUMNS)
                            writer.writeheader()
                            for row in target_rows:
                                if row["record_id"] == record_id:
                                    row = dict(row)
                                    row["vibration"] = repr(new_value)
                                value = float(row["vibration"])
                                new_min = value if new_min is None else min(new_min, value)
                                new_max = value if new_max is None else max(new_max, value)
                                writer.writerow(row)
                        written_files.append(seg.filename)
                        manifest_segments.append(
                            {
                                "name": seg.name,
                                "filename": seg.filename,
                                "min_value": new_min,
                                "max_value": new_max,
                                "record_count": len(target_rows),
                                "storage": "written",
                            }
                        )
                    else:
                        # 其他班次：不读 CSV、不写正文，目录项直接沿用基线文件。
                        reuse_kind = self._reuse_existing_file(seg.path, out_path)
                        reused_files.append(
                            {
                                "name": seg.name,
                                "filename": seg.filename,
                                "reuse": reuse_kind,
                                "source_path": seg.path,
                            }
                        )
                        manifest_segments.append(
                            {
                                "name": seg.name,
                                "filename": seg.filename,
                                "min_value": seg.min_value,
                                "max_value": seg.max_value,
                                "record_count": seg.record_count,
                                "storage": "reused",
                                "reuse": reuse_kind,
                                "reused_from_version": base.version,
                            }
                        )

                # 模拟失败点：文件已写好但不发布，旧版本保持完好
                if simulate_failure:
                    raise SimulatedFailure(
                        f"已按请求模拟更正失败（记录 {record_id}，班次 {target_seg.name}），"
                        "未发布新版本"
                    )

                manifest = {
                    "version": new_version,
                    "created_at": datetime.now(timezone.utc).isoformat(),
                    "base_version": base.version,
                    "scope": {
                        "shift": target_seg.name,
                        "filename": target_seg.filename,
                        "shift_scoped": scoped,
                    },
                    "correction": {
                        "record_id": record_id,
                        "old_value": old_value,
                        "new_value": new_value,
                        "shift": target_shift,
                        "note": target_note,
                        "simulated_failure": False,
                    },
                    "segments": manifest_segments,
                }
                tmp_manifest = os.path.join(tmp_dir, "manifest.json.tmp")
                with open(tmp_manifest, "w", encoding="utf-8") as f:
                    json.dump(manifest, f, ensure_ascii=False, indent=2)
                os.replace(tmp_manifest, os.path.join(tmp_dir, "manifest.json"))

                # 原子发布目录与指针
                os.replace(tmp_dir, new_dir)
                tmp_current = os.path.join(
                    self.data_root, f".CURRENT.tmp.{os.getpid()}"
                )
                with open(tmp_current, "w", encoding="utf-8") as f:
                    f.write(str(new_version))
                os.replace(tmp_current, os.path.join(self.data_root, "CURRENT"))

                self._snapshot = self._load_snapshot(new_version)
            except BaseException:
                shutil.rmtree(tmp_dir, ignore_errors=True)
                raise

        return {
            "version": new_version,
            "record_id": record_id,
            "old_value": old_value,
            "new_value": new_value,
            "segment": target_seg.name,
            "shift": target_seg.name,
            "scope": "shift",
            "written_files": written_files,
            "reused_files": reused_files,
        }
