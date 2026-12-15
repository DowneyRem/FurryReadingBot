"""分层依赖边界守门测试：防止反向依赖与接入层绕过服务层。

运行：.venv\\Scripts\\python.exe -m pytest test/test_architecture_boundaries.py -q
"""

from __future__ import annotations

import ast
from pathlib import Path


ROOT = Path(__file__).resolve().parent.parent


def _imported_roots(path: Path) -> set[str]:
	"""收集文件内所有 import / from-import 的顶层与二级包名。"""
	tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
	names: set[str] = set()
	for node in ast.walk(tree):
		if isinstance(node, ast.Import):
			for alias in node.names:
				parts = alias.name.split(".")
				names.add(parts[0])
				if len(parts) > 1:
					names.add(f"{parts[0]}.{parts[1]}")
		elif isinstance(node, ast.ImportFrom) and node.module:
			parts = node.module.split(".")
			names.add(parts[0])
			if len(parts) > 1:
				names.add(f"{parts[0]}.{parts[1]}")
	return names


def _iter_py(directory: str) -> list[Path]:
	return sorted((ROOT / directory).rglob("*.py"))


def _assert_forbidden(files: list[Path], forbidden: set[str], reason: str) -> None:
	offenders: list[str] = []
	for path in files:
		hits = sorted(_imported_roots(path) & forbidden)
		if hits:
			offenders.append(f"{path.relative_to(ROOT)}: {hits}")
	assert offenders == [], f"{reason}：\n" + "\n".join(offenders)


def test_infra_has_no_upper_layer_dependencies() -> None:
	_assert_forbidden(
		_iter_py("infra"),
		{"storage", "sources", "policy", "services", "handlers", "script", "telegram"},
		"infra 层不能依赖上层模块",
	)


def test_services_do_not_import_telegram_handlers_or_script() -> None:
	_assert_forbidden(
		_iter_py("services"),
		{"telegram", "handlers", "script"},
		"services 层不能反向依赖 telegram / handlers / script",
	)


def test_domain_policy_storage_do_not_depend_on_upper_layers() -> None:
	for layer in ("policy", "sources", "storage"):
		_assert_forbidden(
			_iter_py(layer),
			{"services", "handlers", "script", "telegram"},
			f"{layer} 层不能依赖 services / handlers / script / telegram",
		)


def test_refactored_handlers_do_not_bypass_services() -> None:
	for rel in ("handlers/author.py", "handlers/callbacks/share.py"):
		path = ROOT / rel
		hits = sorted(_imported_roots(path) & {"storage", "policy"})
		assert hits == [], f"{rel} 应通过 services 编排，不应直接导入 {hits}"
