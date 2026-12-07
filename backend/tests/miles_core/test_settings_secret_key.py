"""SECRET_KEY 强度校验：非本地环境宁可启动失败，也不带病上线。

JWT 与敏感字段加密都从 ``secret_key`` 派生，沿用 ``.env.example`` 的占位值等于
公开签名密钥。判据只看 ``APP_ENV``：

- 显式声明为本地/测试（``development`` / ``dev`` / ``local`` / ``test`` / ``ci`` 等）→ 宽松；
- 其余（生产、以及 ``APP_ENV`` 漏配或拼错）→ 严格。

**失败关闭**是刻意的：``APP_ENV`` 拼错时不能静默放行。``debug`` 不参与判定 ——
本地为走生产代码路径而设 ``DEBUG=false`` 很常见，那不是「可能上线」的信号
（这条曾把 ``APP_ENV=development`` + ``DEBUG=false`` 的本地后端直接挡死）。
"""

from __future__ import annotations

import pytest
from pydantic import ValidationError

from miles_core.config import Settings

_STRONG_KEY = "0123456789abcdef0123456789abcdef"


def _settings(**overrides) -> Settings:
    """绕开仓库 .env / 进程环境变量，只验证构造参数。"""
    return Settings(_env_file=None, **overrides)


@pytest.mark.parametrize("env", ["development", "dev", "local", "test", "testing", "ci"])
def test_dev_envs_allow_placeholder_key(env):
    settings = _settings(secret_key="change-me", app_env=env)
    assert settings.secret_key == "change-me"


def test_dev_env_allows_placeholder_key_with_debug_off():
    """回归：``APP_ENV=development`` + ``DEBUG=false`` + 占位密钥曾让本地后端起不来。"""
    settings = _settings(secret_key="change-me-in-production-use-openssl-rand-hex-32", debug=False, app_env="development")
    assert settings.secret_key == "change-me-in-production-use-openssl-rand-hex-32"


@pytest.mark.parametrize("env", ["production", "prod", "PRODUCTION"])
def test_production_rejects_placeholder_key(env):
    with pytest.raises(ValidationError, match="SECRET_KEY 不安全"):
        _settings(secret_key="change-me", debug=True, app_env=env)


@pytest.mark.parametrize("env", ["", "  ", "prodction", "unknown"])
def test_unknown_or_missing_env_fails_closed(env):
    """``APP_ENV`` 漏配 / 拼错时按严格处理，不能静默放行。"""
    with pytest.raises(ValidationError, match="SECRET_KEY 不安全"):
        _settings(secret_key="too-short", app_env=env)


def test_production_rejects_short_random_key():
    with pytest.raises(ValidationError, match="SECRET_KEY 不安全"):
        _settings(secret_key="a" * 31, app_env="production")


def test_strong_key_passes_in_production():
    settings = _settings(secret_key=_STRONG_KEY, app_env="production")
    assert settings.secret_key == _STRONG_KEY


def test_strong_key_passes_without_app_env():
    """配了真密钥就不该管环境：漏配 ``APP_ENV`` 但有强密钥仍可启动。"""
    settings = _settings(secret_key=_STRONG_KEY)
    assert settings.secret_key == _STRONG_KEY


def test_weak_key_list_covers_env_example_placeholder():
    """``.env.example`` 里的占位值必须被拦住，否则文档一复制就绕过校验。"""
    with pytest.raises(ValidationError, match="SECRET_KEY 不安全"):
        _settings(secret_key="change-me-in-production-use-openssl-rand-hex-32", app_env="production")
