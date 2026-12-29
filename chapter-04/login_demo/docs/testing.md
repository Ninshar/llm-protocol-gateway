# 登录会话测试说明

> 本文是项目长期记忆的来源文档。测试位置迁移时，必须同步更新测试文件路径和运行命令。

## 测试入口

- 测试文件：`tests/auth/test_session.py`
- 运行命令：`py -m pytest tests/auth/test_session.py -q`
- 前置构建：`npm run build`（pytest fixture 会自动执行）
- 运行目录：`login_demo/`

## 覆盖范围

- 访问令牌签发与解析往返，令牌格式为 `demo-token.<base64url>`。
- 非法令牌、缺失前缀、错误格式应被解析器拒绝。
- 正确口令登录返回公开用户信息和会话令牌；未知用户、错误口令被拒绝。
- 认证中间件接受合法 `Bearer` 令牌，拒绝缺失、错误方案和非法令牌。

## 实现方式

测试通过 Node 调用 `npm run build` 生成的 `dist/` 模块，直接验证 TypeScript
实现，不在 Python 中复制业务逻辑。`pytest` 仅作为测试驱动。
