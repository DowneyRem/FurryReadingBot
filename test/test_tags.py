"""标签词表：归一 / 拆分 / 上级闭包 / 匹配与排序 / 校验。

两份词表各有一条守门用例：词表改坏（errors 非空）时 CI 直接红。
运行：python -m pytest test/test_tags.py -q
"""

from __future__ import annotations


import json
import logging
from collections.abc import Iterator
from pathlib import Path

import pytest

import sources.tags as tags_module
from sources.tags import (
	DEFAULT_PATH,
	Vocabulary,
	VocabularyLoadError,
	canonicalize_tags,
	display_tags,
	get_vocabulary,
	furry_race_hits,
	is_furry,
	load_vocabulary,
	normalize,
	set_unknown_recorder,
)
from storage.unknown_tags import UnknownTagStore

ROOT = Path(__file__).resolve().parent.parent
EXAMPLE_PATH = ROOT / "data.example" / "tags.toml"

# 最小词表：原子 / 复合 / 多级上级 / 跨组，够覆盖全部规则
BASE: dict = {
	"Gay": {"group": "orientation", "order": 20, "aliases": ["BL", "男同"]},
	"Furry": {"group": "species", "order": 10, "aliases": ["兽人", "獸人"]},
	"GayFurry": {
		"group": "orientation",
		"order": 30,
		"parts": ["Gay", "Furry"],
		"aliases": ["ケモホモ", "Gay Furry"],
	},
	"Transformation": {"group": "plot", "order": 50},
	"Transfur": {
		"group": "plot",
		"order": 60,
		"parents": ["Transformation", "Furry"],
		"aliases": ["兽化"],
	},
	"TransfurFurry": {"group": "plot", "order": 65, "parts": ["Transfur", "Furry"]},
	"R18": {"group": "rating", "order": 5, "aliases": ["R-18"]},
	"R18G": {"group": "rating", "order": 6, "parents": ["R18"], "aliases": ["R18-G"]},
	"SFW": {"group": "rating", "order": 4},
	"CBT": {"group": "act", "order": 70, "parents": ["R18G"], "aliases": ["虐屌"]},
}


def make_vocab(records: dict | None = None, **meta) -> Vocabulary:
	"""组一份词表：meta 默认 schema=2 / casefold，可按关键字覆盖。"""
	data: dict = {"meta": {"schema": 2, "match": "casefold"}}
	data["meta"].update(meta)
	data.update(BASE)
	data.update(records or {})
	return Vocabulary(data)


def errors_of(records: dict | None = None, **meta) -> list[str]:
	return make_vocab(records, **meta).errors


def has_error(errors: list[str], needle: str) -> bool:
	return any(needle in error for error in errors)


# ---------- 归一 ----------
def test_normalize_fullwidth_hash_and_case() -> None:
	assert normalize("Ｒ１８") == "r18"
	assert normalize("#Gay Furry") == "gay furry"
	assert normalize("  gay   furry  ") == "gay furry"
	assert normalize("獸人") == "獸人"  # 简繁不互转：要覆盖就写进 aliases


# ---------- 拆分与闭包 ----------
def test_compound_expands_parts_and_inherits_parents() -> None:
	vocab = make_vocab()
	assert vocab.resolve("GayFurry") == {"Gay", "Furry"}
	# parts 内的标签继续按自身规则解析，parents 会继承
	assert vocab.resolve("TransfurFurry") == {"Transfur", "Transformation", "Furry"}


def test_parts_can_print_self_with_print_true() -> None:
	vocab = make_vocab(
		{
			"GayFurry": {
				"group": "orientation",
				"order": 30,
				"parts": ["Gay", "Furry"],
				"print": True,
			}
		}
	)
	assert vocab.resolve("GayFurry") == {"GayFurry", "Gay", "Furry"}


def test_atomic_can_hide_self_with_print_false() -> None:
	vocab = make_vocab({"SFW": {"group": "rating", "order": 4, "print": False}})
	assert vocab.resolve("SFW") == set()


def test_atomic_tag_adds_parent_closure() -> None:
	vocab = make_vocab()
	assert vocab.resolve("CBT") == {"CBT", "R18G", "R18"}
	assert vocab.resolve("Transfur") == {"Transfur", "Transformation", "Furry"}


def test_parents_print_self_by_default() -> None:
	vocab = make_vocab(
		{"Hidden": {"group": "species", "order": 80, "parents": ["Furry"]}}
	)
	assert vocab.resolve("Hidden") == {"Hidden", "Furry"}


def test_parents_can_hide_self_with_print_false() -> None:
	vocab = make_vocab(
		{"Hidden": {"group": "species", "order": 80, "parents": ["Furry"], "print": False}}
	)
	assert vocab.resolve("Hidden") == {"Furry"}


def test_hidden_parent_is_transparent_for_child() -> None:
	vocab = make_vocab(
		{
			"Hidden": {"group": "species", "order": 80, "parents": ["Furry"], "print": False},
			"Child": {"group": "species", "order": 81, "parents": ["Hidden"]},
		}
	)
	assert vocab.resolve("Child") == {"Child", "Furry"}


