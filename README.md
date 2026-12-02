# 风机振动记录复核（Flask + 本地分段 CSV）

楼宇运维场景：风机振动记录按班次存为本地 CSV 分段文件，网页支持按振动值区间
筛查需复核记录，并按记录号更正读数。

> **本轮改造（班次范围收缩）**：更正的读/写范围从“每次重读并另存全部班次
> CSV”收缩为“值班员先选一个班次，查原值与提交更正都只访问该班次 CSV”。
> 其他班次即使暂时没有读权限，选中班次的更正仍可提交；新版本只为选中班次
> 写新正文，其他班次以硬链接（失败回退相对符号链接）沿用已发布文件。

## 功能对照

| 需求 | 实现 |
| --- | --- |
| Flask 读取按班次分段的本地 CSV | `data/versions/vXXXXXX/` 下每个班次一个 CSV（白班/晚班/夜班），启动时自动播种内置样例 |
| 网页先选班次，再按记录号查看原值、提交更正 | 更正卡第 1 步为班次下拉（来自 `/api/segments` 的 manifest，不打开 CSV），第 2 步输入记录号；查值请求 `GET /api/records/<id>?shift=<班次>`、提交 `POST /api/correct` body 带 `shift`，两步后端都只读选中班次 CSV |
| 其他班次暂时无读权限时仍可更正选中班次 | `correct(..., shift=...)` 只解析/读取目标段；发布新版时其他段只做 `os.link`（或相对 `symlink`）沿用基线文件，**不读、不复制、不重写**其正文 |
| 新版只为选中班次写新正文，其他班次沿用已有文件 | 新版目录中仅 `<选中班次>.csv` 是新写正文（manifest 段标记 `storage:"written"`）；其余段目录项为指向基线文件的硬链接/符号链接（`storage:"reused"` + `reuse`/`reused_from_version` 溯源），旧版本目录逐字节不动 |
| 区间查询仍按段范围剪枝 | 查询先读当前快照 manifest 的 min/max，不相交段根本不打开；响应返回 `skipped_segments` 与 `opened_files` 绝对路径 |
| 必读段打不开时报出班次和实际文件路径 | 打开相交段失败抛 `SegmentReadError(shift, path)`，消息含班次名、打开路径与 `realpath`；HTTP 400 `kind:"segment_unreadable"`，JSON 带 `shift/path/real_path`，网页红色提示原样展示 |
| 权限恢复后直接从已发布版本查到该段 | 链接与基线文件同一 inode（硬链接）或指向它（符号链接）；`chmod` 恢复后，当前已发布版本的查询立即读到该段，无需迁移/重发 |
| 更正写盘期间查询照常完成，读数和段范围来自同一版 | 查询不持写锁、入口固定一次 `Snapshot`；更正持锁写临时目录→原子 rename 版本目录→原子换 `CURRENT`→切换内存快照；查询要么看旧版要么看新版 |
| 选中班次文件读/写失败时继续用旧版 | 任何异常都清理临时目录、不换 `CURRENT`、不更新内存快照；新增专项测试覆盖选中段 `chmod 000` 后更正失败且版本停留 v1 |
| 兼容已有数据卷和原接口 | 不带 `shift` 的 `get_record(id)` / `correct(id, value)` 与原 HTTP 请求保持原语义（全局定位），发布仍只重写命中段；v000001~v000003 这类无 `storage` 字段的旧 manifest 与普通 CSV 直接加载，无需迁移；命名卷 `vibration-data` 不变 |
| 重启后仍能查到成功更正的读数 | 更正结果落盘在新版本目录 + manifest + `CURRENT`；重启新建 `SnapshotStore` 重新加载，专项测试与真实 gunicorn 重启演示均验证 |
| Docker Compose 启动 | `docker compose up --build`，数据持久化在命名卷 `vibration-data`；另附 `docker-compose.perm-demo.yml` 以非 root 运行，使容器内 `chmod 000` 能真实模拟无读权限 |

## 架构与关键设计

### 快照式版本存储 + 按班次范围（`app/store.py`）

