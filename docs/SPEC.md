# braze_alloy_query 规格契约 (`SPEC.md`)

## 1. 数据结构与接口契约

### 1.1 文本清洗与双偏移 (`braze_term_scanner`)
- **输入**：原始检索字符串 `raw_query: str`（允许混杂中文俗称、全角数字/字母、零宽字符 `\u200b/\u200c/\u200d/\ufeff`、Emoji 标记及组合变音符）。
- **输出**：`ScanResult` 包含 `normalized_text: str` 与 `tokens: tuple[SpanToken, ...]`。
- **不变量**：对每个 `SpanToken`，必须同时满足：
  - `raw_query[tok.char_start:tok.char_end] == tok.raw_slice`
  - `raw_query.encode("utf-8")[tok.byte_start:tok.byte_end].decode("utf-8") == tok.raw_slice`

### 1.2 成分、液相线与间隙分档 (`liquidus_comp_norm`)
- **温度精度**：使用 `decimal.Decimal` 进行华氏到摄氏转换 `C = (F - 32) * 5 / 9`，校验 `solidus_c <= liquidus_c`。
- **成分守恒**：支持 `Ag72Cu28`、`72Ag-28Cu`、`Ag 15%, Cu 80%, P 5%`、`Cu bal` 等格式，元素百分比总和容限 `[99.0, 100.05]`（单点查询允许部分元素片段）。
- **间隙分档半开区间**：
  - `tight_capillary`: `[0.01, 0.05)` mm
  - `standard_vacuum`: `[0.05, 0.13)` mm
  - `wide_bridge`: `[0.13, 0.25)` mm
  - `excessive_gap`: `[0.25, +inf)` mm

### 1.3 同义词缩环与束搜索 (`filler_syngraph`)
- 使用 Tarjan 强连通分量（SCC）将双向或循环俗称子图折叠为有向无环凝聚图（Condensed DAG），每个连通分量按确定性规则选举规范代表元。
- 束搜索长度归一化评分：
  $$\text{score}(p) = \frac{\sum_{e \in p} \log(\max(w_e, 10^{-6}))}{( |p| + 1 )^{\alpha}}, \quad \alpha = 0.7$$
- 缓存键必须绑定当前 `config_hash`，词典切换后旧缓存立即失效。

### 1.4 规则优先级仲裁 (`cadmium_ban_gate`)
- 规则按 `(-priority, rule_id)` 固定全序排序，保证决策与输入规则顺序无关：
  - `100`：`HARD_BLOCK_ROHS_CADMIUM`（`Cd > 0.01%`）
  - `95`：`HARD_BLOCK_AVIATION_CADMIUM`（航空件 `Cd > 0%`）
  - `90`：`HARD_BLOCK_VACUUM_ZINC`（真空钎焊 `Zn > 1.0%`）
  - `80`：`HARD_BLOCK_PHOSPHIDE_FERROUS`（钢/镍基/钛基材 `P > 0.5%`）
  - `60`：`CONDITIONAL_CLEARANCE_OUT_OF_RANGE`
- 当低优先级规则与高优先级阻断同时命中时，输出主裁决 `BLOCK`、阻断凭证编号及完整 `RuleConflictRecord` 列表。

### 1.5 数值稳定校准与 OOD 拒识 (`alloy_score_cal`)
- 平移 LogSumExp：
  $$\text{LSE}(z) = m + \log \sum_i \exp(z_i - m), \quad m = \max_i z_i$$
  相对 50 位 `Decimal` 高精度参考实现误差容限 `atol < 1e-6`（支持 `±500` 极端 Logits）。
- 温度缩放概率：$p_i = \text{softmax}(z / T)_i$，$T > 0$ 通过最小化负对数似然（NLL）拟合以降低期望校准误差（ECE）。
- Helmholtz 自由能分布外（OOD）判别：
  $$E(z; T) = -T \cdot \text{LSE}(z / T)$$
  当 $E(z; T) > \tau_{\text{ood}}$ 时触发 `OOD_FREE_ENERGY_EXCEEDED` 拒识。

### 1.6 灰度词典台账与哈希链审计 (`braze_edition_hub` / `filler_audit_journal`)
- SQLite WAL + `BEGIN IMMEDIATE` + `WHERE active_version = expected_version` 乐观锁；过期版本提交返回 `STALE_VERSION_CONFLICT`。
- 灰度路由：`int(sha256(salt + ":" + operator_id)[:8], 16) % 100 < canary_percent`。
- 审计链：`entry_hash = sha256(canonical_json(seq_no, prev_hash, config_hash, query_digest, decision_digest))`。
- 原子 JSON 导出：同目录临时文件写入 -> `flush()` -> `os.fsync()` -> `os.replace()`。

### 1.7 离线检索评测 (`braze_bench_eval`)
- 输出 `MRR`、`NDCG@k`、`Recall@k` 与分桶诊断状态码：
  - `OK`
  - `EMPTY_RELEVANT_SET`
  - `EMPTY_PREDICTIONS`
  - `ALL_NEGATIVE_BUCKET`

