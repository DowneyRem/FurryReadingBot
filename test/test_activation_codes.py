"""storage.activation_codes：生成 / 规范化 / 一次占用 / 作废 / 统计。

运行（在项目根目录）:
	.venv\\Scripts\\python.exe -m pytest test/test_activation_codes.py -q
"""

from __future__ import annotations

import json
import logging
from datetime import datetime, timezone

from storage.activation_codes import (
	ALPHABET,
	PLAN_LIFETIME,
	STATUS_REVOKED,
	STATUS_UNUSED,
	STATUS_USED,
	ActivationCodeStore,
	generate_code,
	normalize_code,
)

NOW = datetime(2026, 12, 20, 0, 0, 0, tzinfo=timezone.utc)
EXPIRES = datetime(2027, 1, 20, 0, 0, 0, tzinfo=timezone.utc)


def _store(tmp_path) -> ActivationCodeStore:
	return ActivationCodeStore(path=tmp_path / "activation_codes.json")


def test_generate_code_uses_alphabet_without_confusing_chars() -> None:
	codes = [generate_code() for _ in range(200)]

	assert len(set(codes)) == len(codes)
	for code in codes:
		chars = code.replace("-", "")
		# 默认 5 组 × 4 = 20 字符
		assert len(chars) == 20
		assert len(code.split("-")) == 5
		assert set(chars) <= set(ALPHABET)
		# 0 / O / 1 / I 都不在字符集里，用户好抄
		assert not (set(chars) & set("0O1I"))


def test_generate_stores_unused_codes_with_plan(tmp_path) -> None:
	store = _store(tmp_path)

	codes = store.generate(3, 2, order_no="order-1")

	assert len(codes) == 2
	record = store.lookup(codes[0])
	assert record.status == STATUS_UNUSED
	assert record.plan_months == 3
	assert record.tg_user_id == ""
	assert record.activated_at == ""
	assert record.expires_at == ""
	assert record.order_no == "order-1"
	assert record.created_at
	raw = json.loads(store.path.read_text(encoding="utf-8"))
	assert set(raw["codes"]) == set(codes)


def test_generate_codes_are_unique_and_persist(tmp_path) -> None:
	store = _store(tmp_path)

	codes = store.generate(1, 20)

	assert len(set(codes)) == 20
	other = ActivationCodeStore(path=store.path)
	assert all(other.lookup(code) is not None for code in codes)


def test_generate_rejects_bad_arguments(tmp_path) -> None:
	store = _store(tmp_path)

	for months, count in ((0, 1), (-2, 1), (1, 0), (1, -1)):
		try:
			store.generate(months, count)
		except ValueError:
			continue
		raise AssertionError(f"非法参数应被拒绝：{months}, {count}")
	# 码长度超出可规范化范围（16～32）时直接拒绝，避免生成的码下次读不回来
	try:
		store.generate(1, 1, groups=6, group_len=6)
	except ValueError:
		pass
	else:  # pragma: no cover
		raise AssertionError("非法码长度应被拒绝")
	assert store.stats() == {}


def test_generate_lifetime_code_and_claim_without_expiry(tmp_path) -> None:
	store = _store(tmp_path)

	code = store.generate(PLAN_LIFETIME, 1)[0]

	record = store.lookup(code)
	assert record.plan_months == PLAN_LIFETIME
	assert record.status == STATUS_UNUSED
	assert store.mark_used(
		code, "42", now=NOW, expires_at=None) is True
	used = store.lookup(code)
	assert used.status == STATUS_USED
	assert used.expires_at == ""


def test_normalize_code_accepts_user_variants() -> None:
	code = "K7M2-9PWH-3XNQ-T8BR-A3CD"

	assert normalize_code(code) == code
	assert normalize_code(code.lower()) == code
	assert normalize_code("  k7m2 9pwh3xnq t8br a3cd ") == code
	assert normalize_code(code.replace("-", "")) == code
	# NFKC：全角字母 / 数字 / 连接号转半角后同样能识别
	fullwidth = "Ｋ７Ｍ２－９ＰＷＨ－３ＸＮＱ－Ｔ８ＢＲ－Ａ３ＣＤ"
	assert normalize_code(fullwidth) == code
	# 0 / O / 1 / I 不在字符集里，含它们的输入直接判无效
	assert normalize_code("0OM2-9PWH-3XNQ-T8BR-A3CD") == ""
	assert normalize_code("K1M2-9PWH-3XNQ-T8BR-A3CD") == ""
	assert normalize_code("SHORT") == ""
	assert normalize_code("") == ""


def test_mark_used_binds_first_user_only(tmp_path) -> None:
	store = _store(tmp_path)
	code = store.generate(1, 1)[0]

	assert store.mark_used(code, "42", now=NOW, expires_at=EXPIRES) is True
	assert store.mark_used(code, "43", now=NOW, expires_at=EXPIRES) is False

	record = store.lookup(code)
	assert record.status == STATUS_USED
	assert record.tg_user_id == "42"
	assert record.activated_at
	assert record.expires_at