```
data/
├── CURRENT                  # 纯文本，当前版本号；os.replace 原子切换
└── versions/
    ├── v000001/
    │   ├── manifest.json    # 该版本每段 filename/min_value/max_value/record_count
    │   ├── day.csv          # 白班
    │   ├── evening.csv      # 晚班
    │   └── night.csv        # 夜班
    ├── v000002/             # 例如只更正了夜班
    │   ├── manifest.json    # scope.shift=夜班；night 段 storage=written
    │   ├── night.csv        # ★ 唯一新写正文（R0012 9.1→9.3，范围重算 5.9~9.3）
    │   ├── day.csv      ──硬链接──▶ v000001/day.csv      # 其他班次沿用已有文件
    │   └── evening.csv  ─硬链接──▶ v000001/evening.csv
    └── .v000002.tmp-xxxx/   # 更正半成品；失败即整体删除，绝不发布
```

- **范围收敛**：`SnapshotStore.correct(record_id, new_value, simulate_failure=False, shift=None)`。
  带 `shift` 时用 `_resolve_shift` 按班次名/文件名定位唯一 `Segment`，只调用一次
  `_read_segment_rows(target_seg)`；写盘循环中只有目标段走 `open(out_path,"w")` 重写并
  重算 min/max/count，其余段调用 `_reuse_existing_file`（先 `os.link`，`OSError` 时
  回退为 `os.symlink(relpath)`）。不带 `shift` 为旧接口兼容路径：遍历各段全局定位，
  命中后发布逻辑同样只重写命中段。
- **错误可定位**：`_read_segment_rows` 把 `OSError` 包装为 `SegmentReadError`，
  携带 `shift`、`path`（实际 `open` 的路径）与 `real_path`（符号链接解析后的真实
  文件）。查询在剪枝后对每个相交段读取，第一个打不开的必读段即中止并报错。
- **查询一致性**：`query()` 开始固定 `snap = self._snapshot`；剪枝范围与 CSV 路径
  同属一个已发布版本目录（未改写段是该目录下指向基线文件的链接，内容就是基线已发布
  正文）。并发测试会独立按 `r.version` 重新加载快照并逐文件复核命中集合。
- **并发**：单进程多线程（gunicorn 1 worker × 8 线程）。查询无锁；更正由一把
  `threading.Lock` 串行化；新快照引用赋值受 GIL 保护，查询线程看不到半成品。
- **失败保留旧版**：所有写入先在 `versions/` 下的临时目录完成；模拟失败/校验失败/
  段不可读/IO 异常时 `shutil.rmtree(tmp_dir)`，`CURRENT` 与旧版本目录完全不动。

### HTTP 接口

| 方法 路径 | 说明 |
| --- | --- |
| `GET /` | 复核页面（区间查询、先选班次再更正、段范围总览） |
| `GET /favicon.ico` | 204（无图标资源，避免 404 噪声） |
| `GET /api/segments` | 当前版本各段及其 min/max/path（只读 manifest） |
| `GET /api/query?low=4&high=6` | 区间查询；返回 hits / opened_files / skipped_segments / considered_segments / version；必读段打不开时 400 `kind=segment_unreadable` |
| `GET /api/records/<id>?shift=夜班` | 按记录号读取当前值；**带 shift 时只读该班次 CSV**；不属于该班次返回 404，班次不存在 400 `unknown_shift`，段不可读 400 `segment_unreadable` |
| `POST /api/correct` | body `{record_id, new_value, shift?, simulate_failure?}`；成功 200（含 `version/old_value/new_value/shift/written_files/reused_files`），模拟失败 500，记录不存在 404，读数非法 400，未知班次/段不可读 400 |

> 旧客户端不带 `shift` 仍可使用 `/api/records/<id>` 与 `/api/correct`，语义与
> 改造前一致（全局查找）；新网页始终带 `shift`。

### 内置样例数据（`app/sample_data.py`）

3 个班次段、12 条记录（R0001–R0012），振动值 2.4–9.1 mm/s，记录号全局唯一。
首次启动且数据目录无 `CURRENT` 时自动写入 v1；挂载卷已有数据时不覆盖。
本仓库 `data/` 另含基线自测留下的 v1–v3（`CURRENT=3`，其中 R0003→5.8、R0007→2.0），
新代码可直接加载（已用副本验证，见下）。

## 运行方式

### Docker Compose（交付方式）

```bash
docker compose up --build
# 浏览器打开 http://localhost:8000
```

数据保存在命名卷 `vibration-data`；`docker compose down -v` 可清空并恢复样例。

#### 网页演示“其他班次不可读时的更正”（容器内真实权限）

默认容器以 root 运行，root 绕过 `chmod` 权限位；因此权限演示使用非 root 覆盖文件
与独立项目名（全新卷，不碰既有 `vibration-data` 卷）：

