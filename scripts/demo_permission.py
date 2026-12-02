#!/usr/bin/env python3
"""端到端演示/自测：其他班次 CSV 无读权限时，选中班次的查值与更正照常。

两种用法：

1. 本地全自动（默认）：新建临时数据根，用与 Docker 入口相同的
   ``gunicorn 'app:create_app()'`` 方式拉起真实服务，真实 chmod 掉
   白班/晚班 CSV，走完"选夜班 → 查 R0012 原值 → 提交 9.3 → 区间查询
   碰到不可读白班段并报班次+路径 → 夜班区间查询照常 → 恢复权限 →
   从已发布 v2 查到白班 → 重启服务验证持久化"全流程。

       python3 scripts/demo_permission.py
       python3 scripts/demo_permission.py --port 8011 --keep

2. 只做 HTTP 走查（服务已由 docker compose / 手动启动，权限已在
   数据卷侧设置好）：

       python3 scripts/demo_permission.py --client-only --base-url http://localhost:8000

脚本只依赖标准库；本地编排模式会把仓库根与 .pylibs 加入子进程 PYTHONPATH。
"""
from __future__ import annotations

import argparse
import json
import os
import signal
import socket
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
TARGET_SHIFT = "夜班"
TARGET_RECORD = "R0012"   # 夜班最后一条，初始 9.1
OLD_VALUE = 9.1
NEW_VALUE = 9.3
DENY_SHIFTS = ["白班", "晚班"]
DENY_QUERY = (3.0, 5.0)   # 与白班 [2.4,6.2]、晚班 [3.6,7.1] 相交
NIGHT_QUERY = (7.5, 10.0)  # 只与夜班 [5.9,9.1] 相交（白/晚被剪枝）


class StepReporter:
    def __init__(self) -> None:
        self.failures: list[str] = []
        self.passes = 0

    def step(self, title: str) -> None:
        print(f"\n{'=' * 72}\n{title}\n{'=' * 72}")

    def check(self, label: str, ok: bool, detail: str = "") -> bool:
        mark = "PASS" if ok else "FAIL"
        print(f"[{mark}] {label}" + (f"\n       {detail}" if detail else ""))
        if ok:
            self.passes += 1
        else:
            self.failures.append(label)
        return ok


def http_call(base: str, method: str, path: str, payload: dict | None = None,
              timeout: float = 10.0) -> tuple[int, dict]:
    url = base.rstrip("/") + path
    data = json.dumps(payload).encode("utf-8") if payload is not None else None
    req = urllib.request.Request(url, data=data, method=method)
    if data is not None:
        req.add_header("Content-Type", "application/json")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8")
            return resp.status, json.loads(raw) if raw else {}
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode("utf-8")
        try:
            return exc.code, json.loads(raw)
        except json.JSONDecodeError:
            return exc.code, {"error": raw}


def wait_ready(base: str, timeout: float = 40.0) -> bool:
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            status, _ = http_call(base, "GET", "/api/segments", timeout=3)
            if status == 200:
                return True
        except (urllib.error.URLError, ConnectionError, OSError):
            time.sleep(0.4)
    return False


def pick_free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind("127.0.0.1", 0)
        return s.getsockname()[1]


def start_server(data_root: str, port: int) -> subprocess.Popen:
    env = dict(os.environ)
    pylibs = os.path.join(ROOT, ".pylibs")
    pythonpath = [p for p in [pylibs, ROOT] if os.path.isdir(p)]
    env["PYTHONPATH"] = os.pathsep.join(pythonpath) + (
        os.pathsep + env["PYTHONPATH"] if env.get("PYTHONPATH") else ""
    )
    env["VIBRATION_DATA_ROOT"] = data_root
    cmd = [
        sys.executable, "-m", "gunicorn", "app:create_app()",
        "--bind", f"127.0.0.1:{port}",
        "--workers", "1", "--threads", "4", "--timeout", "60",
    ]
    proc = subprocess.Popen(
        cmd, cwd=ROOT, env=env,
        stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
        start_new_session=True, text=True,
    )
    return proc


def stop_server(proc: subprocess.Popen, reporter: StepReporter) -> None:
    if proc.poll() is not None:
        return
    try:
        os.killpg(proc.pid, signal.SIGTERM)
        proc.wait(timeout=15)
    except Exception:
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except OSError:
            proc.kill()
        proc.wait(timeout=10)


