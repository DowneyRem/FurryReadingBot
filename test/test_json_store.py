"""JsonStore 的通用能力：config 默认值解析 + 按 key 删除。

两个都是各 Store 原本各写一份的样板，验证收敛后行为不变。

运行（在项目根目录）:
	.venv\\Scripts\\python.exe -m pytest test/test_json_store.py -q
"""

from __future__ import annotations

import json

import config

from storage.json_store import JsonStore, config_default


class _Store(JsonStore):
	"""最小可用子类：只补一个写入口，方便验证基类行为。"""

	def put(self, key: str, info: dict) -> None:
		with self._lock:
			self._items[str(key)] = info
			self._persist()


def test_config_default_reads_config_when_none() -> None:
	assert config_default(None, "FILE_CACHE_TTL_DAYS") == config.FILE_CACHE_TTL_DAYS
	assert config_default(
		None, "APPLY_COOLDOWN_HOURS") == config.APPLY_COOLDOWN_HOURS


def test_config_default_keeps_explicit_values() -> None:
	"""0 是合法值（不冷却 / 立即过期），不能被当成「没传」而回落到 config。"""
	assert config_default(0, "FILE_CACHE_TTL_DAYS") == 0
	assert config_default(0.5, "FILE_CACHE_TTL_DAYS") == 0.5


def test_remove_deletes_and_persists(tmp_path) -> None:
	path = tmp_path / "generic.json"
	store = _Store(path)
	store.put("a", {"v": 1})
	store.put("b", {"v": 2})

	assert store.remove("a") is True
	assert store.remove("a") is False
	assert "b" in store._items

	raw = json.loads(path.read_text(encoding="utf-8"))
	assert "a" not in raw["items"]
	assert "b" in raw["items"]


def test_backup_keeps_previous_version(tmp_path) -> None:
	path = tmp_path / "generic.json"
	store = _Store(path)
	store.put("a", {"v": 1})
	store.put("b", {"v": 2})

	backup = tmp_path / "generic.json.bak"
	assert backup.is_file()
	# 备份是「写入之前那一版」：只有 a
	assert list(json.loads(backup.read_text(encoding="utf-8"))["items"]) == ["a"]
	assert list(json.loads(path.read_text(encoding="utf-8"))["items"]) == ["a", "b"]


def test_corrupt_file_restores_from_backup(tmp_path) -> None:
	path = tmp_path / "generic.json"
	store = _Store(path)
	store.put("a", {"v": 1})
	store.put("b", {"v": 2})
	# 模拟外部写坏（手误 / git 冲突标记 / 半截文件）
	path.write_text("{ broken json", encoding="utf-8")

	reopened = _Store(path)

	assert set(reopened._items) == {"a"}
	# 主文件已用备份修回；坏文件改名留证；好的 .bak 还在
	assert list(json.loads(path.read_text(encoding="utf-8"))["items"]) == ["a"]
	assert len(list(tmp_path.glob("generic.json.corrupt-*"))) == 1
	assert (tmp_path / "generic.json.bak").is_file()


def test_corrupt_file_without_backup_starts_empty(tmp_path) -> None:
	path = tmp_path / "generic.json"
	path.write_text("<<<<<<< HEAD", encoding="utf-8")

	store = _Store(path)

	assert dict(store._items) == {}
	assert not path.exists()
	assert len(list(tmp_path.glob("generic.json.corrupt-*"))) == 1

	# 之后仍能正常写入，不需要手工清理
	store.put("c", {"v": 3})
	assert json.loads(path.read_text(encoding="utf-8"))["items"] == {"c": {"v": 3}}


def test_corrupt_backup_is_also_quarantined(tmp_path) -> None:
	path = tmp_path / "generic.json"
	store = _Store(path)
	store.put("a", {"v": 1})
	store.put("b", {"v": 2})
	path.write_text("broken main", encoding="utf-8")
	(tmp_path / "generic.json.bak").write_text("broken backup", encoding="utf-8")

	reopened = _Store(path)

	assert dict(reopened._items) == {}
	assert len(list(tmp_path.glob("generic.json.corrupt-*"))) == 1
	assert len(list(tmp_path.glob("generic.json.bak.corrupt-*"))) == 1
	assert not (tmp_path / "generic.json.bak").exists()


def test_non_object_json_is_treated_as_corrupt(tmp_path) -> None:
	path = tmp_path / "generic.json"
	path.write_text("[1, 2, 3]", encoding="utf-8")

	store = _Store(path)

	assert dict(store._items) == {}
	assert len(list(tmp_path.glob("generic.json.corrupt-*"))) == 1
