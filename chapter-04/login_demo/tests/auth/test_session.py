"""登录会话回归测试。

用例通过 Node 调用 login_demo 编译后的真实 TypeScript 模块，不在 Python 中
复制一份业务实现。测试文件可以在 tests/ 与 tests/auth/ 两种位置运行：项目根
目录通过 package.json 向上查找，不依赖测试文件自身层级。
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
from pathlib import Path

import pytest


def _project_root() -> Path:
    here = Path(__file__).resolve()
    for candidate in (here, *here.parents):
        if (candidate / "package.json").exists() and (candidate / "tsconfig.json").exists():
            return candidate
    raise RuntimeError("login_demo project root not found")


PROJECT_ROOT = _project_root()
NODE = shutil.which("node") or "node"


@pytest.fixture(scope="session", autouse=True)
def build_typescript():
    npm = shutil.which("npm")
    assert npm, "npm is required to build login_demo before session tests"
    if os.name == "nt":
        command = ["cmd", "/c", npm, "run", "build"]
    else:
        command = [npm, "run", "build"]
    result = subprocess.run(
        command,
        cwd=PROJECT_ROOT,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=120,
    )
    assert result.returncode == 0, f"npm run build failed\n{result.stdout}\n{result.stderr}"


def _run_node(script: str, payload: dict) -> dict:
    result = subprocess.run(
        [NODE, "-e", script],
        cwd=PROJECT_ROOT,
        input=json.dumps(payload, ensure_ascii=False),
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=30,
    )
    assert result.returncode == 0, f"node failed\nstdout: {result.stdout}\nstderr: {result.stderr}"
    return json.loads(result.stdout)


TOKEN_SCRIPT = r"""
const fs = require('fs');
const { issueAccessToken, parseAccessToken } = require('./dist/utils/token.js');
const input = JSON.parse(fs.readFileSync(0, 'utf8'));
const results = input.tokens
  ? { parsed: input.tokens.map(parseAccessToken) }
  : { token: issueAccessToken(input), parsed: parseAccessToken(issueAccessToken(input)) };
console.log(JSON.stringify(results));
"""

LOGIN_SCRIPT = r"""
const fs = require('fs');
const { authService } = require('./dist/services/auth-service.js');
const input = JSON.parse(fs.readFileSync(0, 'utf8'));
(async () => {
  try {
    const result = await authService.login(input.email, input.password);
    const { parseAccessToken } = require('./dist/utils/token.js');
    console.log(JSON.stringify({ ok: true, result, payload: parseAccessToken(result.accessToken) }));
  } catch (error) {
    console.log(JSON.stringify({ ok: false, error: error.message }));
  }
})();
"""

MIDDLEWARE_SCRIPT = r"""
const fs = require('fs');
const { issueAccessToken } = require('./dist/utils/token.js');
const { authMiddleware } = require('./dist/middleware/auth-middleware.js');
const input = JSON.parse(fs.readFileSync(0, 'utf8'));
const token = issueAccessToken({ userId: 'u_1001', role: 'member' });
function invoke(header) {
  let statusCode = 200;
  let body = null;
  let nextCalled = false;
  const response = {
    locals: {},
    status(code) { statusCode = code; return response; },
    json(payload) { body = payload; return response; },
  };
  authMiddleware({ headers: header === null ? {} : { authorization: header } }, response, () => {
    nextCalled = true;
  });
  return { statusCode, body, nextCalled, currentUser: response.locals.currentUser };
}
console.log(JSON.stringify({
  valid: invoke(`Bearer ${token}`),
  missing: invoke(null),
  invalid: invoke('Bearer demo-token.not-valid-base64'),
  wrongScheme: invoke(`Token ${token}`),
}));
"""


def test_issue_and_parse_token_roundtrip():
    payload = {"userId": "u_1001", "role": "member"}
    result = _run_node(TOKEN_SCRIPT, payload)
    assert result["token"].startswith("demo-token.")
    assert re.fullmatch(r"demo-token\.[A-Za-z0-9_-]+", result["token"])
    assert result["parsed"] == payload


def test_parse_rejects_missing_prefix_and_malformed_body():
    tokens = ["not-a-demo-token", "demo-token.!!!not-base64!!!", ""]
    result = _run_node(TOKEN_SCRIPT, {"tokens": tokens})
    assert result["parsed"] == [None, None, None]


def test_login_returns_token_and_public_user():
    result = _run_node(LOGIN_SCRIPT, {"email": "demo@example.com", "password": "demo123"})
    assert result["ok"] is True
    assert result["result"]["user"] == {
        "id": "u_1001",
        "email": "demo@example.com",
        "displayName": "Demo User",
        "role": "member",
    }
    assert result["payload"] == {"userId": "u_1001", "role": "member"}


def test_login_rejects_unknown_user_and_wrong_password():
    unknown = _run_node(LOGIN_SCRIPT, {"email": "nobody@example.com", "password": "x"})
    wrong = _run_node(LOGIN_SCRIPT, {"email": "demo@example.com", "password": "wrong"})
    assert unknown == {"ok": False, "error": "User not found"}
    assert wrong == {"ok": False, "error": "Invalid password"}


def test_auth_middleware_accepts_valid_token_and_rejects_bad_headers():
    result = _run_node(MIDDLEWARE_SCRIPT, {})
    assert result["valid"]["nextCalled"] is True
    assert result["valid"]["currentUser"] == {"userId": "u_1001", "role": "member"}
    assert result["missing"] == {
        "statusCode": 401,
        "body": {"error": "Missing bearer token"},
        "nextCalled": False,
    }
    assert result["wrongScheme"]["statusCode"] == 401
    assert result["wrongScheme"]["body"] == {"error": "Missing bearer token"}
    assert result["invalid"]["statusCode"] == 401
    assert result["invalid"]["nextCalled"] is False
