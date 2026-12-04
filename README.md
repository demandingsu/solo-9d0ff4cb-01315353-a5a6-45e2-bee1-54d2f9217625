# 绣片返工页（Flask + SQLite）

绣片上有几段线用错了色。页面用来录入每段线的**编号、原色、直接压住的线**，标出错线与要换的颜色，并按压线层次给出**拆线 / 补线**步骤。师傅可以按实物选择“当下可做且不会妨碍后续返工”的步骤，也可以补记误拆的露面好线；网页随实物推进更新余下步骤，进度写进 SQLite，刷新或重启容器后可接着做。

## 启动

```bash
docker compose up --build
# 打开 http://localhost:5000
```

数据卷 `rework-data` 保存 `/data/rework.db`，`docker compose down` 不会丢进度；`down -v` 才会清空。

本地不装 Docker 时：

```bash
python3 -m venv .venv
. .venv/bin/activate
pip install -r requirements.txt
REWORK_DB=./data/rework.db flask --app wsgi run   # 或 gunicorn -w1 --threads 4 wsgi:app
```

## 录入格式

每行一段线，`|` 分隔四个字段：

```
编号 | 原色 | 直接压住的线 | 换色（仅错线填）
```

- “直接压住的线”只写**紧邻下层**（可写多段，空格或逗号分隔）；上层关系由这些边推出。
- 第四栏填写颜色即表示该段是**错线**，返工后按此色补回；好线留空。
- 以 `#` 开头的行忽略。示例数据：

```
A | 朱红 | D | 靛蓝
B | 明黄 | |
C | 草绿 | D | 玫红
D | 月白 | E |
E | 墨黑 | F | 靛蓝
F | 杏黄 | |
G | 绛紫 | A C |
```

这段示例里 A、C 同时被 G 压住，E 被好线 D 挡住：页面会先让拆 G（一次）和 D，再拆 A、C、E；补回时则从 F/E 往上，A、C 归位后才允许补 G。

## 规则如何落地

| 要求 | 实现 |
| --- | --- |
| 标出错线和要换的颜色 | 第四栏非空即错线；层次图和台账用红色标出原色 → 新色 |
| 好线只拆挡住返工的 | 只有“传递意义上压住某段未返工错线”的好线才进入拆线清单 |
| 每段最多拆一次 | `unstitch_count` 只在 `present → 拆下` 时 +1，拆第二次直接拒绝；补回不再增加 |
| 上层还在就不能拆补下层 | 拆线要求“所有传递上层都不在位”；补线同样要求上层不在位 |
| 补回前确认原下层线已在位 | 补线要求所有传递下层都在位，且其中没有未返工的错线 |
| 可选当下可做且不妨碍后续的步骤 | 步骤列表按拓扑排序，能做的给按钮，不能做的置灰并写明“先拆哪段 / 哪段未补回” |
| 补记误拆的露面好线 | “补记误拆”登记当前露面、未拆过、不挡返工的好线（挡路好线属于必要拆线，不允许记作误拆），补回时按原色 |
| 网页按实物更新余下步骤 | 每次 POST 都在一个 `BEGIN IMMEDIATE` 事务里重算分析并写入 SQLite，页面重载即反映新状态 |
| 刷新后可接着做 | Flask 不持有状态，全部进度在 `segments` / `covers` / `events` 表 |
| 误记一笔可更正、连带核对 | 操作记录可选拆线/补线/误拆补记发起更正；按原顺序重放事件流判定后续记录是否仍成立，作废名单带指纹；确认时重读最新记录，名单变化只刷新名单不动账，相同才在事务内标作废并重建线段账面；原记录留查，旧库自动迁移 |

排序细节：拆线清单按“上层优先”拓扑序（同一段上层只出现一次，所以共用上层只拆一次）；补线清单按“下层优先”逆拓扑序。

## 误记更正（选错记录 → 核对 → 作废重建）

师傅误按了拆补按钮、实物还没动时，不必在账上硬凑：页面底部“操作记录”里，每一笔属于**当前绣片**且未作废的`拆线 / 补线 / 误拆补记`后面都有“更正此笔”。

流程与并发约定：

