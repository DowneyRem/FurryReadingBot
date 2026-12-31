"""deploy.write_env：SHARE_MODE 写入 .env，空值按 prod。

运行（在项目根目录）:
	python -m pytest test/test_write_env.py -q
"""

from __future__ import annotations

from deploy import write_env


def _clear(monkeypatch) -> None:
	for key in write_env.KEYS:
		monkeypatch.delenv(key, raising=False)


def _required(monkeypatch) -> None:
	monkeypatch.setenv("BOT_TOKEN", "token")
	monkeypatch.setenv("FURRY_READING", "@reading")
	monkeypatch.setenv("FURRY_NOVELS", "@novels")
	monkeypatch.setenv("TEST_CHANNEL", "@test")
	monkeypatch.setenv("PIXIV_TOKENS", "refresh")


def test_missing_share_mode_is_written_as_prod(monkeypatch, tmp_path) -> None:
	monkeypatch.chdir(tmp_path)
	_clear(monkeypatch)
	_required(monkeypatch)

	assert write_env.main() == 0

	text = (tmp_path / ".env").read_text(encoding="utf-8")
	assert 'SHARE_MODE="prod"' in text
	assert 'WEBDAV_TEST_ROOT=""' in text


def test_test_mode_and_root_are_written(monkeypatch, tmp_path) -> None:
	monkeypatch.chdir(tmp_path)
	_clear(monkeypatch)
	_required(monkeypatch)
	monkeypatch.setenv("SHARE_MODE", " Test ")
	monkeypatch.setenv("WEBDAV_TEST_ROOT", "测试归档")

	assert write_env.main() == 0

	text = (tmp_path / ".env").read_text(encoding="utf-8")
	assert 'SHARE_MODE="test"' in text
	assert 'WEBDAV_TEST_ROOT="测试归档"' in text


def test_unknown_share_mode_fails(monkeypatch, tmp_path) -> None:
	monkeypatch.chdir(tmp_path)
	_clear(monkeypatch)
	_required(monkeypatch)
	monkeypatch.setenv("SHARE_MODE", "staging")

	assert write_env.main() == 1