### 1.8 含镉旧牌号替料证据裁决 (`substitute_adjudicator`)
- **触发条件**：查询的校准主标（或同义词束搜索强图信号 / 近精确目录匹配）锁定到在当前上下文下被 `HARD_BLOCK_ROHS_CADMIUM` / `HARD_BLOCK_AVIATION_CADMIUM` / `HARD_BLOCK_VACUUM_ZINC` 阻断的旧牌号（如 `BAg-1`/`HL302`、`BAg-7`/`HL309`）。与查询无关的阻断目录条目（弱相似度）不得触发。
- **裁决枚举**：`RECOMMEND_SUBSTITUTE` / `REJECT`；未命中阻断旧牌号时为 `NOT_TRIGGERED`。
- **证据分离不变量**：旧牌号俗称/别名/图谱匹配分仅用于来源识别与阻断凭据，**不得**进入替料证据分；替料证据仅由以下可核验维度构成：
  - 熔化温区贴近度：`liquidus_delta_c = |C_liq候选 - C_liq源|`、`solidus_delta_c`、温区重叠率，指数相似度加权（默认权重液线 0.45 / 固线 0.25 / 重叠 0.30，时间常数 75℃/45℃）；
  - 间隙兼容：上下文间隙落在候选 `[min_gap_mm, max_gap_mm]` 内（`require_gap_compatible=true`）；
  - 合规强度：闸门 `ALLOW=1.0`、`CONDITIONAL=0.4`、`BLOCK=0`，且默认要求 `ALLOW`。
  - 综合分 `evidence_score = 0.65*thermal + 0.20*gap + 0.15*compliance`；充分性硬条件为 `liquidus_delta_c <= max_liquidus_delta_c(120)`、`thermal_score >= min_thermal_score(0.55)`、`evidence_score >= min_evidence_score(0.70)` 且无任何 `disqualify_reasons`。阈值集中在 `braze_policy.json::substitute_adjudication`，随词典版本 `config_hash` 生效。
- **概率隔离**：替料概率在“非 BLOCK 合规池”上以同一温度做平移 Softmax 重归一化（`compliant_probabilities`，和为 1）；所有 `BLOCK` 牌号（含镉/真空锌/磷脆）既不进入 `substitutes`，也不占用合规池概率。响应同时保留全局 `global_probability` 供对照。
- **阻断凭据**：每个 BLOCK 牌号在 `blocking_credentials` 中输出 `ban_class`（`CADMIUM`/`VACUUM_PROHIBITED_ZINC`/`PHOSPHIDE_INTERFACE`/`OTHER_HARD_BLOCK`）、`primary_rule_id`、`reason_code` 与确定性 `block_voucher_id`（`BLK-<alloy>-<sha256前12>`）；来源凭据与 `gate_decision.block_voucher_id`、审计回执 `detail.blocking_voucher_ids` 一致。
- **台账与失效**：每次触发的裁决写入 SQLite `substitute_recommendations`（`rec_id`、`query_digest`、`basis_config_hash`、`verdict`、`decision_json`、`status`）。`braze_edition_hub` 发布/回滚广播调用台账 `invalidate_by_config(new_hash)`，将全部 `ACTIVE` 记录同步置为 `INVALIDATED`（含 `invalidated_at` 与 `EDITION_RULES_UPDATED:<hash>` 原因），并可经 `GET /api/substitutions` 查询。
- **重试幂等**：`decision_idempotency` 表以 `idempotency_key` 为主键；显式键来自请求体 `idempotency_key`/`request_id` 或 `Idempotency-Key` 头，隐式键为 `QD:` + `sha256(raw_query|operator_id|context_key|config_hash)`。命中既有绑定则回放原 `AuditReceipt`（相同 `seq_no`/`receipt_id`）与原裁决快照（标注 `idempotent_replay=true`），不向哈希链追加条目；词典广播时清除 `implicit` 绑定，使新版本下的相同查询产生新裁决。

## 2. 诊断原因码清单

- `OK` / `VACUUM_QUALIFIED_FILLER` / `COPPER_PHOSPHORUS_QUALIFIED`
- `ROHS_CADMIUM_EXCEEDED` / `AVIATION_CADMIUM_ZERO_TOLERANCE` / `VACUUM_ZINC_VOLATILIZATION_RISK` / `BRITTLE_PHOSPHIDE_INTERFACE`
- `CLEARANCE_MISMATCH` / `OOD_FREE_ENERGY_EXCEEDED`
- `SUBSTITUTE_EVIDENCE_SUFFICIENT` / `SUBSTITUTE_THERMAL_MATCH_INSUFFICIENT` / `SUBSTITUTE_EVIDENCE_INSUFFICIENT` / `NO_COMPLIANT_SUBSTITUTE_AVAILABLE` / `CLEARANCE_COMPATIBLE_SUBSTITUTE_UNAVAILABLE` / `NO_HARD_BLOCKED_LEGACY_SOURCE`
- `STALE_VERSION_CONFLICT` / `DB_FALLBACK_MEMORY` / `EXPORT_PATH_UNWRITABLE`
- `EMPTY_RELEVANT_SET` / `EMPTY_PREDICTIONS` / `ALL_NEGATIVE_BUCKET`