```bash
# 一键编排：构建启动（uid 1000）→ chmod 000 白班/晚班 → 打印网页操作步骤
scripts/demo_permission.sh docker-up
# 浏览器 http://localhost:8000 按脚本头部 7 步操作（选夜班/R0012/9.3/查 3~5 看报错/查 7.5~10）
scripts/demo_permission.sh docker-check     # 可选：跑 HTTP 自动走查（会完成一次更正）
scripts/demo_permission.sh docker-restore # 恢复白班/晚班读权限后再查 3~5
scripts/demo_permission.sh docker-down      # 停止并删除 vibperm 演示卷
```

手工等价命令：

```bash
docker compose -p vibperm -f docker-compose.yml -f docker-compose.perm-demo.yml up --build -d
docker compose -p vibperm exec -T vibration-review \
  chmod 000 /data/versions/v000001/day.csv /data/versions/v000001/evening.csv
```

### 本地直接运行（无 Docker 时）

```bash
pip install -r requirements.txt
python run_server.py            # 或：gunicorn 'app:create_app()' --bind 0.0.0.0:8000
```

本沙箱无 Docker 守护进程且系统 Python 无 pip，实测时把 Flask/gunicorn/PyYAML
安装到了项目本地 `.pylibs/`（已被 `.gitignore` 忽略），并用**与容器 entrypoint
完全相同的 `gunicorn 'app:create_app()'` 工厂命令**起真实进程完成验证。

### 权限场景端到端自测脚本

```bash
python3 scripts/demo_permission.py            # 本地全自动：临时数据根+真实 gunicorn+chmod+重启
python3 scripts/demo_permission.py --keep     # 保留数据根
python3 scripts/demo_permission.py --client-only --base-url http://localhost:8000  # 对已运行服务走 HTTP 流程
python3 scripts/demo.py --auto --shift 白班 --record R0003 --value 5.8             # 原有演示脚本（已支持 --shift）
```

### 单元/集成测试

```bash
python3 -I run_tests.py    # 隔离模式；自动发现 tests/ 下全部用例（含新增 test_shift_scope.py）
# 标准环境等价：PYTHONPATH=. python -m unittest discover -s tests -v
```

## 本轮实测结果（本环境真实执行）

环境：Debian 12 容器、uid 1001（非 root，`chmod 000` 真实产生 EACCES）、
Python 3.11.2、Flask 3.1.3、gunicorn 27.0.1（装在 `.pylibs`）、Node 22 +
Playwright 1.55 + Chromium 140（系统库与中文字体解压在 `/tmp`，仅用于截图）。

1. **自动化测试 27 项全部通过**（`python3 -I run_tests.py`，日志
   `/tmp/final-tests.log`）：原 14 项基线测试（播种/剪枝/跨入跨出/旧版不可变/
   模拟失败/404/400/并发一致性/HTTP）全部保持绿色；新增 `tests/test_shift_scope.py`
   13 项，含：
   - 带 `shift` 查值只返回该段记录、错班查不到、未知班次 `UnknownShift`；
   - **读写范围间谍**：`mock` 包装 `_read_csv` 证明更正只打开基线 `v000001/night.csv`
     一次；包装 `builtins.open` 证明唯一 `.csv` 写是临时目录里的 `night.csv`，
     另两个班次无任何写；
   - **真实 chmod 000 白班+晚班**后，夜班 R0012 9.1→9.3 更正成功发布 v2；
     v2 的 day/evening 与 v1 同一 inode（硬链接），内容不变，夜班范围重算
     (5.9, 9.3)，`[7.5,10]` 只开 night.csv 命中 R0011/R0012；
   - **必读段打不开**：`query(3,5)` 抛 `SegmentReadError`，`shift=="白班"`、
     路径以 `day.csv` 结尾且消息含班次与路径；HTTP 同款返回 400
     `kind=segment_unreadable`；
   - **权限恢复**后 `query(3,5)` 从已发布 v2 命中 R0002/R0003/R0005/R0006；
   - **选中班次自身不可读**时更正抛错、`CURRENT` 仍为 1、versions 下无半成品；
   - **重启**（新建 `SnapshotStore` 与第二个 Flask app）后 R0012=9.3 仍可查；
   - HTTP 链路（含 chmod 场景 + 重启 client）与页面/静态资源含班次选择器。
   （chmod 用例在 `geteuid()==0` 时自动 skip——root 会绕过权限位。）