def read_server_log(proc: subprocess.Popen, max_chars: int = 4000) -> str:
    try:
        out = proc.stdout.read() if proc.stdout else ""
        return out[-max_chars:]
    except Exception:
        return ""


def fs_deny(paths: list[str], reporter: StepReporter) -> None:
    for path in paths:
        os.chmod(path, 0o000)
    reporter.check("已 chmod 000 其他班次 CSV（真实 EACCES）", True,
                   "\n".join(f"  denied: {p}" for p in paths))


def fs_restore(paths: list[str], reporter: StepReporter) -> None:
    for path in paths:
        try:
            os.chmod(path, 0o644)
        except OSError as exc:
            reporter.check(f"恢复权限 {path}", False, str(exc))
    reporter.check("已恢复其他班次 CSV 读权限 (0644)", True)


def run_http_walkthrough(base: str, reporter: StepReporter,
                         denied_paths: list[str] | None = None) -> None:
    """对运行中的服务执行网页同款两步流程 + 查询/恢复验证。"""
    reporter.step("步骤 0：读取 /api/segments（只看 manifest，不打开 CSV）")
    status, seg = http_call(base, "GET", "/api/segments")
    reporter.check("GET /api/segments = 200", status == 200, f"HTTP {status}")
    if status != 200:
        return
    version = seg["version"]
    path_by_shift = {s["name"]: s["path"] for s in seg["segments"]}
    print(f"  当前版本 v{version}")
    for s in seg["segments"]:
        print(f"  - {s['name']:<3} {s['filename']:<14} "
              f"range=[{s['min_value']},{s['max_value']}] path={s['path']}")

    reporter.step(f"步骤 1（网页第 1 步）：选择班次「{TARGET_SHIFT}」，"
                  f"按记录号 {TARGET_RECORD} 查看原值 —— 只读选中班次 CSV")
    qs = urllib.parse.urlencode({"shift": TARGET_SHIFT})
    status, data = http_call(base, "GET", f"/api/records/{TARGET_RECORD}?{qs}")
    ok = status == 200 and data.get("record", {}).get("vibration") == OLD_VALUE
    reporter.check(f"带 shift 查 {TARGET_RECORD} 返回 {OLD_VALUE}", ok,
                   f"HTTP {status} body={json.dumps(data, ensure_ascii=False)[:400]}")
    if status == 200:
        print(f"  记录: {data['record']['record_id']} "
              f"shift={data['record'].get('shift')} segment={data['record'].get('segment')} "
              f"vibration={data['record']['vibration']}")
        print(f"  实际只读文件: {data['record'].get('path')}")

    # 选错班次查目标记录：只会访问所选段。若该段可读 → 404（不跨段扫描）；
    # 若该段正好处于不可读状态 → 400 并报该班次+路径（同样证明没有去扫其他段）。
    status, data = http_call(base, "GET", f"/api/records/{TARGET_RECORD}?shift="
                                          + urllib.parse.quote("白班"))
    if status == 404:
        reporter.check("在「白班」中查夜班记录 → 404（不跨段扫描）", True, data.get("error", ""))
    elif status == 400 and data.get("kind") == "segment_unreadable" and data.get("shift") == "白班":
        reporter.check("在不可读的「白班」中查询 → 仅报白班路径（未扫描其他班次）", True,
                       data.get("error", ""))
    else:
        reporter.check("在「白班」中查夜班记录应 404 或段不可读 400", False,
                       f"HTTP {status} body={json.dumps(data, ensure_ascii=False)[:300]}")

    reporter.step(f"步骤 2（网页第 2 步）：提交更正 {TARGET_RECORD} {OLD_VALUE}→{NEW_VALUE}"
                  f"，body 带 shift={TARGET_SHIFT}；其他班次保持不可读")
    status, data = http_call(base, "POST", "/api/correct", {
        "record_id": TARGET_RECORD, "new_value": NEW_VALUE, "shift": TARGET_SHIFT,
    })
    ok = (status == 200 and data.get("version") == version + 1
          and data.get("written_files") == ["night.csv"]
          and {f["name"] for f in data.get("reused_files", [])} == set(DENY_SHIFTS))
    reporter.check("更正成功并发布新版本，且只写 night.csv、其余段复用", ok,
                  f"HTTP {status} body={json.dumps(data, ensure_ascii=False)[:600]}")
    if status == 200:
        print(f"  新版本 v{data['version']}：{data['record_id']} "
              f"{data['old_value']} → {data['new_value']}（班次 {data.get('shift')}）")
        print("  新写正文文件:", data["written_files"])
        for f in data["reused_files"]:
            print(f"  沿用已有文件: {f['name']} -> {f['reuse']} ({f['source_path']})")
        new_version = data["version"]
    else:
        new_version = version

    reporter.step(f"步骤 3：区间查询 {DENY_QUERY} 与不可读的白班段相交 —— "
                  "应报出班次与实际文件路径")
    qs = urllib.parse.urlencode({"low": DENY_QUERY[0], "high": DENY_QUERY[1]})
    status, data = http_call(base, "GET", f"/api/query?{qs}")
    ok = (status == 400 and data.get("kind") == "segment_unreadable"
          and data.get("shift") == "白班"
          and str(data.get("path", "")).endswith("day.csv")
          and "白班" in data.get("error", "") and data.get("path", "") in data.get("error", ""))
    reporter.check("必读段打不开 → 400 且含班次「白班」与 day.csv 实际路径", ok,
                   f"HTTP {status}\n       error={data.get('error')}\n"
                   f"       path={data.get('path')} real_path={data.get('real_path')}")

    reporter.step(f"步骤 4：夜班专属区间 {NIGHT_QUERY} 按段范围剪枝 —— "
                  "不打开白/晚班，更正期间查询照常")
    qs = urllib.parse.urlencode({"low": NIGHT_QUERY[0], "high": NIGHT_QUERY[1]})
    status, data = http_call(base, "GET", f"/api/query?{qs}")
    ids = {h["record_id"] for h in data.get("hits", [])} if status == 200 else set()
    ok = status == 200 and data.get("version") == new_version and ids == {"R0011", TARGET_RECORD}
    corrected = next((h for h in data.get("hits", []) if h["record_id"] == TARGET_RECORD), None)
    ok = ok and corrected is not None and corrected["vibration"] == NEW_VALUE
    reporter.check(f"夜班区间查询命中 R0011/R{TARGET_RECORD[1:]} 且新值 {NEW_VALUE}", ok,
                   f"HTTP {status} version={data.get('version')} ids={sorted(ids)} "
                   f"opened={data.get('opened_files')}")
    if status == 200:
        print("  剪枝段:", [s["name"] for s in data["skipped_segments"]])
        print("  实际打开:", data["opened_files"])

    if denied_paths is not None:
        reporter.step("步骤 5：恢复其他班次读权限（chmod 644）")
        fs_restore(denied_paths, reporter)

        reporter.step("步骤 6：权限恢复后，直接从已发布版本查白班段")
        qs = urllib.parse.urlencode({"low": DENY_QUERY[0], "high": DENY_QUERY[1]})
        status, data = http_call(base, "GET", f"/api/query?{qs}")
        ids = {h["record_id"] for h in data.get("hits", [])} if status == 200 else set()
        ok = (status == 200 and data.get("version") == new_version
              and {"R0002", "R0005", "R0006"} <= ids)
        reporter.check("恢复后查询成功且读数来自已发布 v" + str(new_version), ok,
                       f"HTTP {status} version={data.get('version')} ids={sorted(ids)}")
        if status == 200:
            print("  实际打开文件:")
            for p in data["opened_files"]:
                print(f"    - {p}")


