# 海洋牧场监测管理平台

养殖企业登记养殖区、记录水质检测与投喂数据，追踪鱼苗投放到收获的全周期。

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
│   ├── app/routers/graded_shipment.py  分级装运专用接口（放行/复核/签收/合同确认页）
│   ├── app/services/<key>.py    每个模块独立领域逻辑
│   ├── app/services/base.py     共享服务骨架
│   ├── app/services/graded_shipment.py  分级装运领域规则与 S12/Q4 场景
│   └── app/store.py          内存数据仓库与示例数据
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
| 养殖区登记 | `aquafarm` | 养殖区 | 海域编号、养殖品种、投放密度 |
| 水质检测 | `water_test` | 水质记录 | 监测点位、pH值、溶解氧 |
| 投喂记录 | `feed_log` | 投喂批次 | 饲料类型、投喂量、投喂时间 |
| 鱼苗投放 | `fry_batch` | 鱼苗批次 | 鱼苗品种、投放数量、来源苗场 |
| 收获批次 | `harvest` | 收获批次 | 收获日期、养殖区、出塘规格 |
| 设备维护 | `equip_maint` | 养殖设备 | 设备名称、安装位置、型号 |
| 疫病防治 | `disease_ctrl` | 防治记录 | 养殖区、病症描述、用药名称 |
| 环境观测 | `env_observe` | 环境数据 | 观测日期、气温、海风等级 |
| 人员排班 | `schedule` | 值班记录 | 值班日期、值班人员、负责区域 |
| 销售合同 | `sale_contract` | 销售合同 | 合同编号、收购商、品种 |
| 船只调度 | `ship_schedule` | 作业船只 | 船名、船号、作业类型 |
| 环境评估 | `env_assess` | 评估报告 | 评估日期、评估区域、评估指标 |
| 溯源链 | `trace_link` | 溯源码 | 产品批次、溯源码、养殖区 |
| 巡塘记录 | `patrol` | 巡塘日志 | 巡塘日期、巡塘区域、异常现象 |
| 饲料采购 | `feed_purchase` | 采购记录 | 采购日期、供应商、饲料类型 |
| 质量检测 | `quality` | 质检报告 | 检测日期、检测批次、检测项目 |
| 证照管理 | `certificate` | 资质证照 | 证照名称、发证机关、有效期 |
| 亲本管理 | `parent_fish` | 亲本档案 | 亲本编号、品种、来源 |
| 成本核算 | `cost_calc` | 成本科目 | 科目名称、费用类型、金额 |
| 合规检查 | `audit_check` | 检查记录 | 检查日期、检查部门、检查内容 |

## 分级装运（质量检测 × 销售合同联动）

质量检测模块新增「分级装运」能力：按收购合同的分级约定安排装运，用质检报告校验
合同分级并生成**装运放行号**，收购方凭放行号签收，降级复核只影响尚未装走的重量。

- 前端入口：左侧导航「分级装运」（`/graded_shipment`），质量检测页右上角也有入口；
  专用工作台 `frontend/src/views/GradedShipmentView.vue`。
- 后端领域逻辑：`backend/app/services/graded_shipment.py`，路由
  `backend/app/routers/graded_shipment.py`；数据存放在 `modules` 表的
  `graded_shipment` 记录集（合同分级约定、仓库批次、放行单、回执、复核、差额、配货任务），
  并在同一事务内把待办镜像同步到 `sale_contract` 的 S12/S13 合同行。
- 验收场景已内置为种子数据：合同 **S12** 约定 **600kg 一级 + 400kg 二级**；
  仓库选中批次 **Q4** 的 600kg 一级（放行号 `RF-S12-Q4-001`），其中
  **400kg 一级已凭回执 `HZ-Q4-20261205-01` 签收**（查回执仍按当时一级显示），
  剩余 **200kg 尚未装走**；备用一级批次 Q6（500kg）；另一合同 **S13** 的 Q7 批次
  300kg 一级已签收，用于跨合同占用隔离。

核心规则：

1. **放行三校验**：质检报告实际等级 × 合同该等级上限（含累计已签与在途指令）×
   批次实际等级与物理占用；二级货不能顶替一级承诺，其他合同已签收重量不能再次占用。
2. **分级独立核销**：一级、二级重量分别记账。放行/签收 400kg 一级后，
   S12 一级余额 200kg、二级余额仍为 400kg。
3. **降级复核**：对 Q4 未装走的 200kg 提交 `一级 → 二级` 复核（`RV-Q4-...`），
   不改动已签收 400kg 的历史等级；复核记录永久保留同一批次的
   「预计装运」（放行指令）与「已装运」（回执）两类事实。
4. **两种处置**：按合同既有二级额度接收 → 生成新放行号 `RF-S12-Q4-002`，
   收购方凭新号签收 200kg 二级；或退回仓库 → 生成 `RA-Q4-...` 重新配货任务，
   承办为仓库配货员，合同一级 200kg 余额仍需继续配装（可选用 Q6）。
5. **签收幂等与迟到回执**：销售合同用装运放行号签收；回执编号是幂等键，
   重复提交不再次核销。装车口回执可在回办公网后补传（`uploaded_at` 可晚于签收时间）。
   降级与签收确认同时到达时，争议 200kg 挂为「待处理差额」，不核销任何额度，
   合同确认页分开保留「原签收记录」与「待处理差额」并给出下一步承办。

主要接口（同时提供 `/api/graded-shipment/...`、`/api/shipment/...` 及
`/api/sale_contract/...`、`/api/quality/{id}/...` 别名）：

| 方法与路径 | 说明 |
| --- | --- |
| `GET /api/graded_shipment/overview` | 全量工作台快照（台账/批次/放行/复核/回执/待办） |
| `GET /api/graded_shipment/contracts/{no}/confirmation` | 合同确认页：分级台账、原签收、待处理差额、待办、下一步 |
| `GET /api/graded_shipment/batches/{no}/facts` | 同批次预计装运 vs 已装运两类事实 |
| `POST /api/graded_shipment/contracts` | 登记分级合同额度 |
| `POST /api/graded_shipment/batches` | 登记仓库批次 |
| `POST /api/graded_shipment/releases` | 质检校验并生成装运放行号 |
| `POST /api/quality/{quality_id}/graded-release` | 用指定质检报告生成放行号 |
| `POST /api/graded_shipment/reviews` | 提交降级复核（只作用于未实装重量） |
| `POST /api/graded_shipment/reviews/{no}/accept` | 按复核等级（二级）额度接收，生成新放行号 |
| `POST /api/graded_shipment/reviews/{no}/return` | 退回待重新配货，生成配货任务 |
| `POST /api/graded_shipment/receipts` | 凭放行号提交签收回执（回执号幂等） |
| `POST /api/graded_shipment/releases/{no}/sign` | 指定放行号签收 |
| `POST /api/sale_contract/sign-by-release` | 销售合同按放行号签收别名 |
| `POST /api/graded_shipment/reallocations/{task_no}/complete` | 办结重新配货任务 |
| `POST /api/graded_shipment/reset` | 恢复 S12/Q4 标准演示场景 |

场景回归测试：`backend/tests/test_graded_shipment.py`（9 个用例，含并发重复回执、
两种处置路径、跨合同隔离、别名路由与待办镜像同步）。

## 约定

- 全部模块共享`frontend/src/views/WorkbenchView.vue|tsx`和一套资源路由。
- 各模块的校验和状态流转位于对应的服务文件中。
- 列表接口统一返回 `{ items, total, page, size }`，动作接口统一返回 `{ ok, message }`。
- 状态流转只允许在 `app/services` 里改，路由层不做业务判断。
