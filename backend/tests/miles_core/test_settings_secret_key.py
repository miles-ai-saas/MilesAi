"""SECRET_KEY 强度校验：生产环境宁可启动失败，也不带病上线。

JWT 与敏感字段加密都从 ``secret_key`` 派生，沿用 ``.env.example`` 的占位值等于
公开签名密钥。开发 / 测试（``debug=True`` 且非生产）保持宽松，避免本地与 CI 被迫配置。
"""

from __future__ import annotations

import pytest
from pydantic import ValidationError

from miles_core.config import Settings

_STRONG_KEY = "0123456789abcdef0123456789abcdef"


def _settings(**overrides) -> Settings:
    """绕开仓库 .env / 进程环境变量，只验证构造参数。"""
    return Settings(_env_file=None, **overrides)


def test_development_allows_placeholder_key():
    settings = _settings(secret_key="change-me", debug=True, app_env="development")
    assert settings.secret_key == "change-me"


@pytest.mark.parametrize("env", ["production", "prod", "PRODUCTION"])
def test_production_rejects_placeholder_key(env):
    with pytest.raises(ValidationError, match="SECRET_KEY 不安全"):
        _settings(secret_key="change-me", debug=True, app_env=env)


def test_debug_off_rejects_short_key():
    with pytest.raises(ValidationError, match="SECRET_KEY 不安全"):
        _settings(secret_key="too-short", debug=False, app_env="development")


def test_production_rejects_short_random_key():
    with pytest.raises(ValidationError, match="SECRET_KEY 不安全"):
        _settings(secret_key="a" * 31, debug=False, app_env="production")


def test_strong_key_passes_in_production():
    settings = _settings(secret_key=_STRONG_KEY, debug=False, app_env="production")
    assert settings.secret_key == _STRONG_KEY


def test_weak_key_list_covers_env_example_placeholder():
    """``.env.example`` 里的占位值必须被拦住，否则文档一复制就绕过校验。"""
    with pytest.raises(ValidationError, match="SECRET_KEY 不安全"):
        _settings(
            secret_key="change-me-in-production-use-openssl-rand-hex-32",
            debug=False,
            app_env="production",
        )