def test_hidden_tag_as_part_inherits_parents() -> None:
	vocab = make_vocab(
		{
			"Hidden": {"group": "species", "order": 80, "parents": ["Furry"], "print": False},
			"Combo": {"group": "plot", "order": 81, "parts": ["Hidden"]},
		}
	)
	assert vocab.resolve("Combo") == {"Furry"}


def test_resolve_never_returns_compound_by_default() -> None:
	vocab = make_vocab()
	compounds = {
		name for name, rec in vocab.tags.items() if isinstance(rec, dict) and rec.get("parts")
	}
	for name in vocab.tags:
		assert not (vocab.resolve(name) & compounds)


# ---------- 匹配 ----------
def test_space_alias_matches_as_single_piece() -> None:
	"""不含 / 时整串匹配（带空格的别名仍可用）。"""
	vocab = make_vocab()
	assert vocab.resolve_one("Gay Furry") == ["GayFurry"]
	assert vocab.resolve_one("ケモホモ") == ["GayFurry"]


def test_resolve_one_splits_only_on_slash() -> None:
	"""只按 / 拆分；逗号等其它字符不拆。"""
	vocab = make_vocab()
	assert vocab.resolve_one("gay/furry") == ["Gay", "Furry"]
	assert vocab.resolve_one("gay/gay") == ["Gay"]  # 重复段去重
	# 逗号不是分隔符：整串不在词表 → 未命中
	assert vocab.resolve_one("R18,獸人") is None


def test_species_alias_gets_person_suffix_variants() -> None:
	"""species 别名自动扩展类人写法：熊 / 熊人 / 熊兽人 / 熊獸人 / 熊獣人 都解析成 Bear。"""
	vocab = make_vocab(
		{
			"Bear": {
				"group": "species",
				"order": 30,
				"parents": ["Furry"],
				"aliases": ["熊"],
			},
			"Cat": {
				"group": "species",
				"order": 31,
				"parents": ["Furry"],
				"aliases": ["猫人"],
			},
			"Wolf": {
				"group": "species",
				"order": 32,
				"parents": ["Furry"],
				"aliases": ["狼"],
			},
			"WereWolf": {
				"group": "species",
				"order": 33,
				"parents": ["Wolf"],
				"aliases": ["狼人"],
			},
			"DevilKing": {"group": "job", "order": 40, "aliases": ["魔王"]},
		}
	)
	for raw in ("熊", "熊人", "熊兽人", "熊獸人", "熊獣人"):
		assert vocab.resolve_one(raw) == ["Bear"], raw
		assert "Furry" in vocab.resolve("Bear"), raw
	# 已经以「人」结尾的别名不再追加后缀
	assert vocab.resolve_one("猫人") == ["Cat"]
	assert vocab.resolve_one("猫人人") is None
	assert vocab.resolve_one("猫人兽人") is None
	# 显式别名优先于自动扩展：「狼人」是 WereWolf，不是 Wolf + 人
	assert vocab.resolve_one("狼人") == ["WereWolf"]
	# 只有 species 组自动扩展
	assert vocab.resolve_one("魔王人") is None
	assert vocab.resolve_one("魔王兽人") is None


def test_slash_tags_split_directly_without_whole_priority() -> None:
	"""按 / 直接拆分、片段独立匹配；不做整串优先。"""
	vocab = make_vocab()
	# 全部命中
	assert vocab.resolve_one("gay/furry") == ["Gay", "Furry"]
	# 部分命中：已知片段仍返回，不再因未知片段整串失败
	assert vocab.resolve_one("gay/完全未知") == ["Gay"]
	# 全部未知
	assert vocab.resolve_one("完全未知A/完全未知B") is None


def test_resolve_all_slash_partial_match_and_piece_residual() -> None:
	"""按 / 拆：命中片段进规范集，未命中片段各自进 residual。"""
	vocab = make_vocab()
	tokens, rest = vocab.resolve_all(["gay/完全未知", "内射/中出"])
	assert tokens == ["Gay"]
	assert rest == ["完全未知", "内射", "中出"]


def test_resolve_all_sorts_by_group_then_order() -> None:
	vocab = make_vocab()
	tokens, rest = vocab.resolve_all(["cbt", "gay furry"])
	assert tokens == ["Gay", "Furry", "R18", "R18G", "CBT"]
	assert rest == []


def test_resolve_all_keeps_residual_separately() -> None:
	vocab = make_vocab()
	tokens, rest = vocab.resolve_all(["兽化", "完全未知", ""])
	assert tokens == ["Furry", "Transformation", "Transfur"]
	assert rest == ["完全未知"]


# ---------- 缓存安全 ----------
def test_resolve_returns_a_copy() -> None:
	"""返回的是副本：调用方改返回值不能污染内部缓存。"""
	vocab = make_vocab()
	tokens = vocab.resolve("CBT")
	tokens.add("HACKED")
	assert vocab.resolve("CBT") == {"CBT", "R18G", "R18"}


