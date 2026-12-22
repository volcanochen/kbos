# kbos —— 知识库管理内核

kbos 是「Agent 自维护元数据知识库」的**框架仓（第三层）**：知识的管理者，不是知识的所有者。知识本体永远属于应用仓（第二层 kbos 应用，如 test-brain-dms）的 `kb/` 目录；kbos 提供管理这套知识的基础设施——确定性工具面、门禁、审计、保鲜机制。

**当前版本**：v0.1.4（2026-12 更新）

## 三层模型

```
第一层  用户（人 + Agent）          ← 自然语言 / MCP 工具调用
第二层  kbos 应用（独立仓库）        ← 知识本体 kb/：sources/datasets/flows/...
第三层  kbos（本仓库）              ← 管理机制：引擎/门禁/审计/健康检查
```

- 应用仓只配置三类东西：Adapter 对接、KB 条目、环境变量凭据；
- 框架仓不包含任何 kb 内容与业务字段；升级经版本号（SemVer）发布，应用仓按 tag 钉住依赖。

## 提供什么

| 模块 | 职责 |
|---|---|
| `kbos/kb_core.py` | 条目索引、检索、血缘追踪、提案校验、录入落盘 |
| `kbos/kb_data.py` | data.fetch：经 adapter 现取真实数据（G5/G6 门禁） |
| `kbos/kb_task.py` | 任务引擎：preview 干跑 → token → run 执行（G4/G5） |
| `kbos/kb_lint.py` | KB 自检：id 唯一、引用可解析、孤儿、环、快照一致性 |
| `kbos/kb_healthcheck.py` | schema 漂移检测（快照基线比对，auto_ok/needs_human 分级） |
| `kbos/kb_maint.py` | KB 维护通道（新增/更新/归档条目的标准流程） |
| `kbos/kb_schema_sync.py` | 从快照生成 dataset schema_summary |
| `kbos/mcp_server.py` | stdio MCP Server（18 工具，含版本自检），`main(kb_dir)` / `kbos-mcp` 命令 |
| `kbos/adapters/` | 内置 adapter（feishu_base / http / browser / local_file）+ 应用 adapter 注册入口 |
| `kbos/kb_template/` | 新应用初始化 KB 的最小骨架（manifest/rules/schema + 目录） |

## 快速开始

```bash
pip install mcp pyyaml
pip install -e .          # 开发模式
# 或发布后：pip install kbos==0.1.4
```

启动 MCP Server（三种方式等价）：

```bash
python -m kbos.mcp_server --kb <kb 目录>   # 显式指定
kbos-mcp --kb <kb 目录>                    # 入口脚本
KBOS_KB_DIR=<kb 目录> python -m kbos.mcp_server   # 环境变量
```

kb 目录解析优先级：显式参数 > `KBOS_KB_DIR` 环境变量 > `cwd/kb`。

### 应用侧注册自有 adapter

框架内置 `adp.http` / `adp.browser` / `adp.feishu-base` / `adp.local-file`。应用自有 adapter 实现（实现 `call` 系列函数）后，在应用入口注册：

```python
from kbos import adapters
adapters.register({"adp.custom": "adapters.adp_custom"})  # 须在 mcp_server.main() 前
```

### 新应用初始化 KB

```bash
python -c "import shutil, kbos, pathlib; shutil.copytree(pathlib.Path(kbos.__file__).parent / 'kb_template', 'kb')"
```

## 运行测试

```bash
python -m unittest kbos.tests.test_kb_core -v    # 查询/提案/录入/门禁（G2/G3）
python -m unittest kbos.tests.test_kb_data -v    # 取数门禁（G5/G6）+ adapter 注册表
python -m unittest kbos.tests.test_kb_task -v    # 任务门禁（G4/G5）
python -m unittest kbos.tests.test_kb_maint -v   # 维护通道测试（新增/更新/归档）
python -m unittest kbos.tests.test_adp_feishu_base -v  # 飞书适配器测试
```

全部测试基于临时 KB（kb_template 复制或手工构造），不依赖任何真实业务系统。

## 门禁速览

规则唯一定义在各应用 `kb/rules.yaml`（框架不内置业务规则）。核心语义：

- **G1** 字段白名单/长度上限；**G2** 路径权限矩阵；**G3** 不可变字段（source_quote/origin/ingested_at）
- **G4** task.run 必须携带同参数 preview token（一次性消费）
- **G5** write action 逐条确认；**G6** stale/过期数据拒绝取数
- 审计 append-only 写 `<kb>/runs/tool-calls.jsonl`

## 近期更新（2026-12）

- **v0.1.4**：新增维护通道（`kb_maint.py`）+ 检索增强，MCP 工具描述对齐实现
- **v0.1.2**：server 版本化 + `kb_version` 自检工具
- **新增适配器**：`adp.local-file`（本地文件只读）、`adp.feishu-base` 瞬态网络错误自动重试
- **修复**：Windows 下 lark-cli 解析失败（npm 仅装 .cmd 无 .exe）；AutoNumber 服务端过滤修正；envbasic 认证；kb_lint 工具修复

## 相关仓库

- **应用仓示例**：`test-brain`（测试知识库应用，同工作区平级目录）
- **框架发布**：SemVer 版本号，应用仓按 tag 钉住依赖