1. **选一笔**：点“更正此笔”进入核对页（`GET /corrections/<事件id>`）。若该记录属于重新录入前的旧片（已换片）、或已在先前更正单中作废，红条提示原因并退回首页 `#history`。
2. **先列名单**：核对页按时间原顺序列出从所选记录开始的每一笔后续记录，并给出逐笔判定——
   - `选定作废`：师傅选的这笔，一定作废；
   - `失去前提 · 本次一并作废`：把选定笔从事件流中剔除后，按同一套拆补规则重放，该笔已不成立（例如误记了上层 G 的拆线，后来沿“G 已拆”前提登记的 A 拆线会因“G 还压着 A”而不成立），原因直接显示；
   - `仍成立 · 登记照留`：重放仍通过校验的登记（例如核对期间在另一页补记并补回的露面好线 B），不进作废名单；
   - `此前已作废 · 不计入进度`：早先更正已标的记录直接跳过；
   - `更正 / 录入记录`：台账性记录，不改线段账面。
   页面同时给出更正后账面预览：进度统计、以及每条线段“是否在位 / 拆线次数 / 当前颜色 / 拆下原因”的前→后对照。
3. **核对期间不锁页**：预览是纯只读计算，不持事务锁；别的标签页仍可正常 `POST /unstitch`、`/restore`、`/record-accidental`。
4. **确认时按最新记录核对**：确认表单带作废名单指纹。服务端在一个 `BEGIN IMMEDIATE` 事务里重读最新事件、重算名单并比对指纹：
   - **名单变了**（核对期间新添了会失去前提的记录，或有记录被别的更正作废）：不写任何账目，闪提示后重新打开核对页显示新名单与新指纹；
   - **名单相同**：落账。核对期间新添且仍成立的登记因不在作废名单中，会被重放自然保留。
5. **落账方式**：原 `events` 行**不删除**，置 `voided=1`、`voided_at`、`correction_id`，并新增一条 `action='correct'` 的更正事件与一行 `corrections` 更正单（保存指纹与作废 id 名单）；随后用“当前线片定义 + 剔除作废记录后的事件重放”结果整体回写 `segments` 的 `present / unstitch_count / reworked / current_color / removed_reason`，所以线段是否在位、当前颜色、拆线次数、余下步骤一次同步。写入中途失败则事务回滚，原账不变（路由对 `sqlite3.Error` 也返回“原账已保留”提示）。
6. **旧库可更正**：`init_db` 会给旧版 `events` 表自动补 `mode / voided / voided_at / correction_id` 列、建 `corrections` 表，并按明细前缀回填 `mode`（`误拆：…` → `accidental`，其余拆线 → `planned`，补线 → `restore`）；数据卷里已有的本片记录升级后即可更正。

更正入口只对当前片开放：以最近一条 `import` 事件为“换片分界”，分界之前的记录视为旧片记录。

## 校验与拒绝

- 导入时检查：编号重复、指向未录入的线、压住自己、压线成环、错线没填换色、填写换色却没标错线。
- 每次操作都在数据库事务里重新校验；非法操作不落库，页面用红条提示原因。
- 每次成功操作写一条 `events` 记录，页面底部可回溯。

## 测试

```bash
python3 -m unittest discover -s tests -v   # 31 项单元 / 路由测试（原 14 + 更正 17）
python3 tests/manual_check.py              # 交付核对用的 HTTP 走查，末尾打印 ALL CHECKS PASSED
python3 tests/correction_check.py [URL]    # 更正功能的真实 HTTP 两页交错走查（默认 http://127.0.0.1:5050）
```

覆盖：拓扑排序、共用上层只拆一次、上下层顺序保护、错线换色持久化、误拆补记与按原色补回、刷新后进度保留、导入替换清零、非法操作提示；以及更正专项——误记上层拆线后账面复原、连带不成立记录作废、核对期间交错登记且仍成立者照留、旧指纹名单变化不落账、新名单确认落账、重复更正/换片拒绝、补线与误拆记录作为目标的级联、写入失败回滚、旧版数据库迁移后可更正、路由核对页与确认流程。

更正走查脚本用两个独立 cookie 罐模拟两个网页标签页，对真实 gunicorn（与 Dockerfile 相同的 `--workers 1 --threads 4 wsgi:app` 启动方式）发 HTTP 请求，逐步断言并打印核对名单。本地复现：

```bash
REWORK_DB=/tmp/corr-live/rework.db \
  gunicorn --bind 127.0.0.1:5050 --workers 1 --threads 4 wsgi:app
python3 tests/correction_check.py http://127.0.0.1:5050
# 末尾打印 CORRECTION CHECKS PASSED
```

