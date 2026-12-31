"""config.py 启动校验：必需项、分享模式与频道组合。

运行（在项目根目录）:
	.venv\\Scripts\\python.exe -m pytest test/test_config.py -q
"""

from __future__ import annotations

import config


def configure(monkeypatch, **values) -> list[str]:
	"""固定一份「能启动」的配置，再按用例覆盖；返回 config_errors()。"""
	base = {
		"BOT_TOKEN": "123456:TEST",
		"PIXIV_API": "app",
		"PIXIV_TOKENS": ["token-a"],
		"PIXIV_COOKIE": "111_aaa",
		"SHARE_MODE": "prod",
		"TEST_CHANNEL": "-1001",
		"TRANSIT_CHANNEL": "-1002",
		"FURRY_READING": "-1003",
		"FURRY_NOVELS": "-1004",
	}
	base.update(values)
	for name, value in base.items():
		monkeypatch.setattr(config, name, value)
	return config.config_errors()


def test_valid_prod_config_has_no_errors(monkeypatch) -> None:
	assert configure(monkeypatch) == []


def test_missing_bot_token_and_pixiv_tokens_are_both_reported(monkeypatch) -> None:
	errors = configure(monkeypatch, BOT_TOKEN="", PIXIV_TOKENS=[])
	assert "BOT_TOKEN 未配置" in errors
	assert "PIXIV_TOKENS 未配置" in errors


def test_app_mode_requires_refresh_tokens(monkeypatch) -> None:
	"""默认走 App API：刷新令牌是启动必需项。"""
	assert configure(monkeypatch, PIXIV_API="app", PIXIV_TOKENS=[]) == ["PIXIV_TOKENS 未配置"]


def test_web_mode_requires_cookie(monkeypatch) -> None:
	assert configure(monkeypatch, PIXIV_API="web", PIXIV_COOKIE="") == ["PIXIV_COOKIE 未配置"]


def test_auto_mode_accepts_either_credential(monkeypatch) -> None:
	assert configure(monkeypatch, PIXIV_API="auto", PIXIV_TOKENS=[], PIXIV_COOKIE="111_aaa") == []
	assert configure(monkeypatch, PIXIV_API="auto", PIXIV_TOKENS=["token-a"], PIXIV_COOKIE="") == []
	errors = configure(monkeypatch, PIXIV_API="auto", PIXIV_TOKENS=[], PIXIV_COOKIE="")
	assert "PIXIV_API=auto 时至少要配置 PIXIV_TOKENS 或 PIXIV_COOKIE" in errors


def test_unknown_pixiv_api_is_rejected(monkeypatch) -> None:
	errors = configure(monkeypatch, PIXIV_API="graphql")
	assert "PIXIV_API 只能是 app、web 或 auto" in errors


def test_author_daily_cap_ignores_share_bonus(monkeypatch) -> None:
	"""/sponsor 只算基础（会员再加会员加成），不超过封顶。公开分享奖励不改变这个数。"""
	monkeypatch.setattr(config, "AUTHOR_DOWNLOAD_DAILY_LIMIT", 1)
	monkeypatch.setattr(config, "AUTHOR_DOWNLOAD_SHARE_BONUS", 1)
	monkeypatch.setattr(config, "AUTHOR_DOWNLOAD_MAX_DAILY_LIMIT", 5)
	monkeypatch.setattr(config, "AUTHOR_DOWNLOAD_MEMBER_BONUS", 5)
	monkeypatch.setattr(config, "AUTHOR_DOWNLOAD_MEMBER_MAX_DAILY_LIMIT", 10)
	assert config.author_daily_cap(member=False) == 1
	assert config.author_daily_cap(member=True) == 6
	monkeypatch.setattr(config, "AUTHOR_DOWNLOAD_SHARE_BONUS", 0)
	assert config.author_daily_cap(member=False) == 1
	assert config.author_daily_cap(member=True) == 6
	monkeypatch.setattr(config, "AUTHOR_DOWNLOAD_MEMBER_MAX_DAILY_LIMIT", 0)
	assert config.author_daily_cap(member=True) == 1


def test_read_share_mode_defaults_and_normalizes() -> None:
	assert config.read_share_mode(None) == "prod"
	assert config.read_share_mode("  ") == "prod"
	assert config.read_share_mode("Test") == "test"


def test_unknown_share_mode_is_rejected(monkeypatch) -> None:
	errors = configure(monkeypatch, SHARE_MODE="staging")
	assert any("SHARE_MODE 只能是" in error for error in errors)


def test_prod_requires_each_channel(monkeypatch) -> None:
	errors = configure(
		monkeypatch, FURRY_READING="", FURRY_NOVELS="", TRANSIT_CHANNEL="")
	assert "SHARE_MODE=prod 时必须配置 FURRY_NOVELS" in errors
	assert "SHARE_MODE=prod 时必须配置 FURRY_READING" in errors
	assert "SHARE_MODE=prod 时必须配置 TRANSIT_CHANNEL" in errors


def test_test_mode_only_needs_test_channel(monkeypatch) -> None:
	assert configure(
		monkeypatch, SHARE_MODE="test", TEST_CHANNEL="-1001",
		WEBDAV_TEST_ROOT="") == []


def test_test_root_cannot_match_production_root(monkeypatch) -> None:
	errors = configure(
		monkeypatch, SHARE_MODE="test", TEST_CHANNEL="-1001",
		WEBDAV_TEST_ROOT=config.WEBDAV_ROOT)
	assert any("WEBDAV_TEST_ROOT 不能与生产根目录相同" in error for error in errors)


def test_webdav_is_optional(monkeypatch) -> None:
	"""不配 WEBDAV_BASEURL 时启动校验仍然通过。"""
	assert configure(monkeypatch, WEBDAV_BASEURL="") == []


def test_valid_webdav_baseurl_is_accepted(monkeypatch) -> None:
	assert configure(
		monkeypatch,
		WEBDAV_BASEURL="https://dav.example.com/dav/",
	) == []


def test_invalid_webdav_baseurl_is_reported(monkeypatch) -> None:
	errors = configure(monkeypatch, WEBDAV_BASEURL="dav.example.com")

	assert any("WEBDAV_BASEURL" in error for error in errors)
