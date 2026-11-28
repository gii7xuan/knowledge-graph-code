# knowledge-graph

本仓库提供知识图谱三元组抽取、本体候选审核，以及可追溯的 v3 三元组审核机制。v3 以 SQLite 为权威数据源，把候选版本、证据、模型投票、人工反馈、入库事件和撤回记录绑定在同一条审计链中；旧 JSON 仅保留为兼容视图或导出物。

## 安装与工作台

核心构建、抽取与审核入口不预置学科分类。领域取自本次显式配置或输入本体，未提供时使用 `default`；目录模块依据当前文档生成。可通过 `ONTOLOGY_DOMAIN`、`ONTOLOGY_NAME` 和可选 `ONTOLOGY_MODULE_RULES` 设置本轮元数据与分组提示，详见[跨领域运行说明](docs/domain_agnostic.md)。输入文档须明确指定，不再默认选择历史教材。

需要 Python 3.10+。在项目根目录安装依赖：

```powershell
cd D:\knowledge-huopao
py -3 -m venv .venv
.\.venv\Scripts\Activate.ps1
python -m pip install --upgrade pip
pip install openai langchain-text-splitters tqdm pydantic neo4j scikit-learn joblib
```

首次运行还需构建 Vue 前端（需要 Node.js 和 npm）：

```powershell
cd frontend\workbench
npm install
npm run build
cd ..\..
```

启动统一工作台并打开 `http://127.0.0.1:8770`：

```powershell
python workbench_app.py
```

工作台包含三元组抽取/审核和本体抽取/审核。修改 Vue 源码时可在 `frontend/workbench` 运行 `npm run dev`；正式访问 8770 端口前需要重新运行 `npm run build`。

独立服务入口：

```powershell
python review_triplets_app.py       # 三元组审核，默认 8765
python ontology_build_app.py        # 本体审核，默认 8766
```

## v3 审核配置与模式

复制配置模板后按实际环境修改：

```powershell
Copy-Item config\review_agent.example.json config\review_agent.json
$env:KG_REVIEW_CONFIG="config/review_agent.json"
python -m review_agent.cli init-db
```

模板中的四个 validator 是固定委员会槽位。真实模型必须分别配置模型名、模型家族、API key 和 OpenAI-compatible base URL，例如：

```powershell
$env:KG_JUDGE_A_MODEL="实际模型名"
$env:KG_JUDGE_A_FAMILY="实际模型家族"
$env:KG_JUDGE_A_API_KEY="实际 key"
$env:KG_JUDGE_A_BASE_URL="https://example.test/v1"
```

其余 B/C/D 槽位使用对应的 `KG_JUDGE_B_*`、`KG_JUDGE_C_*`、`KG_JUDGE_D_*`。服务状态接口只返回是否就绪和模型标识，不返回凭证。

当前 HTTP 服务是本地单用户模式，审核人固定取配置中的 `local_operator`；前端提交的自由文本不会被当作已鉴权身份。

模式含义：

- `legacy`：仅用于复现旧机制；旧评分和旧状态不能获得 v3 入库资格。
- `assist_only`：模型不足完整委员会时只提供辅助信息，最终由人工决定。
- `shadow`：完整记录新机制建议，但语义接纳仍交给人工；这是默认模式。
- `active`：只有委员会、已验证校准器和冻结策略都就绪时才允许创建主动审核任务，否则返回 503。
- `offline_demo`：仅使用 Mock 客户端和隔离数据库，不访问外部模型。

冷启动严格 fail closed：未训练的校准器返回 `calibrated_probability=null`，默认策略关闭自动接纳，设置 `mode=active` 本身不会绕过证据、共识、校准和策略检查。

当前模板明确使用 `planner.strategy=deterministic`，实现的是有轮次、工具预算和停止条件的 bounded state machine；审计记录会保存该实验标识，不把确定性编排冒充为 LLM 自主规划器。

## 抽取、审核和导出

三元组抽取使用模块入口。命令行参数优先于配置，配置优先于兼容环境变量：

```powershell
python -m extract_triplets.extrct `
  --config config/review_agent.json `
  --review-mode shadow `
  --input mdfiles\your_document.md `
  --output-stem your_document
```

