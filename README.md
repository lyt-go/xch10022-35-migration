# 考古发掘资料管理系统

考古学家、发掘技师和文物修复师共同管理考古发掘探方，记录出土遗物遗存，鉴定修复后按发掘规程编制报告归档。

界面使用 Vue 3 + Vite + TypeScript，服务使用 FastAPI（Python）。
两边各自独立启动，前端 dev server 已关掉自动打开页面，启动后按终端打印的地址手工打开。

## 目录结构

```text
.
├── frontend/                 Vue 3 + Vite + TypeScript 前端
│   ├── src/views/WorkbenchView.vue|tsx  全部模块共享工作台
│   ├── src/data/modules.ts              18个业务模块配置
│   ├── src/api/              统一请求封装
│   └── vite.config.ts        dev server 配置（open: false）
├── backend/                  FastAPI（Python） 后端
│   ├── app/routers/resource.py  通用查询/导出/登记/动作接口
│   ├── app/routers/exchange.py  绘图交换清单迁移接口（/api/exchange）
│   ├── app/exchange/         版本化比例契约、清册迁移与测绘复核
│   ├── app/services/<key>.py    每个模块独立领域逻辑
│   ├── app/services/base.py     共享服务骨架
│   ├── app/store.py          内存数据仓库与示例数据
│   └── tests/                迁移领域规则与路由回归测试
├── fixtures/manifests/       外部提交清册夹具（每次提交独立目录，按不可信数据处理）
├── .gitignore
└── docker-compose.yml
```

## 启动

### 后端

```bash
cd backend
python3 -m venv .venv && .venv/bin/pip install -r requirements.txt
./run.sh
```

健康检查：`curl http://127.0.0.1:8000/api/health`

### 前端

```bash
cd frontend
npm ci
npm run dev
```

前端默认监听 `http://127.0.0.1:5173/`，dev server 不会自动打开浏览器，
需要自己访问。`/api` 由 vite 代理到后端 `http://127.0.0.1:8000`。

## 业务模块

| 模块 | 目录 | 业务对象 | 主要字段 |
| --- | --- | --- | --- |
| 遗址登记 | `site_register` | 遗址档案 | 遗址编号、遗址名称、所属年代 |
| 探方布设 | `trench_layout` | 探方档案 | 探方编号、所属遗址、边长尺寸 |
| 地层记录 | `stratum_record` | 地层档案 | 所属探方、层位编号、土层描述 |
| 遗物登记 | `artifact_register` | 遗物档案 | 遗物编号、出土地点、出土层位 |
| 遗迹记录 | `feature_record` | 遗迹档案 | 遗迹编号、所属探方、遗迹类型 |
| 摄影记录 | `photography_log` | 照片档案 | 拍摄对象、拍摄类型、拍摄角度 |
| 绘图档案 | `drawing_archive` | 绘图记录 | 绘图编号、绘图对象、绘图类型 |
| 土样采集 | `soil_sample_tag` | 土样档案 | 样品编号、取样探方、取样层位 |
| 测年鉴定 | `dating_test` | 测年记录 | 送检样品、测年方法、测年结果 |
| 文物修复 | `restoration_record` | 修复档案 | 修复对象、病害类型、修复方法 |
| 保存环境 | `conservation_env` | 环境记录 | 保存空间、温度读数、湿度读数 |
| 陶器类型学 | `ceramic_typology` | 类型记录 | 器物编号、器型类型、纹饰描述 |
| 发掘日志 | `daily_journal` | 日志档案 | 发掘日期、所属探方、工作内容 |
| 测绘记录 | `survey_mapping` | 测绘数据 | 测绘对象、测绘方法、控制点数量 |
| 田野报告 | `field_report` | 报告档案 | 报告编号、所属遗址、报告章节 |
| 学术论文 | `academic_paper` | 论文档案 | 论文标题、研究遗址、作者团队 |
| 合作团队 | `cooperation_team` | 团队档案 | 团队名称、所属机构、参与人员 |
| 公众传播 | `public_outreach` | 传播资料 | 资料名称、传播主题、目标受众 |