2. **真实 gunicorn 端到端脚本 15/15 检查通过**（`scripts/demo_permission.py`，
   完整文字实录见 `docs/demo-permission-transcript.txt`）：脚本自起
   `gunicorn 'app:create_app()'`、真实 chmod、网页同款 HTTP 两步、报错断言、
   剪枝查询、恢复、inode 核对、杀进程重启后持久化。
3. **真实浏览器网页演示**（Playwright 驱动 Chromium，截图在
   `docs/screenshots/`）：
   - `01-page-loaded.png`：页面加载，班次下拉含三个段及范围；
   - `02-night-lookup-others-denied.png`：白班/晚班 `chmod 000` 后选「夜班」
     查 R0012 → v1 原值 9.1，预览显示只读 `v000001/night.csv`；
   - `03-correction-published-v2.png` / `04-query-denied-day-reports-shift-path.png`：
     提交 9.3 发布 v2，成功提示“新写正文仅 night.csv；白班→hardlink、晚班→hardlink”；
     查 `[3,5]` 页面红条报出
     `必读班次段「白班」的 CSV 无法打开：…/v000002/day.csv；PermissionError: [Errno 13]…`；
   - `05-night-query-corrected-value.png`：查 `[7.5,10]` 命中 R0011=8.3、
     R0012=9.3，白/晚剪枝，实际仅打开 `v000002/night.csv`；
   - `06-permission-restored-query-from-v2.png`：恢复权限后查 `[3,5]` 返回
     白班 R0002/R0003 与晚班 R0005/R0006，打开 `v000002/day.csv`、
     `v000002/evening.csv`；
   - `07-after-restart-persisted-value.png`：重启 gunicorn（同一数据根）后
     页面显示版本 2，选夜班查 R0012 仍为 **9.3**，文件 `v000002/night.csv`。
   - 浏览器控制台仅有预期的 400（段不可读用例）与最初的 favicon 404（已加
     `/favicon.ico` 204 路由消除）。
4. **既有数据卷兼容**：把仓库自带 `data/`（CURRENT=3，含 v1–v3 历史更正）
   复制到临时目录，新代码直接加载到 v3（R0003=5.8、R0007=2.0 均在）；对夜班
   R0012 做 9.1→9.7 更正生成 v4（只写 night.csv，白/晚硬链接到 v3 同 inode），
   重启后 v4/R0012=9.7，`v000003/night.csv` 中 R0012 仍为 9.1（旧版不可变）。
5. **工程校验**：全部 Python 文件 `py_compile` 通过；`node --check static/app.js`
   通过；两份 compose YAML 经 PyYAML 解析通过且覆盖文件正确设置 `user:"1000:1000"`；
   `scripts/demo.py --auto --shift 白班` 对运行中的 gunicorn 走查成功（发布 v3，
   只写 day.csv，其余段 hardlink 沿用）。

## 未完成项 / 已知限制

1. **本沙箱没有 Docker CLI/守护进程，也无 root/CAP_SYS_ADMIN**，因此未能实际执行
   `docker compose build/up`；Compose/Dockerfile/entrypoint 未改动启动方式，且已用
   容器内同款 gunicorn 工厂命令 + 真实权限场景 + 真实浏览器完成等价验证。
   在有 Docker 的机器上请按上文 `scripts/demo_permission.sh docker-up` 做一次
   冒烟；非 root 覆盖与镜像 `/data` 属主(1000) 是为容器内真实 chmod 演示新增，
   默认 compose 仍以 root 运行以兼容既有 root 属主命名卷。
2. **单 worker 部署**：版本指针与写锁是进程内状态，Compose 固定 1 worker +
   多线程；多副本/多机需要文件锁或共享存储，当前未实现。
3. 复用机制优先硬链接（要求版本目录与基线在同一文件系统——`versions/` 内天然
   满足），无权限建硬链接时回退相对符号链接；若两种链接都被环境禁止，更正会
   失败并保留旧版（不会退化为复制全部 CSV）。
4. 更正仅支持振动值字段，不支持新增/删除记录；CSV 解析依赖标准库 `csv`，
   未对缺列、重复记录号等异常格式做专门导入校验。
5. 无鉴权与审计 UI；更正历史可在各版本 `manifest.json` 的 `correction`/`scope`
   字段追溯，但没有页面化历史回滚入口。
6. 浏览器自动化截图所用 Playwright/Chromium 与解压系统库仅装在 `/tmp`（未写入
   项目依赖）；仓库内提供的是可复现的 `scripts/demo_permission.py`（仅标准库，
   自动起 gunicorn 验证）与 Docker 编排脚本，网页截图为本次实测产物。
