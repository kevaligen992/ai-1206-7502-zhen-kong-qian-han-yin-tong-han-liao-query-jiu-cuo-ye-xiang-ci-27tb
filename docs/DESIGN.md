# 真空钎焊银铜焊料查询纠错与液相词典灰度服务设计文档

## 1. 项目定位与核心目标
- **应用领域**：AI/ML - 搜索与推荐（在线查询理解、词典版本灰度与合规仲裁）。
- **工程定位**：围绕航空真空钎焊场景构建独立可测的纯 Python 3.11 标准库后端服务，结合 SQLite WAL 版本台账与 SHA-256 哈希链审计账本，保障银铜钎料检索改写、液相区间归一化与禁限合金拦截在词典灰度演进期间保持一致性与可追溯性。
- **目标场景**：航空热表工艺员输入车间俗称、全角标号、混合温标或成分简写检索钎料时，系统返回等价改写集（如银铜磷 `BCuP-5`/`HL204`、银铜共晶 `BAg-8`/`HL308`）以及对含镉焊料（`BAg-1`）或真空高锌焊料（`BAg-7`）的错代阻断凭证。

## 2. 系统模块划分与调用入口

| 子系统模块 | 核心职责 | 对外入口 | 核心实现 | 测试套件 |
|---|---|---|---|---|
| `braze_term_scanner` | 文本 NFKC 清洗与字符/UTF-8 字节双偏移追踪 | `BrazeTermScannerService.scan` / `CLI scan` | `src/braze_alloy_query/braze_term_scanner/service.py` | `tests/test_braze_term_scanner.py` |
| `liquidus_comp_norm` | 固液相温度换算、元素成分解析与间隙分档 | `LiquidusCompNormService.normalize_query` | `src/braze_alloy_query/liquidus_comp_norm/service.py` | `tests/test_liquidus_comp_norm.py` |
| `filler_syngraph` | Tarjan 缩环同义词图、束搜索扩展与配置缓存 | `FillerSynGraphService.expand` | `src/braze_alloy_query/filler_syngraph/service.py` | `tests/test_filler_syngraph.py` |
| `cadmium_ban_gate` | RoHS/航空含镉与真空挥发锌优先级规则仲裁 | `CadmiumBanGateService.arbitrate` | `src/braze_alloy_query/cadmium_ban_gate/service.py` | `tests/test_cadmium_ban_gate.py` |
| `substitute_adjudicator` | 含镉/真空禁用旧牌号来源识别、温区-间隙-合规证据充分性裁决、替料概率隔离与推荐台账失效 | `SubstituteAdjudicatorService.adjudicate` / `SubstituteRecommendationLedger.invalidate_by_config` | `src/braze_alloy_query/substitute_adjudicator/service.py` | `tests/test_substitute_adjudicator.py` |
| `alloy_score_cal` | 平移 Softmax/LogSumExp、温度校准与自由能拒识 | `AlloyScoreCalService.score_candidates` | `src/braze_alloy_query/alloy_score_cal/service.py` | `tests/test_alloy_score_cal.py` |
| `braze_edition_hub` | SQLite WAL 乐观锁发版、灰度路由与缓存失效 | `CLI rollout` / `POST /api/rollout/publish` | `src/braze_alloy_query/braze_edition_hub/service.py` | `tests/test_braze_edition_hub.py` |
| `filler_audit_journal` | SHA-256 哈希链凭证记录与原子 JSON 导出 | `GET /api/journal/verify` | `src/braze_alloy_query/filler_audit_journal/service.py` | `tests/test_filler_audit_journal.py` |
| `braze_bench_eval` | MRR/NDCG/Recall 评测及空集/全负分桶保护 | `CLI benchmark` / `POST /api/benchmark/eval` | `src/braze_alloy_query/braze_bench_eval/service.py` | `tests/test_braze_bench_eval.py` |

## 3. 关键边界条件与防错设计