兼容变量包括 `TRIPLET_MARKDOWN_FILE`、`TRIPLET_OUTPUT_JSON`、`TRIPLET_REJECTED_JSON`、`TRIPLET_EVIDENCE_MD`、`TRIPLET_BOOK_NAME`、`TRIPLET_MODEL`、`OPENAI_API_KEY` 和 `OPENAI_BASE_URL`。每次抽取会创建独立 `run_id`，冻结原文索引和本体快照，并把候选初始版本写入 SQLite。

常用 v3 命令：

```powershell
python -m review_agent.cli audit --run-id <run_id> --mode shadow
python -m review_agent.cli export --run-id <run_id>
python -m review_agent.cli build-feedback-dataset --output runs\v3\feedback.json
python -m review_agent.cli build-memory --output runs\v3\memory_snapshot.json
python -m review_agent.cli update-reliability --dataset runs\v3\feedback.json --output runs\v3\reliability.json
```

`<run_id>` 是占位符，需要替换为真实运行 ID。`modify` 会创建不可变的新 revision 并重新进入审核，不会在原候选上覆盖后直接接纳。`defer` 和非事实性 reject 不生成真假标签。人工提交携带幂等键和 `expected_row_version`；版本冲突返回 409。

统一工作台的 v3 API 前缀为 `/api/triplets`，主要接口包括：

- `GET /runs`、`GET /items?run_id=...`、`GET /summary?run_id=...`
- `GET /candidates/{candidate_id}`、`GET /candidates/{candidate_id}/audit`
- `GET /evidence/{evidence_id}/context`、`GET /config-status`
- `POST /audit-jobs`、`POST /audit-jobs/{job_id}/cancel`
- `POST /candidates/{candidate_id}/reaudit`、`POST /decision`

独立审核服务暴露同一服务层，路径去掉 `/triplets`，例如 `/api/runs` 和 `/api/decision`。旧文件参数接口仍可只读兼容，任何新决定都会事务化写入 v3 数据库。

## 本体冻结

审核任务必须绑定本体内容哈希。发布前先验证并冻结快照：

```powershell
python -m scripts.freeze_ontology --input ontology\ontology.json
```

也可调用 `POST /api/ontology/freeze`。冻结失败会返回结构化错误，不会把候选审核记录直接当作正式本体发布证明。

现有本体候选流水线仍可单独验证：

```powershell
python -m ontologyBuild.pipeline --input tests\fixtures\ontology_sample.md --mock --max-chunks 5 --base-policy draft
python -m ontologyBuild.base_ontology_audit --input ontology\ontology.json --report-dir runs\ontology_audit
```

真实本体抽取需设置 `OPENAI_API_KEY`、`OPENAI_BASE_URL` 和 `ONTOLOGY_MODEL`。`ONTOLOGY_BASE_POLICY=strict` 会在基础本体审计失败时停止；`draft` 只生成候选草案，草案不会自动发布到 `ontology/ontology.json`。

## 历史数据迁移

先检查，不改旧文件：

```powershell
python -m scripts.migrate_review_v3 --dry-run
```

确认报告后再应用：

```powershell
python -m scripts.migrate_review_v3 --apply
```

迁移读取现有 `triplets`、`rejected_triplets`、`review_logs`、`runs/v2` 和 evidence 文件；缺失来源会跳过并报告。apply 只新增 v3 记录和迁移清单，原文件不变。来源哈希与记录定位组成幂等键。历史自动接纳只记为 `legacy_accept_unverified`，不会生成新的合格审核决定；无法恢复原文位置时证据状态为 unavailable。

## 校准、策略与评估

从人工确认事件构建标签，并按冻结 split 训练校准器：

```powershell
python -m scripts.build_label_dataset --database runs\v3\review.sqlite3 --output runs\v3\labels.json
python -m scripts.train_calibrator --dataset runs\v3\labels.json --split-manifest runs\v3\split.json --output runs\v3\calibrator.joblib
python -m scripts.build_risk_policy --dataset runs\v3\policy_validation.json --data-version validation_v1 --output runs\v3\risk_policy.json
python -m evaluation.evaluate_calibration --help
python -m evaluation.evaluate_review --input runs\v3\evaluation.json
```

