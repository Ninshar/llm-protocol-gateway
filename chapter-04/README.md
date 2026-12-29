# 第四章作业：项目长期记忆 + LlamaIndex 混合检索 RAG

本目录给出两道题的可运行代码、真实运行证据和六张运行截图（每题三张）。
两题都围绕课程 `login_demo` 登录会话项目展开，彼此可以独立运行。

## 验收结果一览

| 题目 | 核心结果 | 证据 |
| --- | --- | --- |
| 第一题 项目长期记忆 | SQLite 持久化；支持写入、按项目查找并读取、更新、删除；测试从 `tests/test_session.py` 迁移到 `tests/auth/test_session.py` 后 `revision` 从 1 更新到 2，新命令 5 passed，旧路径已不存在 | [记忆会话日志](evidence/q1_memory_session.log)、[JSON 证据](evidence/q1_memory_session.json) |
| 第二题 混合检索 RAG | 8 份资料 → 27 个同一批节点；真实 BGE 中文向量模型、BM25、RRF 三路结果；真实 DeepSeek 回答；改为 20 分钟后移除 11 个旧分块，当前索引与文件中残留 30 分钟表述均为 0 | [建库证据](evidence/q2_01_build.json)、[查询证据](evidence/q2_02_query.json)、[更新证据](evidence/q2_03_update.json)、[汇总](evidence/q2_summary.json) |

三个阶段的独立进程证据见第一题日志中的 PID 与 `[STATE]` 标记；第二题每次查询前都从磁盘重新加载向量索引和 BM25 索引。

## 第一题：为 Agent 增加项目长期记忆

### 实现方式

题面允许“由工具或课程插件提供”，本作业实现为不绑定具体 Agent 的 Python 工具包 + JSON CLI，可直接注册为 pi/DSH 的工具：

- [`project_memory/store.py`](project_memory/store.py)：`ProjectMemoryStore`，SQLite 持久化；项目身份使用规范化后的项目根目录绝对路径；记录包含 `kind / key / value / sources / revision`。
- 四个动作：`write`（创建）、`find` + `read`（按项目查找并读取）、`update`（替换值、来源、kind 并递增 revision）、`delete`（删除当前行，保留审计快照）。
- 来源必填，每个来源至少有 `file` 和 `locator` 或 `excerpt`，可带 `sha256`；变更历史写入 `memory_revisions`。
- [`project_memory/cli.py`](project_memory/cli.py)：`write / find / read / update / delete / history`，stdout 输出 JSON，适合 Agent 调用。
- [`project_memory/store.py`](project_memory/store.py) 默认不连接向量库，也未引入额外服务，便于演示。

### 真实运行结果

运行方式：

```powershell
cd chapter-04
py scripts\q1_memory_demo.py
```

演示脚本重置场景后启动三个独立 Python 进程：

1. `scripts.q1_memory_phase init`：读取 `login_demo/docs/testing.md` 与初始会话测试文件，运行初始测试命令（5 passed），把测试路径、运行命令和实际结果写入 SQLite，返回真实保存路径：

   ```text
   C:\Users\linxia\Documents\dsh\llm-protocol-gateway\chapter-04\.agent-memory\project-memory.sqlite3
   ```

2. `scripts.q1_memory_phase fresh`：新进程只打开 SQLite，通过 `find(project, "登录会话 测试 入口")` 找到 `session_test_entry`，读取到初始路径与命令，并核对测试文件和测试说明都存在。
3. `scripts.q1_memory_phase migrate`：把测试移动到 `tests/auth/test_session.py`，同步修改 `docs/testing.md`，运行新命令 `py -m pytest tests/auth/test_session.py -q`（5 passed）。只有测试通过后才更新长期记忆，记录 `migrated_from=tests/test_session.py`、新路径、新命令与新的来源哈希，revision 由 1 变为 2。

最终记忆记录见 [`evidence/q1_memory_session.json`](evidence/q1_memory_session.json) 的 `final_record` 与 `history`。

> 说明：上游 `login_demo` 原本没有测试框架和测试文件（课程的 OKF 记录也明确说明这一点）。为了让“记录测试入口、运行测试、迁移测试并更新记录”闭环可执行，本作业新增了 5 条 pytest 会话测试；测试通过 Node 调用 `npm run build` 生成的真实 TypeScript 模块，不在 Python 中复制业务实现。`login_demo/src` 未被改动。

### 三张截图

1. 建库并写入记忆

   ![第一题建库写入](evidence/screenshots/q1_1_memory_write.png)

2. 全新进程读取并核对

   ![第一题全新进程读取](evidence/screenshots/q1_2_memory_fresh_session.png)

3. 迁移测试后更新旧记录

   ![第一题迁移更新](evidence/screenshots/q1_3_memory_migration_update.png)

## 第二题：LlamaIndex 向量 + BM25 混合检索 RAG

