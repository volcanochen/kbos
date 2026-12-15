# kbos 需求清单（框架层）

> 生成日期：2026-12-14　版本：v0.1
> 来源：从 test_brain《业务需求规范》（docs/requirements/业务需求规范.md）§4 按拆仓分层抽取的 kbos 归属条目。
> 分层依据：kbos = 框架机制与原则（KB 元数据模型、MCP 工具面、门禁、审计与健康检查），不含任何测试业务域内容。业务侧依赖这些能力的条目（B/C/D/E/F1–F3）留在 test_brain 应用层。

## 1. kbos 需求条目（来自业务需求规范 §4 映射）

| 编号 | 需求 | 状态 | 说明 |
|------|------|------|------|
| A1 | 组织级测试知识库，元数据+关系边 | ✅ | 7 类实体（sources/datasets/flows/activities/artifacts/tasks/adapters）+ relations.graph.jsonl + manifest 零上下文上手 |
| A2 | MCP 工具面 15 个 | ✅ | 查询 6（search/get/summary/trace/howto/lint）/ 维护 7（ingest/propose/commit/gaps/healthcheck 等）/ 任务 3（list/preview/run），stdio 接入任意 Agent |
| A3 | 门禁治理 G1–G6 | ✅ | 规则唯一定义于 kb/rules.yaml（kb_template/rules.yaml 模板下发）：写拦截、提案制、双阶段执行、确认步骤、新鲜度门禁 |
| A4 | 每日健康检查与 schema 快照基线 | ✅ | kb_healthcheck 每日 schema 漂移比对；kb_lint 第 7 项快照一致性校验（孤儿快照/缺失基线） |
| F4 | 关系边证据分级 | ✅（原则） | stated/inferred 分层写入：推断边默认 needs_confirm=true，硬证据才可转 stated；防推断错误自我强化 |

## 2. 混合条目中由 kbos 承担的机制部分

以下条目整体属应用层（test_brain），但其机制依赖在 kbos，列此备查：

| 编号 | kbos 承担的机制 |
|------|----------------|
| A5 | flow 实体模型 + ingest→propose→confirm 三段写入通道（流程条目内容本身属 DMS） |
| A6 | G4 task_preview→task_run 双阶段执行 + G5 write 确认框架（硬证据判定/改名守卫规则属 DMS） |
| D3 | artifact 实体 + 版本/derived_from 血缘机制（输出物业务内容属 DMS） |

## 3. 硬性契约（框架级，对应用户记忆跨项目规则）

1. 只存引用不存本体（P1）：KB 只存定位符、取数方式、schema 摘要、关系边；
2. 分层写入：kb_ingest 逐字留档，kb_commit 唯一落盘入口；
3. append-only 审计：runs/ 只增不改；
4. 写操作逐条确认（G5）、双阶段执行（G4）、G6 新鲜度门禁；
5. 凭证仅存环境变量，KB 内只留 auth_ref；
6. schema 变更分级：新增/枚举增/描述变自动吸收；删除/类型变/枚举收窄/link 指向变/改名标 stale 人工确认。