def test_recursion_does_not_poison_cache() -> None:
	"""递归中途（带防环栈）的局部结果不能写进缓存。

	旧实现会把 `_resolve(..., stack)` 的截断结果永久缓存下来，
	之后所有 resolve("GayFurry") 都少一个 Furry。
	"""
	vocab = make_vocab()
	assert vocab._resolve("GayFurry", ("Furry",)) == {"Gay"}
	assert vocab.resolve("GayFurry") == {"Gay", "Furry"}


def test_recursion_does_not_poison_cache_for_compound_with_parents() -> None:
	vocab = make_vocab()
	vocab._resolve("TransfurFurry", ("Furry",))
	assert vocab.resolve("TransfurFurry") == {"Transfur", "Transformation", "Furry"}


def test_invalid_record_does_not_crash_resolve() -> None:
	"""结构非法的记录只报 ERROR，解析路径不能抛 AttributeError。"""
	vocab = Vocabulary(
		{"meta": {"schema": 2, "match": "casefold"}, "Bad": "oops"}
	)
	assert vocab.errors
	assert vocab.resolve("Bad") == set()
	assert vocab.resolve_one("bad") is None


# ---------- 进程内入口与未识别标签 ----------
@pytest.fixture(autouse=True)
def _isolated_unknown_store(tmp_path: Path) -> Iterator[UnknownTagStore]:
	"""未识别标签的留档：每条用例换成临时表，绝不写仓库里的 data/。"""
	store = UnknownTagStore(tmp_path / "unknown_tags.json")
	set_unknown_recorder(store.record)
	try:
		yield store
	finally:
		set_unknown_recorder(None)


def archived(store: UnknownTagStore) -> dict[str, int]:
	"""留档表 → {原样写法: 作品数}。"""
	return {str(item.text): int(item.count) for item in store.top(0)}


def test_display_tags_orders_and_limits() -> None:
	vocab = make_vocab()
	assert display_tags(["cbt"], vocab=vocab) == ["R18", "R18G", "CBT"]
	assert display_tags(["cbt"], vocab=vocab, limit=None) == ["R18", "R18G", "CBT"]
	assert display_tags(["cbt", "gay furry"], vocab=vocab, limit=2) == ["Gay", "Furry"]
	assert display_tags(None, vocab=vocab) == []


def test_display_tags_keeps_unknown_tags() -> None:
	"""未识别的写法原样追加在规范标签之后。"""
	vocab = make_vocab()
	assert display_tags(["cbt", "完全未知"], vocab=vocab) == [
		"R18", "R18G", "CBT", "完全未知"]
	# 去前导 # / 全角归一是展示需要，大小写保持来源原样
	assert display_tags(["＃NewTag", "#Other"], vocab=vocab) == ["NewTag", "Other"]
	# 同一次调用里重复（含仅大小写不同）的写法只出现一次
	assert display_tags(["Foo", "foo", "FOO"], vocab=vocab) == ["Foo"]


def test_display_tags_limit_only_caps_canonical() -> None:
	"""limit 只管规范标签：未识别写法不被截掉，否则永远看不到该补什么。"""
	vocab = make_vocab()
	assert display_tags(["cbt", "gay furry", "未知"], vocab=vocab, limit=2) == [
		"Gay", "Furry", "未知"]


def test_rating_exclusion_drops_sfw() -> None:
	"""评级互斥：R18 / R18G 命中时丢掉 SFW；只有 SFW 时保留。"""
	vocab = make_vocab()
	assert display_tags(["SFW"], vocab=vocab) == ["SFW"]
	assert display_tags(["SFW", "R18"], vocab=vocab) == ["R18"]
	assert display_tags(["SFW", "R18G"], vocab=vocab) == ["R18", "R18G"]
	# 未识别写法不受影响；先互斥再截断，SFW 不会白占一个名额
	assert display_tags(["SFW", "R18", "完全未知"], vocab=vocab) == ["R18", "完全未知"]
	assert display_tags(["SFW", "gay furry", "R18"], vocab=vocab, limit=1) == ["Gay"]


def test_unknown_tags_are_logged(caplog: pytest.LogCaptureFixture) -> None:
	vocab = make_vocab()
	with caplog.at_level(logging.DEBUG, logger="sources.tags"):
		display_tags(["兽化", "未知A"], vocab=vocab)
	assert "未知A" in caplog.text


def test_resolve_all_records_by_default(
	_isolated_unknown_store: UnknownTagStore,
) -> None:
	"""留档发生在解析出口：调用方只要解析过，就不会漏记。"""
	vocab = make_vocab()
	tokens, residual = vocab.resolve_all(["兽化", "完全未知"])
	assert tokens == ["Furry", "Transformation", "Transfur"]
	assert residual == ["完全未知"]
	assert archived(_isolated_unknown_store) == {"完全未知": 1}

	# resolve() 仍不写盘：入参是规范名，不命中属于调用方写错名
	assert vocab.resolve("完全未知") == set()
	assert archived(_isolated_unknown_store) == {"完全未知": 1}


