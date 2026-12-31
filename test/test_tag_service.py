"""services/tag_service：留档装配 + 运营读写。

装配一次（`install_tag_archive()`）之后，模型构造时的未识别写法就会被记账；
运营补完 aliases 后可用 `forget_unknown_tags()` 按条销账，或直接重启让
`purge_known_unknown_tags()` 自动清掉词表已认识的旧写法。
"""

from __future__ import annotations

import logging
from collections.abc import Iterator
from pathlib import Path

import pytest

import services.tag_service as tag_service
import sources.tags as tags_module
from sources.tags import Vocabulary, canonicalize_tags, normalize
from storage.unknown_tags import UnknownTagStore


_TINY_TAGS = (
	'[meta]\nschema = 2\nmatch = "casefold"\n\n'
	'[Furry]\ngroup = "species"\norder = 10\naliases = ["兽人"]\n'
)


@pytest.fixture(autouse=True)
def _isolated_store(
	tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> Iterator[UnknownTagStore]:
	"""默认表换成临时文件，并完成装配；用例结束解除装配。

	词表也指向临时文件，避免装配时把正文小词表写进真正的 data/。
	"""
	store = UnknownTagStore(tmp_path / "unknown_tags.json")
	vocab_path = tmp_path / "tags.toml"
	vocab_path.write_text(_TINY_TAGS, encoding="utf-8")
	monkeypatch.setattr(tag_service, "get_unknown_tags", lambda: store)
	monkeypatch.setattr(tags_module, "DEFAULT_PATH", vocab_path)
	tags_module.reset_vocabulary_cache()
	tag_service.install_tag_archive()
	try:
		yield store
	finally:
		tags_module.set_unknown_recorder(None)
		tags_module.set_vocabulary_reload_hook(None)
		tags_module.reset_vocabulary_cache()


def test_body_furry_terms_exported_beside_vocabulary(
	tmp_path: Path, _isolated_store: UnknownTagStore
) -> None:
	"""启动装配写出小词表；tags.toml 热加载后再写一次。"""
	exported = tmp_path / "FurryTerms.md"
	text = exported.read_text(encoding="utf-8")
	assert "兽人" in text
	assert "已收成简体" in text
	assert "新兽人别名" not in text

	vocab_path = tmp_path / "tags.toml"
	vocab_path.write_text(
		'[meta]\nschema = 2\nmatch = "casefold"\n\n'
		'[Furry]\ngroup = "species"\norder = 10\n'
		'aliases = ["兽人", "獸人", "新兽人别名"]\n',
		encoding="utf-8",
	)
	# conftest 把 sources.tags.get_vocabulary 换成了样例词表；
	# 热加载走 tag_service 持有的原函数。
	reloaded = tag_service.get_vocabulary()
	assert normalize("新兽人别名") in reloaded.alias_index

	updated = exported.read_text(encoding="utf-8")
	assert "新兽人别名" in updated
	assert "獸人" not in updated
	assert "\n## Furry\n" in updated
	assert "- 原文：" in updated


def test_export_skips_when_vocabulary_missing(
	monkeypatch: pytest.MonkeyPatch,
	caplog: pytest.LogCaptureFixture,
) -> None:
	def boom() -> Vocabulary:
		raise FileNotFoundError("data/tags.toml 不存在")

	monkeypatch.setattr(tag_service, "get_vocabulary", boom)
	with caplog.at_level(logging.WARNING, logger="services.tag_service"):
		assert tag_service.export_body_furry_terms() is None
	assert "正文小词表未导出" in caplog.text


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
	_isolated_store: UnknownTagStore,
	monkeypatch: pytest.MonkeyPatch,
	caplog: pytest.LogCaptureFixture,
) -> None:
	"""词表缺失 / 损坏不能连累留档表：跳过清理，启动照常；日志要带原因。"""
	canonicalize_tags(["未知A"])

	def boom() -> Vocabulary:
		raise tags_module.VocabularyLoadError("第 1093 行：[Incest] 重复声明")

	monkeypatch.setattr(tag_service, "get_vocabulary", boom)
	with caplog.at_level(logging.ERROR, logger="services.tag_service"):
		assert tag_service.purge_known_unknown_tags() == 0
	assert "第 1093 行：[Incest]" in caplog.text
	assert tag_service.unknown_tags() == {"未知A": 1}