def verify_filesystem_layout(data_root: str, reporter: StepReporter) -> None:
    reporter.step("附：核对新版本目录的读写范围落盘形态")
    versions = os.path.join(data_root, "versions")
    entries = sorted(os.listdir(versions))
    print("  versions/:", entries)
    v2 = os.path.join(versions, "v000002")
    if os.path.isdir(v2):
        for name in sorted(os.listdir(v2)):
            p = os.path.join(v2, name)
            if os.path.islink(p):
                print(f"  v000002/{name}: symlink -> {os.readlink(p)} (real {os.path.realpath(p)})")
            else:
                st = os.stat(p)
                print(f"  v000002/{name}: regular inode={st.st_ino} size={st.st_size}")
        day_v2 = os.path.join(v2, "day.csv")
        day_v1 = os.path.join(versions, "v000001", "day.csv")
        if os.path.exists(day_v2) and os.path.exists(day_v1):
            same_inode = os.stat(day_v2).st_ino == os.stat(day_v1).st_ino
            reporter.check("v2/day.csv 与 v1/day.csv 同一 inode（硬链接沿用，未重写正文）",
                           same_inode or os.path.islink(day_v2),
                           f"v2 inode={os.stat(day_v2).st_ino} v1 inode={os.stat(day_v1).st_ino}")