def test_mark_used_rejects_unknown_and_revoked(tmp_path) -> None:
	store = _store(tmp_path)
	code = store.generate(1, 1)[0]
	store.set_status(code, STATUS_REVOKED)

	assert store.mark_used(code, "42", now=NOW, expires_at=EXPIRES) is False
	assert store.lookup(code).status == STATUS_REVOKED
	unknown = "K7M2-9PWH-3XNQ-T8BR-A3CD"
	assert store.mark_used(
		unknown, "42", now=NOW, expires_at=EXPIRES) is False


def test_release_rolls_back_used_code(tmp_path) -> None:
	store = _store(tmp_path)
	code = store.generate(1, 1)[0]
	store.mark_used(code, "42", now=NOW, expires_at=EXPIRES)

	assert store.release(code) is True
	record = store.lookup(code)
	assert record.status == STATUS_UNUSED
	assert record.tg_user_id == ""
	assert record.activated_at == ""
	assert record.expires_at == ""
	# 回滚后别人仍可正常激活
	assert store.mark_used(code, "43", now=NOW, expires_at=EXPIRES) is True
	# 未使用的码 release 不改状态，返回 False
	other = store.generate(1, 1)[0]
	assert store.release(other) is False
	assert store.lookup(other).status == STATUS_UNUSED


def test_set_status_returns_previous_record(tmp_path) -> None:
	store = _store(tmp_path)
	code = store.generate(1, 1)[0]

	first = store.set_status(code, STATUS_REVOKED)
	assert first.status == STATUS_UNUSED
	second = store.set_status(code, STATUS_REVOKED)
	assert second.status == STATUS_REVOKED
	unknown = "K7M2-9PWH-3XNQ-T8BR-A3CD"
	assert store.set_status(unknown, STATUS_REVOKED) is None
	assert store.set_status(code, "bogus") is None


def test_stats_and_export_unused(tmp_path) -> None:
	store = _store(tmp_path)
	month = store.generate(1, 2)
	year = store.generate(12, 1)
	store.mark_used(month[0], "42", now=NOW, expires_at=EXPIRES)
	store.set_status(year[0], STATUS_REVOKED)

	stats = store.stats()
	assert list(stats) == [1, 12]
	assert stats[1] == {"unused": 1, "used": 1, "revoked": 0, "total": 2}
	assert stats[12] == {"unused": 0, "used": 0, "revoked": 1, "total": 1}
	assert store.export_unused(1) == [month[1]]
	assert store.export_unused(12) == []
	assert store.export_unused(3) == []


def test_invalid_records_are_dropped_and_unknown_status_revoked(tmp_path) -> None:
	path = tmp_path / "activation_codes.json"
	valid = "K7M2-9PWH-3XNQ-T8BR-A3CD"
	weird = "M7M2-9PWH-3XNQ-T8BR-A3CD"
	path.write_text(
		json.dumps({
			"updated_at": "2026-12-20T00:00:00+0000",
			"codes": {
				"bad": {"code": "not-a-code", "plan_months": 1, "status": "unused"},
				"broken": {"code": valid, "plan_months": 0, "status": "unused"},
				valid: {"code": valid, "plan_months": "3", "status": "unused"},
				weird: {"code": weird, "plan_months": 1, "status": "weird"},
			},
		}),
		encoding="utf-8",
	)
	store = ActivationCodeStore(path=path)

	assert store.lookup("not-a-code") is None
	assert store.lookup(valid).plan_months == 3
	assert store.lookup(weird).status == STATUS_REVOKED

	# 永久码（plan_months=-1）是合法记录，expires_at 留空；更小的负数才算坏数据
	life = "P7M2-9PWH-3XNQ-T8BR-A3CD"
	path.write_text(
		json.dumps({
			"codes": {
				life: {"code": life, "plan_months": -1, "status": "unused"},
				"neg": {"code": "N7M2-9PWH-3XNQ-T8BR-A3CD",
					"plan_months": -2, "status": "unused"},
			},
		}),
		encoding="utf-8",
	)
	lifetime_store = ActivationCodeStore(path=path)
	assert lifetime_store.lookup(life).plan_months == PLAN_LIFETIME
	assert lifetime_store.lookup("N7M2-9PWH-3XNQ-T8BR-A3CD") is None


def test_unknown_status_warning_masks_full_code(tmp_path, caplog) -> None:
	"""脏数据告警只打前 4 位，不把完整激活码写进日志。"""
	path = tmp_path / "activation_codes.json"
	weird = "M7M2-9PWH-3XNQ-T8BR-A3CD"
	path.write_text(
		json.dumps({
			"codes": {
				weird: {"code": weird, "plan_months": 1, "status": "weird"},
			},
		}),
		encoding="utf-8",
	)
	with caplog.at_level(logging.WARNING):
		ActivationCodeStore(path=path)

	assert weird not in caplog.text
	assert weird[:4] in caplog.text