def test_slash_unknown_pieces_are_recorded_separately(
	_isolated_unknown_store: UnknownTagStore,
) -> None:
	"""含 / 的未知片段按拆分后的写法分别留档，不记整串。"""
	vocab = make_vocab()
	tokens, residual = vocab.resolve_all(["gay/内射/中出"])
	assert tokens == ["Gay"]
	assert residual == ["内射", "中出"]
	assert archived(_isolated_unknown_store) == {"内射": 1, "中出": 1}
	# 同一次调用内重复片段只记一次
	vocab.resolve_all(["内射/中出/内射"])
	assert archived(_isolated_unknown_store) == {"内射": 2, "中出": 2}


def test_resolve_all_can_skip_recording(
	_isolated_unknown_store: UnknownTagStore,
) -> None:
	"""`record=False` 只解析不留档（试规则 / 单测）。"""
	vocab = make_vocab()
	vocab.resolve_all(["完全未知"], record=False)
	assert archived(_isolated_unknown_store) == {}


def test_resolve_unknown_name_logs_without_recording(
	_isolated_unknown_store: UnknownTagStore, caplog: pytest.LogCaptureFixture
) -> None:
	"""规范名不命中只提示调用方写错了，不算「来源写法」，不进未识别表。"""
	vocab = make_vocab()
	with caplog.at_level(logging.DEBUG, logger="sources.tags"):
		assert vocab.resolve("NoSuchTag") == set()
	assert "NoSuchTag" in caplog.text
	assert archived(_isolated_unknown_store) == {}


# ---------- 入口规范化 ----------
def test_canonicalize_tags_normalizes_source_spellings() -> None:
	"""模型层入口：来源写法 → 规范名 + 未识别写法原样保留。"""
	assert canonicalize_tags(["兽人", "ケモホモ", "原创"]) == ["Gay", "Furry", "原创"]


def test_canonicalize_tags_is_idempotent() -> None:
	assert canonicalize_tags(["Furry"]) == ["Furry"]


def test_canonicalize_tags_skips_empty_values() -> None:
	assert canonicalize_tags(None) == []
	assert canonicalize_tags(["", "   "]) == []


def test_canonicalize_tags_degrades_when_vocabulary_unavailable(
	monkeypatch: pytest.MonkeyPatch,
) -> None:
	"""词表缺失 / 出错时不能阻断抓取：原样返回并打 warning。"""

	def boom() -> Vocabulary:
		raise FileNotFoundError("data/tags.toml 不存在")

	monkeypatch.setattr(tags_module, "get_vocabulary", boom)
	assert canonicalize_tags(["兽人", "原创"]) == ["兽人", "原创"]


# ---------- 兽人判定 ----------
def test_is_furry_requires_furry_tag() -> None:
	"""判定只认 #Furry：Human / NonHuman / DemiHuman 同属 species 组但不算。"""
	assert is_furry(["Furry", "R18"])
	assert is_furry(["Furry", "Human"])  # 同时出现 #Furry 仍按兽人处理
	assert not is_furry(["Human", "NonHuman", "DemiHuman"])
	assert not is_furry(["Original", "R18"])
	assert not is_furry(None)
	assert not is_furry([])


def test_is_furry_uses_parents_closure_for_species_subtags() -> None:
	"""兽人子类规范输出一定带 #Furry：只给规范名也算兽人。"""
	vocab = make_vocab(
		{
			"Human": {"group": "species", "order": 20},
			"Bear": {"group": "species", "order": 30, "parents": ["Furry"]},
		}
	)
	assert "Furry" in vocab.resolve("Bear")
	assert is_furry(["Bear"], vocab=vocab)
	assert not is_furry(["Human"], vocab=vocab)


def _race_vocab() -> Vocabulary:
	"""龙 / 狼 / 虎鲸，用来锁种族子串补判；兽人同义词和人类不该算种族。"""
	return Vocabulary(
		{
			"meta": {"schema": 2, "match": "casefold"},
			"Furry": {
				"group": "species",
				"order": 10,
				"aliases": ["兽人", "獣"],
			},
			"FurryNovel": {
				"group": "species",
				"order": 11,
				"parts": ["Furry"],
				"print": False,
				"aliases": ["兽人小说"],
			},
			"Human": {
				"group": "species",
				"order": 20,
				"aliases": ["人类", "人類"],
			},
			"Wolf": {
				"group": "species",
				"order": 30,
				"parents": ["Furry"],
				"aliases": ["狼"],
			},
			"Dragon": {
				"group": "species",
				"order": 40,
				"parents": ["Furry"],
				"aliases": ["龙", "龍"],
			},
			"AnthroDragon": {
				"group": "species",
				"order": 41,
				"parents": ["Dragon"],
				"print": False,
				"aliases": ["龙人"],
			},
			"Tiger": {
				"group": "species",
				"order": 50,
				"parents": ["Furry"],
				"aliases": ["虎"],
			},
			"Whale": {
				"group": "species",
				"order": 60,
				"parents": ["Furry"],
				"aliases": ["鲸"],
			},
			"Orca": {
				"group": "species",
				"order": 61,
				"parents": ["Whale"],
				"aliases": ["虎鲸"],
			},
			"Cat": {
				"group": "species",
				"order": 70,
				"parents": ["Furry"],
				"aliases": ["猫", "cat"],
			},
		}
	)