def main() -> int:
    parser = argparse.ArgumentParser(description="班次范围收缩端到端权限演示")
    parser.add_argument("--client-only", action="store_true",
                        help="不启动本地服务，只对 --base-url 的运行中服务走 HTTP 流程")
    parser.add_argument("--base-url", default="http://127.0.0.1:8011")
    parser.add_argument("--port", type=int, default=8011)
    parser.add_argument("--data-root", default=None,
                        help="本地编排模式的数据根；默认新建临时目录")
    parser.add_argument("--keep", action="store_true", help="保留临时数据根（打印路径）")
    args = parser.parse_args()

    reporter = StepReporter()

    if args.client_only:
        if not wait_ready(args.base_url, timeout=10):
            print(f"服务不可用：{args.base_url}", file=sys.stderr)
            return 2
        run_http_walkthrough(args.base_url, reporter)
        print(f"\n汇总：{reporter.passes} 项通过，{len(reporter.failures)} 项失败")
        return 1 if reporter.failures else 0

    # 本地全自动编排
    data_root = args.data_root or tempfile.mkdtemp(prefix="vib-shift-demo-")
    os.makedirs(data_root, exist_ok=True)
    port = args.port or pick_free_port()
    base = f"http://127.0.0.1:{port}"
    print(f"演示数据根: {data_root}")
    print(f"启动方式（与 docker/entrypoint.sh 同款）: "
          f"gunicorn 'app:create_app()' --bind 127.0.0.1:{port}")

    proc = start_server(data_root, port)
    try:
        if not wait_ready(base):
            print("服务启动失败，日志尾部：\n" + read_server_log(proc), file=sys.stderr)
            return 2
        reporter.check("gunicorn 服务就绪", True, base)

        status, seg = http_call(base, "GET", "/api/segments")
        paths = {s["name"]: s["path"] for s in seg["segments"]} if status == 200 else {}
        denied = [paths[n] for n in DENY_SHIFTS if n in paths]
        if len(denied) != len(DENY_SHIFTS):
            reporter.check("定位待禁用的其他班次文件", False, json.dumps(paths, ensure_ascii=False))
            return 2

        fs_deny(denied, reporter)
        try:
            run_http_walkthrough(base, reporter, denied_paths=denied)
        finally:
            # 无论走查是否断言失败，都恢复权限，方便人工查看
            fs_restore(denied, reporter)

        verify_filesystem_layout(data_root, reporter)

        reporter.step("步骤 7：重启服务（同一数据根），验证成功更正持久化")
        stop_server(proc, reporter)
        proc = start_server(data_root, port)
        if not wait_ready(base):
            print("重启后服务未就绪，日志尾部：\n" + read_server_log(proc), file=sys.stderr)
            reporter.failures.append("重启后服务就绪")
        else:
            reporter.check("重启后 gunicorn 服务就绪", True)
            qs = urllib.parse.urlencode({"shift": TARGET_SHIFT})
            status, data = http_call(base, "GET", f"/api/records/{TARGET_RECORD}?{qs}")
            ok = status == 200 and data.get("record", {}).get("vibration") == NEW_VALUE
            reporter.check(f"重启后 {TARGET_RECORD} 仍为更正值 {NEW_VALUE}", ok,
                           f"HTTP {status} body={json.dumps(data, ensure_ascii=False)[:300]}")
            status, seg2 = http_call(base, "GET", "/api/segments")
            reporter.check("重启后 CURRENT 版本为 v2", status == 200 and seg2.get("version") == 2,
                           f"version={seg2.get('version')}")
    finally:
        stop_server(proc, reporter)
        if args.keep or args.data_root:
            print(f"\n数据根已保留: {data_root}")
        else:
            shutil_rmtree(data_root)

    print(f"\n{'#' * 72}\n汇总：{reporter.passes} 项检查通过，{len(reporter.failures)} 项失败")
    if reporter.failures:
        print("失败项: " + "; ".join(reporter.failures))
        return 1
    print("全部演示检查通过：其他班次不可读不阻断选中班次更正；"
          "必读段打不开有班次+路径；权限恢复与重启后均可查到。")
    return 0


def shutil_rmtree(path: str) -> None:
    import shutil
    shutil.rmtree(path, ignore_errors=True)


if __name__ == "__main__":
    raise SystemExit(main())
