"""标签接线：sources 层发现未识别写法 → data/unknown_tags.json。

`sources.tags` 只留一个回调位（`set_unknown_recorder`），本模块负责把它接到
`storage.unknown_tags`。启动时调一次 `install_tag_archive()`，之后
`Novel/Series/Author.__post_init__` 规范化标签时就会自动留档——
业务代码、新来源都不用再接第二处。

装配时还会顺手清理旧留档：补完 `aliases` 的写法在下次启动就会被词表认出来，
`purge_known_unknown_tags()` 把它们自动销账，不用人工再 `forget` 一遍。
"""

from __future__ import annotations

import logging
from collections.abc import Iterable

from sources.tags import Vocabulary, get_vocabulary, normalize, set_unknown_recorder
from storage.unknown_tags import get_unknown_tags

logger = logging.getLogger(__name__)


def check_vocabulary(vocab: Vocabulary | None = None) -> Vocabulary | None:
	"""启动自检：词表写坏 / 有 ERROR 时直接 ``SystemExit``。

	TOML 语法错误（如 ``[Incest]`` 写了两遍）、表头重复、编码不对、别名撞车
	都在这里变成一条明确的启动失败，而不是让 `canonicalize_tags()` 静默降级成
	「保留原始写法」——那样标签会悄悄不生效，日志里只剩一条 warning。

	文件不存在是例外：它等价于「标签功能未启用」，只打 warning 并返回 ``None``，
	保持文档约定的最小启动（只填 `BOT_TOKEN` + `TEST_CHANNEL` 也能跑）。
	"""
	try:
		vocabulary = vocab if vocab is not None else get_vocabulary()
	except FileNotFoundError as exc:
		logger.warning("标签词表不存在，标签将原样保留：%s", exc)
		return None
	except Exception as exc:
		message = f"标签词表不可用，请修正后重启：\n{exc}"
		logger.error(message)
		raise SystemExit(message) from exc
	if vocabulary.errors:
		message = "标签词表有误，请修正后重启：\n- " + "\n- ".join(vocabulary.errors)
		logger.error(message)
		raise SystemExit(message)
	return vocabulary


def install_tag_archive() -> None:
	"""把未识别写法的留档接到 data/unknown_tags.json（进程启动调用一次）。

	装配后立即清理一次：词表已经认识的旧写法不再留在未识别表里。
	"""
	set_unknown_recorder(get_unknown_tags().record)
	removed = purge_known_unknown_tags()
	if removed:
		logger.info("未识别标签清理：词表已认识 %d 条，已销账", removed)


def purge_known_unknown_tags(vocab: Vocabulary | None = None) -> int:
	"""启动时清理：词表已经认识的写法从留档表移除，返回删掉的条数。

	留档的键是 ``sources.tags.normalize()`` 后的写法；补完 ``aliases`` 后重启，
	这些写法就会出现在 ``vocabulary.alias_index`` 里，不必再人工 ``forget``。
	species 别名自动扩展出的「人 / 兽人 / 獸人 / 獣人」写法同样在 ``alias_index`` 里，
	所以也会在启动时和普通别名一起销账。
	词表不可用（缺失 / 损坏）时跳过清理，不影响启动。
	"""
	store = get_unknown_tags()
	items = store.top(0)
	if not items:
		return 0
	try:
		vocabulary = vocab if vocab is not None else get_vocabulary()
	except FileNotFoundError as exc:
		logger.warning("标签词表不存在，跳过未识别标签清理：%s", exc)
		return 0
	except Exception as exc:
		# 启动流程应先调 check_vocabulary()；走到这里说明是运行期降级。
		# 日志带上具体原因（如重复表头 + 行号），不要只丢一个 traceback。
		logger.error("标签词表不可用，跳过未识别标签清理：%s", exc)
		logger.debug("标签词表加载失败详情", exc_info=True)
		return 0
	known = [
		str(item.get("text") or "")
		for item in items
		if normalize(str(item.get("text") or "")) in vocabulary.alias_index
	]
	return store.forget(known)


def unknown_tags(limit: int = 50) -> dict[str, int]:
	"""已留档的未识别标签：原样写法 → 作品数，按次数从多到少。"""
	return {str(item.text): int(item.count) for item in get_unknown_tags().top(limit)}


def clear_unknown_tags() -> int:
	"""清空未识别标签表（补完 aliases 后调用）；返回清掉的条数。"""
	return get_unknown_tags().clear()


def forget_unknown_tags(texts: Iterable[str]) -> int:
	"""按写法销账：补完 aliases 后精确删掉这些记录，返回删掉的条数。

	``texts`` 可以写原样写法（`unknown_tags()` 的键），也可以写归一后的写法。
	"""
	return get_unknown_tags().forget(texts)