def test_is_furry_counts_race_substrings_when_exact_match_fails() -> None:
	"""精确匹配失败时：种族别名出现多次才算兽人。单次、人类、兽人同义词都不算。"""
	vocab = _race_vocab()
	kwargs = {"vocab": vocab, "count_race_substrings": True}
	assert is_furry(["雷狼龙", "火龙", "灭尽龙"], **kwargs)
	assert is_furry(["#火龙", "＃灭尽龙"], **kwargs)
	assert is_furry(["雷狼龙"], **kwargs)  # 同一标签里同时有狼和龙
	assert is_furry(["龙龙"], **kwargs)  # 同一别名出现多次
	assert not is_furry(["火龙"], **kwargs)
	assert not is_furry(["猫娘"], **kwargs)
	assert not is_furry(["龙人"], **kwargs)  # 龙人是更长的种族写法，只计一次
	assert not is_furry(["虎鲸"], **kwargs)  # 不拆成虎 + 鲸
	assert is_furry(["虎鲸", "火龙"], **kwargs)
	assert not is_furry(["人类", "校园"], **kwargs)
	assert not is_furry(["兽人小说同人", "獣控"], **kwargs)
	# 作者申请那条路径不合计子串，避免多部作品的标签被加成
	assert not is_furry(["雷狼龙", "火龙", "灭尽龙"], vocab=vocab)
	assert is_furry(["Dragon"], vocab=vocab)
	assert not is_furry(["Human"], vocab=vocab)
	# 短英文别名不参与子串，避免 cat 命中 Category
	assert "cat" not in vocab.furry_race_needles()
	assert furry_race_hits(["Category", "Catch"], vocab) == 0


def test_is_furry_degrades_when_vocabulary_unavailable(
	monkeypatch: pytest.MonkeyPatch,
) -> None:
	"""词表不可用时只认显式 #Furry：不能把所有标签都当成兽人。"""

	def boom() -> Vocabulary:
		raise FileNotFoundError("data/tags.toml 不存在")

	monkeypatch.setattr(tags_module, "get_vocabulary", boom)
	assert is_furry(["Furry"])
	assert not is_furry(["Bear"])


def test_species_human_variants_are_not_furry() -> None:
	"""Human / NonHuman / DemiHuman 的来源写法规范后都不带 #Furry。"""
	vocab = make_vocab(
		{
			"Human": {
				"group": "species",
				"order": 20,
				"aliases": ["人类", "人類", "人間"],
			},
			"NonHuman": {
				"group": "species",
				"order": 21,
				"aliases": ["人外", "Non-human"],
			},
			"DemiHuman": {
				"group": "species",
				"order": 22,
				"aliases": ["亞人", "亜人", "Demi-human"],
			},
		}
	)
	for raw in ("Human", "NonHuman", "DemiHuman", "人类", "人外", "亞人"):
		names, rest = vocab.resolve_all([raw], record=False)
		assert rest == [], raw
		assert "Furry" not in names, (raw, names)
		assert not is_furry(names, vocab=vocab), (raw, names)


def test_species_furry_variants_are_furry() -> None:
	"""Furry / 兽人 / 熊 规范后都带 #Furry。"""
	vocab = make_vocab(
		{
			"Bear": {
				"group": "species",
				"order": 30,
				"parents": ["Furry"],
				"aliases": ["熊"],
			},
		}
	)
	for raw in ("Furry", "兽人", "熊"):
		names, rest = vocab.resolve_all([raw], record=False)
		assert rest == [], raw
		assert "Furry" in names, (raw, names)
		assert is_furry(names, vocab=vocab), (raw, names)


def test_unknown_tags_are_not_auto_pruned(
	_isolated_unknown_store: UnknownTagStore,
) -> None:
	"""没人工判断过的写法不能自动消失：只有显式 prune() 才裁。"""
	store = _isolated_unknown_store
	store.record((f"tag{i}", f"Tag{i}") for i in range(600))
	assert len(store.top(0)) == 600

	assert store.prune(10) == 590
	assert len(store.top(0)) == 10