## 交付核对

**实现**：`app/rework.py` 负责压线图（直接压住 → 传递上下层、拓扑排序、环检测）、“该拆 / 该补 / 现在能不能做”，以及供实时操作和更正重放共用的纯转移函数 `unstitch_segment()` / `restore_segment()`；`app/database.py` 用 SQLite 存 `segments`、`covers`、`events`、`corrections`，每次操作在 `BEGIN IMMEDIATE` 事务里重读、校验、落库，并含旧库自动迁移（events 增 `mode/voided/voided_at/correction_id` 列、建 `corrections` 表、回填 mode）；`app/correction.py` 是更正核心：只读生成核对计划（按原顺序重放事件流、逐笔判定 target/invalid/valid/voided/meta、作废名单指纹、前后账面 diff）与确认落账（事务内重读比对指纹 → 写作废标记 + 更正单 + correct 事件 → 按重放结果整体回写线段账面，失败回滚）；`app/__init__.py` 是 Flask 路由（`/`、`/unstitch`、`/record-accidental`、`/restore`、`/import`、`GET /corrections/<id>`、`POST /corrections/<id>/confirm`、`/healthz`）；`app/templates/correction.html` 是核对名单与账面预览页，`index.html` 操作记录每笔可更正记录带“更正此笔”、作废记录带“已作废·更正单 #n”标记。新增 `.dockerignore`（排除 `__pycache__`、本地 db、虚拟环境等）。Dockerfile 以非 root 用户跑 gunicorn，Compose 挂 `rework-data` 数据卷；本次改动不新增依赖（仅标准库 `hashlib/json`），`requirements.txt` 与 Dockerfile 无需改。

**实测结果**（本机 Python 3.11.2 + 按 `requirements.txt` 新装 Flask 3.1.3 / gunicorn 27.0.1；`unittest`、WSGI 测试客户端与真实 gunicorn HTTP 均跑过）：

- `python3 -m unittest discover -s tests`：**31 项全部通过**（原 14 项无回归；`tests/test_correction.py` 新增 17 项，覆盖误记上层拆线复原、连带级联、交错登记保留、指纹变化不落账、重复更正/换片拒绝、补线与误拆目标级联、写失败回滚、旧 schema 迁移后可更正、路由全流程）。
- `python3 tests/manual_check.py`：旧有 12 步走查仍打印 `ALL CHECKS PASSED`（共用上层全流程、误拆 B 按原色补回等）。
- **网页试一次“误记上层拆线 + 两页交错登记”**：用与 Dockerfile 相同的命令 `gunicorn --bind 127.0.0.1:5050 --workers 1 --threads 4 wsgi:app` 起真实服务（`REWORK_DB=/tmp/corr-live/rework.db`，首次启动自动播种示例片），`python3 tests/correction_check.py http://127.0.0.1:5050` 全程 **26 项断言 PASS、末尾 `CORRECTION CHECKS PASSED`**。脚本用两个独立 cookie 罐模拟页面 A/B，实际顺序与结果：
  1. 初始页 `余下步骤 5（拆 5 / 补 0）`，只有“拆 G”可点（G 是压住错线 A、C 的共用上层好线）；
  2. 页面 A 误按“拆 G” → 事件 `#1 拆线 G：绛紫`，账面 G 拆下、`unstitch_count=1`，页面变为 `5（拆 4 / 补 1）`；
  3. 打开 `#1` 更正核对页：名单仅 `#1 target G → 选定作废`，带指纹；
  4. 页面 B（核对期间）交错登记：`补记误拆 B`（`#2`）、沿误记前提 `拆 A`（`#3`，此时真实服务账面上 G 已拆所以合法）、`补回 B（明黄）`（`#4`）；
  5. 页面 A 用旧指纹确认 → 服务端按最新记录重算，**名单变化、账面未动**，回显新名单：`#1 target G`、`#2 valid B（仍成立照留）`、`#3 invalid A（原因“A 上面还压着 G，先拆上层”，本次一并作废）`、`#4 valid B`；指纹 `e7c24f15… → 4b0773ef…`，并闪“名单已按最新记录重新核对；账面尚未改动”；
  6. 用新指纹再次确认 → `更正成功：记录 #1 等 2 笔已作废留查（连带 1 笔）；…余下步骤 5（拆 5 / 补 0）`；
  7. 更正后网页台账：G 行与更正前初始页**逐字一致**（`绛紫 / 绛紫 / A、C / 好线挡路待拆`，即恢复在位、拆线次数 0）；A 回到 `朱红 → 靛蓝`、`错线待拆`（在位、次数 0）；B 为 `明黄 / 明黄 / 好线已补回`（`unstitch_count=1`，交错登记的误拆+补回照留）；历史区出现 2 个 `已作废·更正单 #1` 标记和一条“更正”记录；
  8. 直接查 SQLite：`events #1/#3 voided=1, correction_id=1`；`#2/#4 voided=0`；`#5 action=correct`；`corrections` 一行保存 `fingerprint=4b0773efa4aff1746612`、`voided_event_ids=[1,3]`；`segments` 与上述一致；
  9. 更正后再发 `POST /unstitch code=C` 被规则拦住：红条 `C 上面还压着 G，先拆上层`——证明重建后的账面在操作上自洽；
  10. 再次 GET `/corrections/1` 被 302 退回 `/#history`，红条 `记录 #1（拆线 G）已在更正单 #1 中作废并留查，不能重复更正。`；换片拒绝路径由路由测试 `test_review_after_panel_switch_redirects_with_reason` 与服务层测试覆盖（导入新片后选旧事件提示“属于重新录入前的旧绣片（之后已换片）”）。