训练集标签与审核时的 `candidate_id + revision + feature snapshot` 绑定，修改前后的样本不会串联。只有达到冻结策略的目标精度、最小选中样本量和置信区间要求后，才应在配置中填写校准器/策略路径并打开 `auto_accept_enabled`。

当前 P0—P6 不包含 GraphJudge 的真实复现；`evaluation/adapters` 只提供实验适配接口和明确命名的普通基线，不能把一次 Prompt 裁判标成 GraphJudge。

## Neo4j 准入、撤回与查询

先查看 outbox 计划，不连接 Neo4j：

```powershell
python -m to_neo4j.save_to_neo4j --run-id <run_id> --dry-run
```

确认后配置连接并应用：

```powershell
$env:NEO4J_URI="bolt://localhost:7687"
$env:NEO4J_USER="neo4j"
$env:NEO4J_PASSWORD="你的密码"
python -m to_neo4j.save_to_neo4j --run-id <run_id> --apply
```

自动、人工和导入共用严格准入：当前 v4 修订、有效决定、不可变本体与来源制品、完整限定、逐字证据及语义支持均需通过。旧决定标志不能授权入库。outbox 只触发当前状态对账，同一候选的旧贡献会停用，Fact 按全部有效贡献重算。

定期运行 `--scan` 可补偿遗漏事件并重建派生视图。GraphRAG 使用完整 Fact 查询，返回限定、字面量、版本、贡献与带归因的证据判断：

```python
from to_neo4j.query_facts import query_facts
facts = query_facts(driver, entity_id="已确认的实体ID")
```

不要把旧 `review_status`、`decision` 或 heuristic probability 当作入库凭证。
详见 [统一准入与图谱同步说明](docs/admission_graph_sync_20261027.md)。否定、条件、时间、范围、能力和字面量保存在完整 Fact 中，只有无显式限定的肯定实体事实派生 `KG_FACT` 边。

## 离线演示与测试

离线演示覆盖正确事实、否定错误、本体缺口、反证冲突、修改新版本和反馈幂等：

```powershell
python -m review_agent.cli demo `
  --fixture tests\fixtures\review_agent\sensor_demo.json `
  --database runs\v3\offline_demo.sqlite3
```

回归测试和前端构建：

```powershell
python -m unittest discover -s tests -p "test_*.py" -v
cd frontend\workbench
npm run build
```

工程测试只验证调用链、约束、事务和页面接口按预期工作，不代表真实模型已达到某个准确率；真实质量需要冻结样本上的人工评估。

## 本体制品接入

TTL/OWL 与旧项目 JSON 的导入、校验、不可变 release 和抽取版本绑定已提供。详见 [本体接入说明](docs/ontology_import.md)和[初始版本发布核对报告](docs/ontology_initial_release_audit_20261026.md)。串联入口、抽取器和工作台使用显式指定或已登记的当前 release；候选生成成功不代表版本已发布。

OWL 扩展发布已接通同一本体审核流程：对完整 RDF 来源执行七类受限操作，独立审核绑定变更前后来源、声明增删和应用范围；批准后生成新的 `ontology.ttl`、`owl_patch.json` 与派生项目视图，候选创建新修订并重新审核。匿名公理、注释、多语言和类型字面量保留，未执行公理仍阻止自动准入。实现边界与验证见 [OWL 扩展发布说明](docs/owl_extension_publication_20261027.md)。

```powershell
python -m scripts.validate_owl_extension_publication --neo4j-home D:/ProgramData/neo4j-community-2025.11.2
```

该命令仅在独立夹具和隔离 Neo4j 中演练，模型使用 Mock，不改动生产 release。

## 文档来源与候选 v4

默认抽取入口使用共享来源快照和 `extraction_candidate_v4`，保留完整限定、逐字引文及未匹配关系，不按事实提前合并不同来源。索引、提示和请求范围均保存摘要及审计记录。详见 [实现与验证说明](docs/source_candidate_v4_20261026.md)。历史抽取桥接需显式使用 `--legacy-extraction`。

### 抽取并发与断点续跑

本体和三元组抽取默认以 8 个 worker 并发执行，结果按来源顺序归并。三元组抽取同时给出类型候选；历史桥接仅对缺少合法类型的唯一实体发起一次 chunk 级批量补分类。命中本体类名不自动断言为类实例，不确定类型继续保留 `Unknown`。

