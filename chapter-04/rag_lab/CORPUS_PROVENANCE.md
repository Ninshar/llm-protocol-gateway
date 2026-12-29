# 登录资料副本来源

- 上游仓库：<https://github.com/Blackoutta/ai-agent-fullstack-training>
- 上游目录：`course_code/week04/4-4/corpus/`
- 本次读取的仓库提交：`d27f75ad428b7e5204857c1d0bab32ac2bb18689`
- 读取日期：2026-12-29

`corpus_initial/` 是只读的初始副本，选取了与登录会话规则直接相关的 8 个文件：

```text
app/auth.py
app/config.py
app/session.py
docs/faq.md
docs/payment-session.md
docs/session-rules.md
docs/testing-guide.md
tables/session-matrix.csv
```

初始统一口径是 **登录会话 30 分钟**。同一批资料里还保留了容易混淆的其他值：

- `pay_gateway` 支付会话：5 分钟，不可续期。
- 匿名浏览会话：120 分钟。
- 记住我令牌：30 天。
- 本题不检索 PDF、HTML 和历史故障记录，只验证登录会话规则、FAQ、测试指南与相关实现/配置/表格。

`corpus/` 是作业工作副本，`scripts/q2_rag_demo.py` 每次运行时先从
`corpus_initial/` 恢复它，再按以下规则改为 20 分钟：

1. 所有选中资料中的“30 分钟”改为“20 分钟”；`app/session.py` 中
   `SESSION_TTL_SECONDS = 30 * 60` 改为 `20 * 60`。
2. 带 YAML 头的 Markdown 文档把 `updated:` 改为 `2026-12-29`。
3. “支付会话 5 分钟”和“记住我令牌 30 天”保持不变。
4. 重建两路索引后检查当前文件和节点中均不存在 `30 分钟`、`30 * 60`。

上述更新只作用于 RAG 实验副本，不修改 `login_demo/` 的 TypeScript 业务代码。
