"""services/tag_service：留档装配 + 运营读写。

装配一次（`install_tag_archive()`）之后，模型构造时的未识别写法就会被记账；
运营补完 aliases 后可用 `forget_unknown_tags()` 按条销账，或直接重启让
`purge_known_unknown_tags()` 自动清掉词表已认识的旧写法。
"""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path

import pytest

import services.tag_service as tag_service
import sources.tags as tags_module
from sources.tags import Vocabulary, canonicalize_tags, normalize
from storage.unknown_tags import UnknownTagStore


@pytest.fixture(autouse=True)
def _isolated_store(
	tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> Iterator[UnknownTagStore]:
	"""默认表换成临时文件，并完成装配；用例结束解除装配。"""
	store = UnknownTagStore(tmp_path / "unknown_tags.json")
	monkeypatch.setattr(tag_service, "get_unknown_tags", lambda: store)
	tag_service.install_tag_archive()
	try:
		yield store
	finally:
		tags_module.set_unknown_recorder(None)


def test_install_tag_archive_wires_recorder(_isolated_store: UnknownTagStore) -> None:
	canonicalize_tags(["未知A"])
	assert tag_service.unknown_tags() == {"未知A": 1}


def _vocab_with_alias(alias: str) -> Vocabulary:
	"""最小词表：只把一个写法认成 Furry。"""
	return Vocabulary({
		"meta": {"schema": 2, "match": "casefold"},
		"Furry": {"group": "species", "order": 10, "aliases": [alias]},
	})


def test_install_tag_archive_purges_tags_known_to_vocabulary(
	_isolated_store: UnknownTagStore, monkeypatch: pytest.MonkeyPatch
) -> None:
	"""每次启动装配时销账：补完 aliases 的旧写法自动消失。"""
	_isolated_store.record([
		(normalize("旧别名"), "旧别名"),
		(normalize("仍然未知"), "仍然未知"),
	])
	assert set(tag_service.unknown_tags()) == {"旧别名", "仍然未知"}

	monkeypatch.setattr(
		tag_service, "get_vocabulary", lambda: _vocab_with_alias("旧别名"))
	tag_service.install_tag_archive()

	assert tag_service.unknown_tags() == {"仍然未知": 1}


def test_install_tag_archive_purges_species_suffix_variants(
	_isolated_store: UnknownTagStore, monkeypatch: pytest.MonkeyPatch
) -> None:
	"""species 别名自动扩展的类人写法也算「已认识」，启动时一并销账。"""
	variants = ["虎人", "虎兽人", "虎獸人", "虎獣人"]
	_isolated_store.record([
		*((normalize(text), text) for text in variants),
		(normalize("食人"), "食人"),
	])
	assert set(tag_service.unknown_tags()) == {*variants, "食人"}

	vocab = Vocabulary({
		"meta": {"schema": 2, "match": "casefold"},
		"Furry": {"group": "species", "order": 10},
		"Tiger": {
			"group": "species",
			"order": 20,
			"parents": ["Furry"],
			"aliases": ["虎"],
		},
	})
	monkeypatch.setattr(tag_service, "get_vocabulary", lambda: vocab)
	tag_service.install_tag_archive()

	# 自动扩展写法全部清掉；真正未知的「食人」保留
	assert tag_service.unknown_tags() == {"食人": 1}


def test_purge_known_unknown_tags_skips_when_vocabulary_unavailable(
	_isolated_store: UnknownTagStore, monkeypatch: pytest.MonkeyPatch
) -> None:
	"""词表缺失 / 损坏不能连累留档表：跳过清理，启动照常。"""
	canonicalize_tags(["未知A"])

	def boom() -> Vocabulary:
		raise FileNotFoundError("data/tags.toml 不存在")

	monkeypatch.setattr(tag_service, "get_vocabulary", boom)
	assert tag_service.purge_known_unknown_tags() == 0
	assert tag_service.unknown_tags() == {"未知A": 1}


def test_unknown_tags_can_be_forgotten_one_by_one(
	_isolated_store: UnknownTagStore,
) -> None:
	"""人工判断 + 补完 aliases 后按条销账，不用把整张表清空。"""
	canonicalize_tags(["未知A", "未知B"])
	assert set(tag_service.unknown_tags()) == {"未知A", "未知B"}

	assert tag_service.forget_unknown_tags(["未知A"]) == 1
	assert tag_service.unknown_tags() == {"未知B": 1}

	# 归一键也能删
	assert tag_service.forget_unknown_tags([normalize("未知B")]) == 1
	assert tag_service.unknown_tags() == {}


def test_clear_unknown_tags(_isolated_store: UnknownTagStore) -> None:
	canonicalize_tags(["未知A", "未知B"])
	assert tag_service.clear_unknown_tags() == 2
	assert tag_service.unknown_tags() == {}


def test_recorder_not_installed_keeps_sources_clean(
	monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
	"""没装配时不写盘（离线脚本 / 单测天然无副作用），只打 debug。"""
	store = UnknownTagStore(tmp_path / "unknown_tags.json")
	monkeypatch.setattr(tag_service, "get_unknown_tags", lambda: store)
	tags_module.set_unknown_recorder(None)

	assert canonicalize_tags(["未知A"]) == ["未知A"]
	assert tag_service.unknown_tags() == {}