| 环境变量 | 默认值 | 用途 |
| --- | --- | --- |
| `ONTOLOGY_MAX_WORKERS` | `8` | 本体候选并发数 |
| `EXTRACTION_MAX_WORKERS` | `8` | 三元组及拆分 scope 并发数 |
| `KG_LLM_RPM_LIMIT` | `0` | 每条流水线的请求速率；0 表示不额外限制 |
| `KG_LLM_TPM_LIMIT` | `0` | 每 60 秒的保守 Token 估算上限；0 表示不额外限制 |
| `KG_RESUME_FROM_CHECKPOINT` | `true` | 复用已完成且输入匹配的 checkpoint |
| `ONTOLOGY_CHECKPOINT_DIR` | `runs/ontology/checkpoints` | 本体 checkpoint 目录 |

工作台请求支持 `ontology_max_workers`、`extraction_max_workers`、`rpm_limit`、`tpm_limit`、`resume_from_checkpoint`。三元组也可在 review 配置的 `extraction` 节点中设置 `max_workers`、`checkpoint_dir`、`chunk_size`、`chunk_overlap` 和 `max_model_calls`。显式配置优先于环境变量；`max_model_calls` 保留默认上限 64，全书运行时应按选定 chunk 数与重试预算显式配置，预算不足会标记 `incomplete`。

三元组 checkpoint 默认保存在 `runs/checkpoints/source_extraction`。记录绑定来源索引、请求内容、提示、Schema、模型和接口地址等输入，成功结果在写入后原子替换；失败请求不作为完成结果复用。原始结果可用于新的运行，但候选会重新绑定新运行的身份。审核和发布行为保持原有规则。进度记录包含完成数、失败数、耗时或剩余队列；本体还提供剩余耗时估算。非瞬时 HTTP 错误停止该请求，JSON/Schema 修复不做退避等待。

RPM 在请求开始时平滑间隔；TPM 以请求字符数加最大输出 Token 数估算，超过单请求上限时在发送前失败。配额应按服务商实际限制设置，同时运行多条流水线时需要为各自分配额度。

可运行离线调度基准与相关测试；离线延迟模拟不代表真实模型吞吐或抽取质量：

```powershell
python -m scripts.benchmark_pipeline_performance --chunks 20 --workers 8 --output runs/performance_benchmark.json
python -m unittest tests.test_pipeline_performance tests.test_source_candidate_v4 tests.test_ontology_pipeline tests.test_workbench_app
```

## 回退

回退时把配置模式切回 `shadow` 或 `assist_only`，并关闭 `routing.auto_accept_enabled` 和 `neo4j.auto_import_enabled`。保留 v3 SQLite、冻结快照和审计记录，不删除历史，也不要把旧 heuristic probability 接回自动入库。推荐上线顺序是 `offline_demo → shadow → 人工标注与校准 → 小范围 active`。

## T01～T40 验收

逐项代码、测试和实际执行结果见 [40 项验收核对与补漏](docs/acceptance_t01_t40_20261027.md)。验收入口在独立 Neo4j 数据目录和随机回环端口执行图状态检查，不连接生产图谱；每项必须有实际通过的测试，缺失或跳过不算通过。

```powershell
python -m scripts.validate_acceptance_t01_t40 --neo4j-home D:/ProgramData/neo4j-community-2025.11.2
```

可用 `--plan-file` 记录方案文件摘要，`--output` 指定新的报告目录。运行需要 Java、Neo4j 与 `to_neo4j/requirements.txt` 中的驱动。本体审核契约现为 `ontology_review_response_v2`；涉及通用约束的批准必须明确引用定义、分类或范围依据，旧契约的票不能继续发布。

T37 增加候选全集冻结与缺失保留。先冻结分母，再运行实验；准确性只在人工标注子集计算，覆盖率和失败率使用冻结全集。结果以 `candidate_id` 和 `revision` 绑定，修订真值单独保存。

```powershell
python -m evaluation.manifest --database runs/v3/review.sqlite3 --run-id <run_id> --output runs/evaluation/population.json
python -m evaluation.evaluate_review --input predictions.json --manifest runs/evaluation/population.json --labels labels.json --output runs/evaluation/report.json
```

