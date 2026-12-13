"""AST-based import and clock isolation checks for the ``core`` package."""

from __future__ import annotations

import ast
import sys
from pathlib import Path

BANNED_MODULES: frozenset[str] = frozenset(
    {
        "os",
        "pathlib",
        "time",
        "socket",
        "urllib",
        "http",
        "subprocess",
        "shutil",
        "tempfile",
        "MetaTrader5",
        "requests",
        "yaml",
    }
)

FORBIDDEN_CLOCK_ATTRS: frozenset[str] = frozenset({"now", "utcnow", "today"})


def _check_module_name(
    module_name: str,
    lineno: int,
    filename: str,
    *,
    is_relative: bool = False,
) -> str | None:
    """Validate an imported module root against stdlib-only core boundaries."""
    root = module_name.split(".", 1)[0]
    if root in BANNED_MODULES:
        return f"{filename}:{lineno}: forbidden import '{module_name}'"
    if is_relative:
        return None
    if root != "core" and root not in sys.stdlib_module_names:
        return f"{filename}:{lineno}: non-stdlib import '{module_name}'"
    return None


def check_source(source_code: str, filename: str) -> list[str]:
    """Return isolation violations found in ``source_code`` via AST inspection."""
    try:
        tree = ast.parse(source_code, filename=filename)
    except SyntaxError as exc:
        return [f"{filename}:{exc.lineno or 0}: syntax error: {exc.msg}"]

    violations: list[str] = []

    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                msg = _check_module_name(alias.name, node.lineno, filename)
                if msg is not None:
                    violations.append(msg)
        elif isinstance(node, ast.ImportFrom):
            if node.level > 1:
                violations.append(
                    f"{filename}:{node.lineno}: relative import escapes core package"
                )
            elif node.module:
                msg = _check_module_name(
                    node.module,
                    node.lineno,
                    filename,
                    is_relative=(node.level == 1),
                )
                if msg is not None:
                    violations.append(msg)
        elif isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
            if node.func.attr in FORBIDDEN_CLOCK_ATTRS:
                violations.append(
                    f"{filename}:{node.lineno}: forbidden clock call '.{node.func.attr}()'"
                )
            elif (
                node.func.attr == "time"
                and isinstance(node.func.value, ast.Name)
                and node.func.value.id == "time"
            ):
                violations.append(
                    f"{filename}:{node.lineno}: forbidden clock call 'time.time()'"
                )

    return violations


def test_core_import_isolation() -> None:
    """Verify every Python file under ``core/`` respects stdlib-only isolation."""
    core_dir = Path(__file__).resolve().parent.parent / "core"
    py_files = sorted(core_dir.rglob("*.py"))
    assert py_files, f"Expected Python files under {core_dir}"

    all_violations: list[str] = []
    for path in py_files:
        source = path.read_text(encoding="utf-8")
        all_violations.extend(check_source(source, str(path)))

    assert all_violations == [], "Import isolation violations:\n" + "\n".join(
        all_violations
    )


def test_check_source_self_test() -> None:
    """Ensure ``check_source`` catches banned imports, third-party libs, and clocks."""
    assert check_source("import os\n", "bad_os.py")
    assert check_source("import requests\n", "bad_req.py")
    assert check_source("import time\n", "bad_time.py")
    assert check_source(
        "from datetime import datetime\ndatetime.now()\n",
        "bad_now.py",
    )
    assert check_source(
        "from datetime import datetime\ndatetime.utcnow()\n",
        "bad_utcnow.py",
    )
    assert check_source(
        "from datetime import date\ndate.today()\n",
        "bad_today.py",
    )
    assert check_source("time.time()\n", "bad_time_call.py")
    assert check_source("from pathlib import Path\n", "bad_pathlib.py")
    assert check_source("import yaml\n", "bad_yaml.py")
    assert check_source("import MetaTrader5\n", "bad_mt5.py")
    assert check_source("import custom_external_pkg\n", "bad_ext.py")

    clean_source = (
        "from __future__ import annotations\n"
        "from dataclasses import dataclass\n"
        "from datetime import datetime, timedelta, timezone\n"
        "import math\n"
        "import core.types\n"
        "from .types import Bar\n"
    )
    assert check_source(clean_source, "clean.py") == []
