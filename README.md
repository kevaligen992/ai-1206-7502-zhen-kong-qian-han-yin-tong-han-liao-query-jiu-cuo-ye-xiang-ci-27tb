> 本地环境准备见 [RUNNING.md](RUNNING.md)。当前执行环境不提供 Docker，不要先尝试 `docker compose`。

# 真空钎焊银铜焊料查询纠错与液相词典灰度服务 (`braze_alloy_query`)

面向航空热表工艺员的纯 Python 3.11 标准库后端引擎，用于解析含俗称、全角符号、成分简写与混合温标的钎料检索词，完成银铜磷 / 银铜共晶 / 活性银铜钛钎料等价改写、含镉与真空高锌禁限错代仲裁、**含镉旧牌号替料证据裁决（推荐替料 / 拒识）**、置信度校准与自由能分布外拒识、液相词典灰度发布/回滚及 SHA-256 哈希链审计导出。

## 含镉旧牌号替料裁决语义

当查询锁定到含镉（`BAg-1`/`HL302`，Cd 24%）或真空禁用高锌（`BAg-7`/`HL309`，Zn 17%）旧牌号时，`POST /api/query/resolve` 返回 `substitute_adjudication` 裁决对象：

- **二元裁决**：`RECOMMEND_SUBSTITUTE`（证据充分，给出排名替料）或 `REJECT`（证据不足，拒识而非强行推荐）；合规查询为 `NOT_TRIGGERED`。
- **证据与身份分离**：旧牌号俗称/图谱精确匹配只用于锁定阻断来源与阻断凭据，**不计入替料可信度**；替料仅依据可核验的工艺证据——熔化温区贴近度（固/液相线偏差与温区重叠）、间隙窗口兼容、当前上下文合规闸门（`ALLOW`），并由 `configs/braze_policy.json` 的 `substitute_adjudication` 阈值（`max_liquidus_delta_c`、`min_thermal_score`、`min_evidence_score` 等）裁定充分性。
- **阻断凭据与概率隔离**：所有 `BLOCK` 牌号（含镉/真空锌/磷脆）在 `blocking_credentials` 中留下确定性 `BLK-*` 凭证；阻断牌号不进入 `substitutes`，且替料概率只在非阻断合规池内做温度缩放 Softmax 重归一化（`compliant_probabilities`），阻断料零质量、不挤占合规料概率。
- **词典变更即失效**：替料裁决写入 SQLite `substitute_recommendations` 台账并绑定 `config_hash`；发布或回滚广播失效后，所有 ACTIVE 旧推荐同步置为 `INVALIDATED`（`GET /api/substitutions?status=...` 可查）。
- **重试不新增回执**：同一查询的超时重试可用请求体/`Idempotency-Key` 头传 `idempotency_key`，或由系统按 `原始查询+操作员工号+上下文+词典版本` 内容指纹自动去重；重试回放原 `audit_receipt`（相同 `seq_no`/`receipt_id`），哈希链不新增条目。

## 目录结构

- `src/braze_alloy_query/braze_term_scanner/`: 脏词清洗、NFKC 归一化、全角/零宽字符剥离与字符/UTF-8 字节双偏移追踪
- `src/braze_alloy_query/liquidus_comp_norm/`: 固相线/液相线摄氏-华氏精确换算、Ag-Cu-Zn-P-Sn-Cd 成分解析与半开钎焊间隙分档
- `src/braze_alloy_query/filler_syngraph/`: 同义词图 Tarjan 强连通分量缩环、长度归一化束搜索改写与 `config_hash` 缓存
- `src/braze_alloy_query/cadmium_ban_gate/`: 含镉禁限、真空挥发锌及磷脆硬性规则优先级仲裁与冲突报告
- `src/braze_alloy_query/substitute_adjudicator/`: 旧牌号来源识别、温区/间隙/合规证据打分、推荐/拒识裁决与带 `config_hash` 失效的替料台账
- `src/braze_alloy_query/alloy_score_cal/`: 平移 LogSumExp/Softmax 极值稳健计算、温度缩放校准与 Helmholtz 自由能 OOD 拒识
- `src/braze_alloy_query/braze_edition_hub/`: SQLite WAL `BEGIN IMMEDIATE` 乐观锁版本台账、灰度分流及跨模块缓存失效
- `src/braze_alloy_query/filler_audit_journal/`: SHA-256 哈希链决策凭证账本、幂等回执绑定与临时文件 `fsync` + `os.replace` 原子 JSON 导出
- `src/braze_alloy_query/braze_bench_eval/`: MRR、NDCG@k、Recall@k 及空相关集/空预测/全负分桶安全评测

## 快速运行

```bash
# 运行完整单元测试（Python 3.11 纯标准库）
PYTHONPATH=src python3 -m unittest discover -s tests -p "test_*.py" -v

# CLI 演示、退化边界与子命令
PYTHONPATH=src python3 -m braze_alloy_query.cli demo
PYTHONPATH=src python3 -m braze_alloy_query.cli degraded
PYTHONPATH=src python3 -m braze_alloy_query.cli scan --query "银铜磷15(HL204) 643-802℃" --base-metal copper --no-vacuum
PYTHONPATH=src python3 -m braze_alloy_query.cli scan --query "45银低熔 HL302" --idempotency-key retry-001
PYTHONPATH=src python3 -m braze_alloy_query.cli substitutions --status ACTIVE
PYTHONPATH=src python3 -m braze_alloy_query.cli rollout --action status
PYTHONPATH=src python3 -m braze_alloy_query.cli benchmark --input sample_data/canary_eval_benchmark.json --k 5

# 启动标准库 HTTP 服务（默认 0.0.0.0:8000，Compose 映射至 20002）
PYTHONPATH=src python3 -m braze_alloy_query.server
```

## HTTP 接口清单

- `GET /healthz`: 服务健康状态、当前词典版本与存储降级标志
- `GET /routes`: 可用 HTTP 路由列表
- `POST /api/query/resolve`: 钎料检索词纠错、成分对齐、合规仲裁、**含镉旧牌号替料证据裁决**与审计凭证生成（可选请求体 `idempotency_key` 或 `Idempotency-Key` 头做重试幂等）
- `GET /api/rollout/status`: 查询当前稳定版/灰度版词典与灰度比例
- `POST /api/rollout/publish`: 提交词典灰度或全量版本（需提供 `expected_version` 乐观锁）
- `POST /api/rollout/rollback`: 回滚至历史版本并触发下游缓存失效与旧推荐失效
- `GET /api/journal/verify`: 校验 SHA-256 决策审计链完整性
- `GET /api/substitutions?status=ACTIVE|INVALIDATED`: 查询替料裁决台账及其词典变更失效状态
- `POST /api/benchmark/eval`: 执行离线检索相关性评测

替料裁决样例见 `sample_data/substitute_adjudication_cases.json`，专项测试见 `tests/test_substitute_adjudicator.py`。