阶段 F 的记忆范围隔离、多维标注导出、规范事实匹配、受控实验分组及指标汇总代码已补齐，见[阶段 F 代码与使用说明](docs/phase_f_completion_20261027.md)。真实领域标注和真实模型质量实验需要另行执行，不能由工程验收推定。

实验示例配置为 `config/experiment.example.json`。`evaluation.experiment` 在独立数据库和本体目录中运行规则、单模型、多数、固定工作流、固定/动态本体 Agent 及消融，使用同一冻结候选池和 case 预算；执行入口不读取测试真值，`evaluation.evaluate_experiment` 在结束后独立读取标签。`evaluation.annotations` 可生成空白标注模板或只读导出已有人工事件，保留部分标注与修订历史。正式贡献与实验建议分别保存，实验运行器不连接生产 Neo4j。

```powershell
python -m scripts.validate_phase_f
```

该验证保存十组 Mock 实验及发布—新修订重审制品，不调用真实模型。

## 四路分层自动审核

`config/review_agent.example.json` 提供新的 `routing` 配置。配置出现 `auto_routing_enabled` 时启用分层路由；未配置该字段的既有运行保留原审核行为。当前本地 `config/review_agent.json` 的模式和人工关闭的开关未改动。

分层路由按顺序处理结构残缺、全局阻塞、范围/价值排除、自动接受、证据支持的修订、自动拒收、中档修订与人工兜底。来源仍未决时禁止仅凭低概率拒收，也禁止仅凭软冲突生成无目标修订。`cold_start_fallback_enabled` 允许已授权分支使用委员会规则，冷启动概率仍为 `null`；各分支开关、`manually_disabled` 和 `disabled_branches` 始终独立生效。

自动修订先提交原审核和持久任务，再生成草稿、独立审批、按准确草稿哈希应用，并创建新版本的完整复审。默认最多自动修订一次。任务恢复会核对应用回执、冻结行版本和较新的正式审核；失败、硬超时及启动前崩溃均有转人工路径。`shadow` 仅保存观察结果，不更改生效决策、候选行版本或图谱 outbox；完整闭环实验应在 `review_agent.shadow_revision.clone` 创建的隔离副本内使用 `active` 模式。

工作台默认显示人工队列，可切换直接接受、修订后接受、自动拒收和全部结果。反馈 API 可携带 `sampling_probability`（范围 `(0,1]`，默认 `1`），导出数据保留此值；随机抽检调用方须提交真实抽样概率。

完成跨文档人工标注后，可按以下顺序训练和验证。切分文件包含互不相交的 `train_document_ids`、`calibration_document_ids`、`test_document_ids`；同一候选的所有版本必须同分区。

```powershell
python -m scripts.build_label_dataset --database runs/v3/review.sqlite3 --output runs/v3/datasets/labels.json
python -m scripts.train_calibrator --dataset runs/v3/datasets/labels.json --split-manifest split.json --training-data-version review-v4 --output confidence/calibrator.joblib
python -m scripts.score_calibrator_dataset --dataset runs/v3/datasets/labels.json --split-manifest split.json --calibrator confidence/calibrator.joblib --output runs/v3/datasets/scored.json
python -m scripts.build_risk_policy --dataset runs/v3/datasets/scored.json --data-version review-v4 --output confidence/risk_policy.json
python -m scripts.score_calibrator_dataset --dataset runs/v3/datasets/labels.json --split-manifest split.json --calibrator confidence/calibrator.joblib --output runs/v3/datasets/scored.json --policy confidence/risk_policy.json --report runs/v3/datasets/routing_report.json
```

接受和拒收阈值分别验证，默认各需至少 100 条入选样本且 Wilson 下界达到 95%；单侧就绪可独立运行。策略绑定模型文件 SHA-256 和特征版本，替换模型后旧策略不能继续分流或回退。测试报告按直接接受、修订后接受、概率拒收、语义/范围拒收等人群统计覆盖率和按抽样概率加权的准确率。真实测试集达标后再关闭冷启动回退。

## 本地实验文件

实验输出、运行记录、书籍语料和具体实验配置仅保留在本地，不纳入 Git 版本控制。通用程序代码、测试与示例配置继续保留。