def test_check_vocabulary_exits_on_invalid_vocabulary() -> None:
	"""启动自检：词表有 ERROR（如引用不存在的标签）直接退出并列出原因。"""
	vocab = Vocabulary({
		"meta": {"schema": 2, "match": "casefold"},
		"Bad": {"group": "act", "parents": ["不存在"]},
	})
	with pytest.raises(SystemExit) as excinfo:
		tag_service.check_vocabulary(vocab)
	message = str(excinfo.value)
	assert "标签词表有误" in message
	assert "未定义的标签" in message


def test_check_vocabulary_exits_with_load_error(
	monkeypatch: pytest.MonkeyPatch,
) -> None:
	"""启动自检：TOML 解析失败时 SystemExit 要带文件与定位信息。"""
	def boom() -> Vocabulary:
		raise tags_module.VocabularyLoadError(
			"标签词表 data/tags.toml 解析失败（第 1093 行，第 8 列）："
			"Cannot declare ('Incest',) twice"
		)

	monkeypatch.setattr(tag_service, "get_vocabulary", boom)
	with pytest.raises(SystemExit) as excinfo:
		tag_service.check_vocabulary()
	message = str(excinfo.value)
	assert "标签词表不可用" in message
	assert "第 1093 行" in message
	assert "Incest" in message


def test_check_vocabulary_tolerates_missing_file(
	monkeypatch: pytest.MonkeyPatch,
	caplog: pytest.LogCaptureFixture,
) -> None:
	"""词表不存在 ≠ 词表写坏：只 warning，不阻断最小启动。"""
	def boom() -> Vocabulary:
		raise FileNotFoundError("data/tags.toml 不存在")

	monkeypatch.setattr(tag_service, "get_vocabulary", boom)
	with caplog.at_level(logging.WARNING, logger="services.tag_service"):
		assert tag_service.check_vocabulary() is None
	assert "标签词表不存在" in caplog.text


def test_purge_known_unknown_tags_warns_when_vocabulary_missing(
	_isolated_store: UnknownTagStore,
	monkeypatch: pytest.MonkeyPatch,
	caplog: pytest.LogCaptureFixture,
) -> None:
	"""缺失词表跳过清理只打 warning（不是 ERROR），留档原样保留。"""
	canonicalize_tags(["未知A"])

	def boom() -> Vocabulary:
		raise FileNotFoundError("data/tags.toml 不存在")

	monkeypatch.setattr(tag_service, "get_vocabulary", boom)
	with caplog.at_level(logging.WARNING, logger="services.tag_service"):
		assert tag_service.purge_known_unknown_tags() == 0
	assert "标签词表不存在" in caplog.text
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


def test_vocabulary_hot_reload_purges_newly_known_unknown_tags(
	_isolated_store: UnknownTagStore, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
	"""词表热加载成功后：unknown_tags.json 里新词表已认识的写法自动销账。"""
	vocab_path = tmp_path / "tags.toml"
	base = (
		'[meta]\nschema = 2\nmatch = "casefold"\n\n'
		'[Furry]\ngroup = "species"\norder = 10\n')
	vocab_path.write_text(base, encoding="utf-8")
	monkeypatch.setattr(tags_module, "DEFAULT_PATH", vocab_path)
	tags_module.reset_vocabulary_cache()
	try:
		_isolated_store.record([
			(normalize("旧别名"), "旧别名"),
			(normalize("仍然未知"), "仍然未知"),
		])
		first = tag_service.get_vocabulary()
		assert set(tag_service.unknown_tags()) == {"旧别名", "仍然未知"}

		# 补上 aliases → 下一次 get_vocabulary() 热加载并触发清理
		vocab_path.write_text(base + 'aliases = ["旧别名"]\n', encoding="utf-8")
		reloaded = tag_service.get_vocabulary()

		assert reloaded is not first
		assert tag_service.unknown_tags() == {"仍然未知": 1}
	finally:
		tags_module.reset_vocabulary_cache()