### 资料与索引

资料取自课程 `4-4/corpus` 中与登录会话直接相关的 8 个文件，来源与更新规则见 [`rag_lab/CORPUS_PROVENANCE.md`](rag_lab/CORPUS_PROVENANCE.md)。初始规则是 **30 分钟**，并保留了支付会话 5 分钟、匿名会话 120 分钟、记住我 30 天等干扰值。

建库链路：

- 使用 LlamaIndex `Document` 读取 8 份资料；Markdown 先经 `MarkdownNodeParser`，全部文档经 `SentenceSplitter(chunk_size=220, chunk_overlap=32)`，得到 27 个节点。
- 向量路：`HuggingFaceEmbedding(model_name="BAAI/bge-small-zh-v1.5")`，真实预训练中文模型，输出维度 512，归一化向量。
- 关键词路：LlamaIndex `BM25Retriever`（底层 `bm25s`）；同一批节点的文本用“ASCII 词/标识符 + 中文双字切分”预处理后建立 BM25 索引，查询使用同一分词规则。
- 两路索引都持久化到 [`rag_storage/`](rag_storage/)：向量索引为 LlamaIndex JSON 存储，BM25 为 `bm25s` 索引文件 + 原节点快照。查询阶段重新从磁盘加载，不依赖建库时的内存对象。
- RRF：`score(node) = Σ 1 / (60 + rank)`，分别累加向量和 BM25 的前 5 名；同一节点只保留一条融合结果。

### 三路查询与回答

运行：

```powershell
cd chapter-04
py scripts\q2_rag_demo.py
```

问题：**登录会话的有效期是多少分钟？**

初始资料（30 分钟）上的前 3 名对比：

| 检索方式 | 第 1 名 | 第 2 名 | 第 3 名 |
| --- | --- | --- | --- |
| 向量 BGE | `docs/session-rules.md`（30 分钟规则） | `docs/payment-session.md`（支付 5 分钟） | `app/session.py` |
| BM25 | `docs/payment-session.md`（对比句含“登录会话 30 分钟”） | `docs/session-rules.md`（30 分钟规则） | `docs/session-rules.md`（标题/服务说明） |
| RRF 混合 | `docs/session-rules.md`（30 分钟规则） | `docs/payment-session.md` | `app/session.py` |

这说明关键词路会被“登录会话/支付会话对比”这类高词面重合资料带偏，而 RRF 将向量路第 1 的登录规则重新排到第 1。完整前 5 名、分数与来源见 [`evidence/q2_02_query.json`](evidence/q2_02_query.json) 和对应截图。

初始真实模型回答（DeepSeek `deepseek-flash`，引用编号由程序校验，全部指向实际提供的证据）：

> login_demo 登录会话有效期为 30 分钟，从签发时刻起算，到期即失效 [E1][E3][E4]。空闲不自动续期，需用户请求触发刷新 [E1]。注意区分：支付会话为 5 分钟且不可续期 [E2][E5]。

### 更新为 20 分钟后的验证

恢复初始副本并建好初始索引后，演示脚本在作业资料副本中修改 6 个文件：`docs/session-rules.md`、`docs/faq.md`、`docs/payment-session.md`、`docs/testing-guide.md`、`app/session.py`、`tables/session-matrix.csv`。随后：

- 先清空 `rag_storage/vector` 与 `rag_storage/bm25` 再重建两路索引，并从磁盘重新加载；
- 节点数保持 27；移除 11 个包含旧内容的节点，保留 16 个内容未变的节点，新增 11 个新节点；
- 当前文件中 `30 分钟`、`30 * 60` 残留为 0；当前索引节点中旧 30 分钟表述残留为 0；旧 30 分钟分块仍在当前索引的检查为 0；
- 再次查询同一个问题，RRF 第 1 名变为 `docs/session-rules.md` 的 20 分钟规则，回答与引用同步使用新资料。

更新后的真实模型回答：

> login_demo 登录会话有效期为 20 分钟，从签发时刻起算，到期即失效 [E1][E3][E4]。空闲不自动续期，需用户请求触发刷新 [E1]。注意：支付会话为 5 分钟、不可续期，勿混淆 [E2][E5]。

完整修改清单、移除/新增节点 ID、残留检查与证据见 [`evidence/q2_03_update.json`](evidence/q2_03_update.json)。

### 三张截图

1. 建库结果（两路索引、节点数量、带来源分块样例）

   ![第二题建库](evidence/screenshots/q2_1_index_build.png)

2. 三路检索对比与带来源回答

   ![第二题查询对比与回答](evidence/screenshots/q2_2_query_and_answer.png)

3. 改为 20 分钟后的更新与回答

   ![第二题更新后的回答](evidence/screenshots/q2_3_updated_answer.png)