| 边界场景 | 潜在风险 | 本项目设计策略 | 代码实现 | 验证测试 |
|---|---|---|---|---|
| 中英、Emoji、全角与零宽字符混排 | 归一化后切片回原文发生偏移错位 | 逐码位记录 NFKC 来源映射与 UTF-8 字节前缀表 | `src/braze_alloy_query/braze_term_scanner/service.py` | `tests/test_braze_term_scanner.py::TestBrazeTermScanner::test_mixed_emoji_fullwidth_span_alignment` |
| 同义词图存在等价双向环 | 束搜索扩展陷入死循环或反复回跳 | Tarjan SCC 缩环为 DAG 并确定性选取代表元 | `src/braze_alloy_query/filler_syngraph/service.py` | `tests/test_filler_syngraph.py::TestFillerSynGraph::test_tarjan_scc_cycle_folding` |
| 多条禁限规则与历史放行规则同中 | 输出随规则列表输入顺序漂移 | 按 `(-priority, rule_id)` 排序仲裁并生成冲突清单 | `src/braze_alloy_query/cadmium_ban_gate/service.py` | `tests/test_cadmium_ban_gate.py::TestCadmiumBanGate::test_rule_order_invariance_and_conflicts` |
| 极端 Logits (±500) 与分布外噪声输入 | 指数溢出 NaN 或对未知词盲目高置信 | 最大值平移 LogSumExp + 温度缩放 + Helmholtz 自由能阈值 | `src/braze_alloy_query/alloy_score_cal/service.py` | `tests/test_alloy_score_cal.py::TestAlloyScoreCal::test_extreme_logits_decimal_parity` |
| 并发发版与词典灰度切换 | 陈旧提交覆盖新版本，或下游复用过期缓存/旧替料推荐 | `BEGIN IMMEDIATE` 版本条件更新并向图谱、规则闸门、审计账本与替料推荐台账广播失效 | `src/braze_alloy_query/braze_edition_hub/service.py`、`src/braze_alloy_query/substitute_adjudicator/service.py` | `tests/test_braze_edition_hub.py::TestBrazeEditionHub::test_stale_version_lock_rejected`、`tests/test_substitute_adjudicator.py::TestSubstituteAdjudicationPipeline::test_publish_and_rollback_immediately_invalidate_old_recommendations` |
| 含镉旧牌号匹配精确但替料缺乏依据 | 旧牌号别名高匹配被误当作替料可信度，或阻断料占据推荐概率 | 来源识别与替料证据分离；温区/间隙/合规阈值充分性闸门；阻断料出凭证但不进结果、不占合规概率；证据不足输出 `REJECT` | `src/braze_alloy_query/substitute_adjudicator/service.py` | `tests/test_substitute_adjudicator.py::TestSubstituteAdjudicationPipeline::test_precise_old_grade_graph_edge_cannot_fabricate_substitute_credibility` |
| 同次查询超时重试 | 重试产生重复裁决回执、污染哈希链 | 显式幂等键 + 内容指纹去重，命中绑定回放原 `AuditReceipt`，不追加链条目 | `src/braze_alloy_query/filler_audit_journal/service.py`、`src/braze_alloy_query/pipeline.py` | `tests/test_substitute_adjudicator.py::TestSubstituteAdjudicationPipeline::test_same_query_retry_reuses_receipt_and_keeps_chain_append_only` |
| 空相关集与全负分桶评测 | 分母为零崩溃或空置查询虚高指标 | 显式分桶状态码分离有效集统计并屏蔽零除 | `src/braze_alloy_query/braze_bench_eval/service.py` | `tests/test_braze_bench_eval.py::TestBrazeBenchEval::test_empty_and_all_negative_safety` |

## 4. 核心一致性与工程不变式
- **版本单调与缓存传播一致性**：`braze_edition_hub` 每次成功提交发布或回滚均在事务内单调递增版本并生成新 `config_hash`，立即触发 `filler_syngraph`、`cadmium_ban_gate`、`filler_audit_journal`、`substitute_recommendation_ledger` 缓存/台账失效，且下游查询同时校验缓存条目的 `config_hash` 与当前路由快照一致。
- **替料裁决证据隔离与阻断凭据**：旧牌号图谱/俗称匹配只用于来源识别与 `BLK-*` 阻断凭证，不参与替料证据分；只有通过温区贴近、间隙兼容与合规闸门阈值的非阻断合金才能进入 `substitutes`；替料概率在非阻断合规池内重归一化，阻断料不占概率质量。词典发布/回滚广播后，台账中全部 `ACTIVE` 推荐立即转为 `INVALIDATED`，新查询在新 `config_hash` 下生成新裁决。
- **重试幂等与哈希链append-only**：同一查询尝试（显式幂等键或 `原始查询+操作员+上下文+config_hash` 内容指纹）的超时重试命中 `decision_idempotency` 绑定后回放原回执，不追加 `decision_journal` 条目；显式键跨词典世代保留，隐式绑定在词典失效广播时清除。
- **幂等与确定性重放**：给定相同原始输入、操作员工号与词典版本，哈希灰度分桶、Tarjan 规范节点选取、规则冲突清单及 SHA-256 凭证摘要保持字节级一致；数据库路径或导出路径不可写时自动切入诊断降级状态并返回显式状态码。

## 5. 当前范围与运行边界
- 完全基于 Python 3.11 标准库离线运行，内置航空常用银铜/银铜磷/含镉对照词典与策略配置，不依赖外部数据库或第三方推理服务。
- 已知非目标范围：不包含工艺热力学相图有限元模拟及车间 MES 实时炉温采集硬件驱动。