def test_unknown_tags_are_persisted(
	_isolated_unknown_store: UnknownTagStore,
) -> None:
	"""未识别标签要落盘：键是归一写法，text 保留原样，次数累加。"""
	vocab = make_vocab()
	display_tags(["兽化", "未知A", "未知B"], vocab=vocab)
	display_tags(["未知A", "未知a"], vocab=vocab)

	payload = json.loads(
		_isolated_unknown_store.path.read_text(encoding="utf-8"))
	rows = {key: (row["text"], row["count"]) for key, row in payload["tags"].items()}
	# 同一次调用内去重：count 是「带这个写法的作品数」，不是原始串出现次数
	assert rows == {"未知a": ("未知A", 2), "未知b": ("未知B", 1)}
	assert set(payload["tags"]["未知a"]) == {
		"text", "count", "first_seen", "last_seen"}

	# 读接口按次数降序
	assert archived(_isolated_unknown_store) == {"未知A": 2, "未知B": 1}

	# 重启后还在：新实例读同一个文件
	reloaded = UnknownTagStore(_isolated_unknown_store.path)
	assert [(item.text, item.count) for item in reloaded.top()] == [
		("未知A", 2), ("未知B", 1)]

	assert _isolated_unknown_store.clear() == 2
	assert archived(_isolated_unknown_store) == {}
	assert json.loads(
		_isolated_unknown_store.path.read_text(encoding="utf-8"))["tags"] == {}


def test_unknown_tags_can_skip_recording(
	_isolated_unknown_store: UnknownTagStore,
) -> None:
	"""`record=False` 只展示不记账（离线预览 / 测试用）。"""
	assert display_tags(["未知"], vocab=make_vocab(), record=False) == ["未知"]
	assert archived(_isolated_unknown_store) == {}


def test_unknown_tags_write_failure_keeps_display(
	_isolated_unknown_store: UnknownTagStore, monkeypatch: pytest.MonkeyPatch
) -> None:
	"""落盘失败不能影响展示：磁盘满 / 权限不对只打 warning。"""

	def boom(_entries):  # 只为触发异常，参数不用
		raise OSError("disk full")

	monkeypatch.setattr(_isolated_unknown_store, "record", boom)
	set_unknown_recorder(_isolated_unknown_store.record)   # 重新绑定成会抛异常的实现
	assert display_tags(["未知"], vocab=make_vocab()) == ["未知"]
	assert archived(_isolated_unknown_store) == {}


def test_get_vocabulary_loads_file_once(monkeypatch: pytest.MonkeyPatch) -> None:
	"""文件没变时复用缓存：两次调用只 load 一次（每次都只做 stat）。"""
	if not DEFAULT_PATH.exists():
		pytest.skip(f"词表不存在：{DEFAULT_PATH}")
	calls: list[str | Path | None] = []
	real = tags_module.load_vocabulary

	def fake_load(path: str | Path | None = None) -> Vocabulary:
		calls.append(path)
		return real(path)

	monkeypatch.setattr(tags_module, "load_vocabulary", fake_load)
	get_vocabulary.cache_clear()
	try:
		first = get_vocabulary()
		second = get_vocabulary()
	finally:
		get_vocabulary.cache_clear()
	assert first is second
	assert len(calls) == 1
	assert not first.errors