> 截图由 [`scripts/render_screenshots.py`](scripts/render_screenshots.py) 直接读取本次真实运行产生的日志并渲染成终端留档图，不是手工编写的文案；原始日志与 JSON 证据同时在 `evidence/` 中提供。

## 目录结构

```text
chapter-04/
├── project_memory/              # 第一题：SQLite 记忆存储 + JSON CLI
│   ├── store.py
│   └── cli.py
├── login_demo/                  # 课程 login_demo 副本
│   ├── docs/testing.md          # 测试说明（迁移后）
│   └── tests/auth/test_session.py
├── rag_lab/                     # 第二题：资料副本 + LlamaIndex 混合检索
│   ├── corpus_initial/          # 初始 30 分钟资料（只读输入）
│   ├── corpus/                  # 作业工作副本（最终为 20 分钟版本）
│   ├── config.py
│   ├── corpus.py
│   ├── index.py
│   ├── generate.py
│   └── CORPUS_PROVENANCE.md
├── scripts/
│   ├── q1_memory_demo.py        # 三阶段独立进程编排
│   ├── q1_memory_phase.py       # init / fresh / migrate
│   ├── q2_rag_demo.py           # 建库 → 查询对比 → 更新重建 → 重新回答
│   └── render_screenshots.py    # 从真实日志生成截图
├── tests/                       # 记忆与 RAG 的离线单元测试
├── rag_storage/                 # 持久化向量索引 + BM25 索引
├── .agent-memory/               # 第一题 SQLite 记忆库
├── evidence/                    # 日志、JSON 证据、六张截图
├── requirements.txt
└── README.md
```

## 环境与重新运行

已验证环境：Windows、Python 3.12、Node.js/npm（`npm run build` 可用）、CPU 即可。

```powershell
cd chapter-04

# 1. Python 依赖（普通环境用 venv/全局安装即可）
py -m pip install -r requirements.txt

# 2. login_demo 的 TypeScript 构建依赖
npm --prefix login_demo install

# 3. 真实 DeepSeek Key（本工作区也会回退读取 ../chapter-01/.env）
Copy-Item .env.example .env
# 编辑 .env，填入 DEEPSEEK_API_KEY

# 4. 两题真实运行并生成证据
py scripts\q1_memory_demo.py
py scripts\q2_rag_demo.py

# 5. 可选：重新生成六张截图
py scripts\render_screenshots.py
```

本机工作区因为用户级 `site-packages` 不可写，使用项目内依赖目录安装：

```powershell
py -m pip install --target .deps -r requirements.txt
```

[`rag_lab/__init__.py`](rag_lab/__init__.py) 会自动把存在的 `.deps/` 放到导入路径前面；`.deps/`、`node_modules/`、`models/` 均被 `.gitignore` 忽略，不需要提交。

环境变量：

- `DEEPSEEK_API_KEY`：真实对话模型密钥；脚本不会写入证据或日志。
- `RAG_LLM_MODEL`：默认 `deepseek-flash`。
- `RAG_EMBED_MODEL`：默认 `BAAI/bge-small-zh-v1.5`；第一次运行会下载模型到 `models/huggingface/`。
- `HF_ENDPOINT`：默认使用 `https://hf-mirror.com`，可覆盖为可达的 Hugging Face 地址。

## 测试

```powershell
cd chapter-04
py -m pytest -q
```

`pytest.ini` 已设置 `pythonpath = .` 与测试目录；离线测试共 14 项。覆盖：

- 项目记忆的写入/查找/读取/更新/删除、来源校验、项目隔离、进程重启后持久化、修订历史与 CLI JSON 输出。
- RAG 资料更新只改登录会话（30 改 20 的规则），保留支付 5 分钟、匿名 120 分钟、记住我 30 天；分块来源与更新后的旧节点 ID 移除；BM25 检索；RRF 排名与分数公式。
- `login_demo` 的 5 条会话测试：令牌往返、非法令牌、登录成功/失败、认证中间件。

真实模型调用与向量建库由 `scripts/q2_rag_demo.py` 执行，证据已经保存在 `evidence/`；无需为单元测试重复消耗 API。

## 设计取舍与边界

- 长期记忆面向单个项目的显式记录，没有做多租户 ACL、敏感信息脱敏或自动遗忘策略；这些属于生产化扩展。
- 更新项目记忆前必须先完成实际迁移/测试，再用新的来源哈希和实际运行结果更新；不把“预期命令”当作“已通过”。
- RAG 只索引作业选定的登录会话资料副本，而不是整个课程仓库；`corpus_initial/` 保留初始 30 分钟版本，最终 `corpus/` 是 20 分钟版本，便于复核变化。
- 更新的是 RAG 资料副本，不修改 `login_demo/src` 的原始 TypeScript 实现；本题验证的是“资料变更后两路索引和回答同步更新”。
- 截图是真实运行日志的终端风格留档（见上方说明），同时保留原始 `.log` 与 `.json`，便于逐项核对。