- Docker/Compose 核对：本沙箱**没有 Docker 守护进程、没有 docker CLI、当前用户非 root 且禁止 user namespace**（`unshare -Urn`  Operation not permitted），无法实际 `docker compose up --build`。已下载官方静态 Docker CLI 27.5.1（`docker info` 仅 Client、无 Server）并用 PyYAML 解析核对 `docker-compose.yml`（服务 `xiuplan-rework`、`build: .`、端口 `${REWORK_PORT:-5000}:5000`、卷 `rework-data:/data`、healthcheck 均完好；本次未改 compose/Dockerfile 的运行内容，仅新增 `.dockerignore`）。应用侧改用**与镜像完全相同的启动命令和锁定依赖版本**在本机 gunicorn 上完成了上述全部网页走查；镜像内为 `python:3.11-slim` + 同一 `requirements.txt`，且新模块位于 `COPY app ./app` 范围内、无新依赖。

**未完成项 / 已知限制**：

- 未能在本环境真正执行 `docker compose up --build`（环境无 Docker 守护进程且无 root/userns）；交付机器上应跑一次 `docker compose up --build` 并打开 http://localhost:5000 复跑 `python3 tests/correction_check.py`（或直接在网页按上文第 2–8 步点一遍）。Compose 插件静态二进制在本环境从 GitHub 下载过慢，`docker compose config` 的插件级渲染未跑完，但 compose 文件 YAML 与既有配置已逐项核对。
- 未做真实浏览器截图/像素级走查（环境无 Chromium/Playwright）；网页验证以真实 gunicorn + HTTP 请求/HTML 断言和 31 项自动化测试为准，模板在“单目标 / 混合判定名单 / 已作废退回”等状态下均由走查实际渲染解析。
- 更正核对是“按事件流重放 + 同一套规则判定”的确定性级联：系统自动把重放不成立的后续记录列入同一更正单作废；目前不提供逐笔勾选保留（保留一笔不成立记录会使账面违反压线规则）。更正单本身暂不支持再撤销（可对被误作废的记录……当前 UI 只允许选择拆线/补线/误拆记录；如需“撤销更正”可后续加一类反向更正）。
- 未实现用户登录与多人并发分册；“当前师傅”由现场约定，单库适合一个工作台。并发安全由 `BEGIN IMMEDIATE` + WAL + `busy_timeout` 保证（核对期间其他页可写，确认时以最新名单为准），但没有行级/用户级权限。
- 导入是整块替换并清零进度，没有逐段编辑 / 删除；换片后旧片记录仅可留查、不能再更正（页面会提示）。
- 层次图的横向位置只按“下层线数”示意，不是真实绣样坐标，也没有出图。

## 已知限制

- 单卷 `rework.db`，适合一个师傅 / 一块绣片的工作台；多人分册需要每卷一个库。
- 不做用户登录；“当前师傅”由现场约定。
- 不生成图片或绣样，层次图是文字方框。
- 导入会整体替换线片并清零进度（页面上会提示），没有逐段编辑。