def test_get_vocabulary_reloads_when_file_changes(
	tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
	"""tags.toml 变了：下一次 get_vocabulary() 自动热加载成新词表。"""
	path = tmp_path / "tags.toml"
	path.write_text(
		'[meta]\nschema = 2\nmatch = "casefold"\n\n'
		'[Furry]\ngroup = "species"\norder = 10\n',
		encoding="utf-8")
	monkeypatch.setattr(tags_module, "DEFAULT_PATH", path)
	tags_module.reset_vocabulary_cache()
	try:
		first = get_vocabulary()
		assert get_vocabulary() is first

		path.write_text(
			'[meta]\nschema = 2\nmatch = "casefold"\n\n'
			'[Furry]\ngroup = "species"\norder = 10\naliases = ["新兽人别名"]\n',
			encoding="utf-8")
		reloaded = get_vocabulary()
		assert reloaded is not first
		assert "新兽人别名" in reloaded.alias_index
	finally:
		tags_module.reset_vocabulary_cache()


def test_get_vocabulary_keeps_old_when_reload_fails(
	tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
	"""热加载读到坏词表：保留旧词表并记 ERROR，同一份坏文件不重复重试；修好后能再加载。"""
	path = tmp_path / "tags.toml"
	valid = (
		'[meta]\nschema = 2\nmatch = "casefold"\n\n'
		'[Furry]\ngroup = "species"\norder = 10\n')
	path.write_text(valid, encoding="utf-8")
	monkeypatch.setattr(tags_module, "DEFAULT_PATH", path)
	tags_module.reset_vocabulary_cache()
	try:
		first = get_vocabulary()

		path.write_text("[Furry\nbroken = ", encoding="utf-8")
		with caplog.at_level(logging.ERROR, logger="sources.tags"):
			assert get_vocabulary() is first
			assert get_vocabulary() is first
		assert caplog.text.count("标签词表加载失败") == 1

		path.write_text(
			valid + '\n[Bear]\ngroup = "species"\norder = 20\nparents = ["Furry"]\n',
			encoding="utf-8")
		fixed = get_vocabulary()
		assert fixed is not first
		assert "Bear" in fixed.tags
	finally:
		tags_module.reset_vocabulary_cache()


# ---------- 校验：ERROR ----------
def test_alias_conflict_is_error() -> None:
	errors = errors_of({"Other": {"group": "act", "order": 80, "aliases": ["男同"]}})
	assert has_error(errors, "别名冲突")


def test_parts_and_parents_are_exclusive() -> None:
	errors = errors_of(
		{"Both": {"group": "act", "order": 80, "parts": ["Gay"], "parents": ["Furry"]}}
	)
	assert has_error(errors, "互斥")


@pytest.mark.parametrize("flag", [True, False])
def test_print_on_parts_is_allowed(flag: bool) -> None:
	errors = errors_of(
		{"Good": {"group": "plot", "order": 80, "parts": ["Gay", "Furry"], "print": flag}}
	)
	assert not has_error(errors, "print")


@pytest.mark.parametrize("flag", [True, False])
def test_print_on_atomic_is_allowed(flag: bool) -> None:
	errors = errors_of({"Good": {"group": "act", "order": 80, "print": flag}})
	assert not has_error(errors, "print")


def test_print_must_be_bool() -> None:
	errors = errors_of(
		{"Bad": {"group": "act", "order": 80, "parents": ["Furry"], "print": "false"}}
	)
	assert has_error(errors, "必须是布尔值")


@pytest.mark.parametrize("flag", [True, False])
def test_print_on_parents_is_allowed(flag: bool) -> None:
	errors = errors_of(
		{"Good": {"group": "act", "order": 80, "parents": ["Furry"], "print": flag}}
	)
	assert not has_error(errors, "print")


def test_undefined_reference_is_error() -> None:
	errors = errors_of({"Broken": {"group": "act", "order": 80, "parents": ["不存在"]}})
	assert has_error(errors, "未定义的标签")


def test_self_reference_is_error() -> None:
	errors = errors_of({"Loop": {"group": "act", "order": 80, "parents": ["Loop"]}})
	assert has_error(errors, "不能引用自己")


def test_parent_must_be_atomic() -> None:
	errors = errors_of({"Child": {"group": "act", "order": 80, "parents": ["GayFurry"]}})
	assert has_error(errors, "上级必须是原子标签")


def test_nested_parts_is_error() -> None:
	errors = errors_of({"Outer": {"group": "act", "order": 80, "parts": ["GayFurry", "Furry"]}})
	assert has_error(errors, "parts 不支持嵌套")


def test_cycle_is_error() -> None:
	errors = errors_of(
		{
			"Alpha": {"group": "act", "order": 80, "parts": ["Beta"]},
			"Beta": {"group": "act", "order": 81, "parts": ["Alpha"]},
		}
	)
	assert has_error(errors, "循环")


def test_casefold_duplicate_name_is_error() -> None:
	errors = errors_of({"gay": {"group": "act", "order": 80}})
	assert has_error(errors, "大小写")


def test_order_must_be_int() -> None:
	errors = errors_of({"Bad": {"group": "act", "order": "80"}})
	assert has_error(errors, "order")


def test_unsupported_schema_is_error() -> None:
	errors = errors_of(schema=1)
	assert has_error(errors, "meta.schema")


def test_bad_match_is_error() -> None:
	errors = errors_of(match="lower")
	assert has_error(errors, "meta.match")


# ---------- 校验：WARN ----------
def test_alias_equal_to_name_warns() -> None:
	vocab = make_vocab({"Dup": {"group": "act", "order": 80, "aliases": ["Dup"]}})
	assert any("不必把规范名自己写进" in warning for warning in vocab.warnings)


def test_lowercase_name_outside_lang_group_warns() -> None:
	vocab = make_vocab({"lower": {"group": "act", "order": 80}})
	assert any("PascalCase" in warning for warning in vocab.warnings)


def test_lowercase_name_in_lang_group_is_fine() -> None:
	vocab = make_vocab({"zh": {"group": "lang", "order": 80}})
	assert not any("PascalCase" in warning for warning in vocab.warnings)


def test_duplicate_aliases_warn_with_the_alias_name() -> None:
	"""「骨科, 骨科」这种重复要指名到具体写法，不能只说「有重复」。"""
	vocab = make_vocab(
		{"Dup": {"group": "act", "order": 80, "aliases": ["骨科", "骨科"]}}
	)
	assert any(
		"骨科" in warning and "重复" in warning for warning in vocab.warnings
	)


# ---------- 加载错误：定位信息 ----------
def test_load_vocabulary_reports_duplicate_table_headers(tmp_path: Path) -> None:
	"""重复表头要把两处行号都报出来，而不是只丢 tomllib 的原文。"""
	path = tmp_path / "tags.toml"
	path.write_text(
		'[meta]\nschema = 2\n\n[Incest]\ngroup = "act"\n\n[Incest]\ngroup = "act"\n',
		encoding="utf-8",
	)
	with pytest.raises(VocabularyLoadError) as excinfo:
		load_vocabulary(path)
	message = str(excinfo.value)
	assert str(path) in message
	assert "[Incest]" in message
	assert "第 4 行" in message and "第 7 行" in message
	assert "同一张表只能声明一次" in message


def test_load_vocabulary_reports_syntax_error_with_source_line(
	tmp_path: Path,
) -> None:
	path = tmp_path / "tags.toml"
	path.write_text("[meta]\nschema = \n", encoding="utf-8")
	with pytest.raises(VocabularyLoadError) as excinfo:
		load_vocabulary(path)
	message = str(excinfo.value)
	assert "解析失败" in message
	assert "第 2 行" in message
	assert "schema =" in message


def test_load_vocabulary_accepts_utf8_bom(tmp_path: Path) -> None:
	"""Windows 记事本可能带 BOM：归一后再解析，不因此拒载。"""
	path = tmp_path / "tags.toml"
	path.write_text("\ufeff[meta]\nschema = 2\n", encoding="utf-8")
	vocab = load_vocabulary(path)
	assert vocab.meta["schema"] == 2
	assert vocab.errors == []


# ---------- 文档示例（对真词表跑一遍，防止文档与实现漂移） ----------
_COMMON_DEMOS: dict[str, list[str] | None] = {
	"ケモホモ": ["Gay", "Furry"],
	"gay/furry": ["Gay", "Furry"],
	"GAYFURRY": ["Gay", "Furry"],
	"Ｒ１８": ["R18"],
	"r-18": ["R18"],
	"兽人": ["Furry"],
	"獸人": ["Furry"],
	"完全未知": None,
}
# 生产词表：Transformation print=false；示例词表没有隐藏 Transformation
# 生产词表的 CBT 只挂在 R18G 下，且 R18G 当前不继承 R18；示例词表的 CBT 还挂了 BDSM
# 空格写法 `Gay Furry` 只在生产词表有别名；样例词表属于公开仓库，保持原样不改。
PRODUCTION_DEMOS = {
	**_COMMON_DEMOS,
	"Gay Furry": ["Gay", "Furry"],
	"兽化": ["Furry", "Transfur"],
	"CBT": ["R18G", "CBT"],
	# species 别名自动扩展类人写法（熊 → Bear；熊猫 → Panda）
	"熊人": ["Furry", "Bear"],
	"熊兽人": ["Furry", "Bear"],
	"熊獸人": ["Furry", "Bear"],
	"熊獣人": ["Furry", "Bear"],
	"熊猫人": ["Furry", "Panda"],
}
EXAMPLE_DEMOS = {
	**_COMMON_DEMOS,
	"兽化": ["Furry", "Transformation", "Transfur"],
	"CBT": ["R18", "R18G", "BDSM", "CBT"],
}


@pytest.mark.parametrize(
	("path", "demos"),
	[(DEFAULT_PATH, PRODUCTION_DEMOS), (EXAMPLE_PATH, EXAMPLE_DEMOS)],
	ids=["data/tags.toml", "data.example/tags.toml"],
)
def test_documented_examples(
	path: Path, demos: dict[str, list[str] | None]
) -> None:
	"""docs/08 里的解析示例必须与真词表一致。"""
	if not path.exists():
		pytest.skip(f"词表不存在：{path}")
	vocab = load_vocabulary(path)
	for raw, expected in demos.items():
		tokens, rest = vocab.resolve_all([raw])
		if expected is None:
			assert tokens == [] and rest == [raw], raw
		else:
			assert tokens == expected, raw
			assert rest == [], raw


# ---------- 词表守门 ----------
@pytest.mark.parametrize(
	"path",
	[DEFAULT_PATH, EXAMPLE_PATH],
	ids=["data/tags.toml", "data.example/tags.toml"],
)
def test_shipped_vocabulary_has_no_errors(path: Path) -> None:
	if not path.exists():
		pytest.skip(f"词表不存在：{path}")
	vocab = load_vocabulary(path)
	assert vocab.errors == []
	assert vocab.tags


NON_FURRY_SPECIES = frozenset({"Human", "NonHuman", "DemiHuman"})


def test_species_group_follows_furry_rule() -> None:
	"""species 组守门（默认词表 data/tags.toml）：只有 Human/NonHuman/DemiHuman 不属于兽人，其余必须带 #Furry。

	防止新增物种节点时漏挂 parents（作品是兽人却没有 #Furry），
	也防止把 Human/NonHuman/DemiHuman 误判成兽人。
	"""
	path = DEFAULT_PATH
	if not path.exists():
		pytest.skip(f"词表不存在：{path}")
	vocab = load_vocabulary(path)
	species = [
		name for name, rec in vocab.tags.items()
		if isinstance(rec, dict) and rec.get("group") == "species"
	]
	assert species
	for name in species:
		resolved = vocab.resolve(name)
		if name in NON_FURRY_SPECIES:
			assert "Furry" not in resolved, f"{name} 不属于兽人，不能带 #Furry"
		else:
			assert "Furry" in resolved, f"{name} 是兽人标签，规范输出必须带 #Furry"


def test_load_vocabulary_missing_file_raises(tmp_path: Path) -> None:
	with pytest.raises(FileNotFoundError):
		load_vocabulary(tmp_path / "nope.toml")