## 约定

- 全部模块共享`frontend/src/views/WorkbenchView.vue|tsx`和一套资源路由。
- 各模块的校验和状态流转位于对应的服务文件中。
- 列表接口统一返回 `{ items, total, page, size }`，动作接口统一返回 `{ ok, message }`。
- 状态流转只允许在 `app/services` 里改，路由层不做业务判断。

## 绘图交换清单迁移（`app/exchange`）

绘图档案的历史 CSV 只有中文列名和比例文本，无法识别比例单位与版本。
迁移上下文在不改动历史口径的前提下，引入版本化比例契约，支撑测绘复用。

### 比例契约 `SCALE-1.0`

| 字段 | 含义 |
| --- | --- |
| `original_scale_text` | 清册原始比例文本，含空白，迁移全程逐字保留、永不改写 |
| `scale_text` | 归一化后的比例文本（如 `1:20`，兼容全角字符） |
| `numeric_scale` | 无量纲数字比例（1:N 即 1/N），不合法或缺失则为 `null` |
| `ratio_unit` | 比例单位，统一登记为 `ratio:1` |
| `scale_source` | 比例来源（旧清册、新清册比例栏或补交证明材料） |
| `status` | `已证实` / `待补证`（原比例空白）/ `不可换算`（文本无法解析） |

红线：空白与不可解析比例绝不猜测、绝不自动套用 1:20；补交证明只增补
证据，不覆盖历史原文；无法换算的旧档 `converted_from_legacy=false`，
不能被当成已换算成果受理。

### 清册版本

- 旧清册 `LEGACY-V1`：表头 `原编号,图件名称,原比例`，无契约版本信息；
- 新清册 `EXCHANGE-V2`：新增 `比例契约版本,比例来源,数字比例,清册版本`，
  数字比例必须与文本比例一致，否则整份清册拒收；
- 同一文件按 SHA-256 去重，重复提交整份幂等；同内容不同字节再次提交时，
  只允许重逢已有版本，任何改写历史原编号/原比例的尝试都会整份拒收。

### 测绘复核状态机

`待补证 → 可受理 → 已受理 → 已归档`，复核单按
`(原编号, 清册版本)` 唯一，同档同版只允许一个实际测绘成果引用。
归档前逐项核验：所用版本、比例来源、待补项、已受理成果。
全部状态落在独立 SQLite（`EXCHANGE_DB`，默认 `runtime/exchange.sqlite3`），
与通用模块库 `app.store` 隔离；CLI 可在不同进程续办依据完整的独立图。

### 接口与命令行

HTTP 前缀 `/api/exchange`：`manifests/import`、`archives`、`survey/claims`、
`scale-proofs`、`survey/results`、`survey/archive`、`pending-items`、
`accepted-results`、`scale-review`、`counts`、`export/legacy`。
静态前缀路由先于通用 `/api/{module}/...` 注册，避免被参数路由抢占。

```bash
# 隔离模式运行（外部清册路径作为参数传入，解释器不进入清册目录）
python -I backend/app/exchange/cli.py --db runtime/ex.sqlite3 import /data/legacy.csv
python -I backend/app/exchange/cli.py --db runtime/ex.sqlite3 claim J5 LEGACY-V1
python -I backend/app/exchange/cli.py --db runtime/ex.sqlite3 proof J7 LEGACY-V1 1:50 证明材料 --numeric-scale 0.02
python -I backend/app/exchange/cli.py --db runtime/ex.sqlite3 export-legacy --manifest-version LEGACY-V1
```

### 测试

```bash
cd backend && .venv/bin/python -I -m unittest discover -s tests -v
```

覆盖比例解析与冲突、新旧清册识别、历史不可变、重复导入幂等、篡改拒收、
同档同版引用唯一、待补证与补证、归档四项核验、跨进程续办和路由回归。

