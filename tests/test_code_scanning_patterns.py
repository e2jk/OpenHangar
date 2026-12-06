"""CodeQL findings that kept coming back, caught before a push.

The code-scanning alerts of the past weeks were mostly the same few notes,
raised again by each new feature. Ruff has no rule for them (or one that
also flags code CodeQL accepts), so these checks mirror CodeQL's own:

- py/import-and-import-from: a module both ``import x`` and
  ``from x import y`` at module level — pick one;
- py/empty-except: an ``except`` doing nothing (only ``pass``, no ``else``
  on the ``try``) without a comment saying why that's fine;
- py/uninitialized-local-variable: CodeQL doesn't know ``abort()`` never
  returns, so a bare ``abort(...)`` ending an ``except`` reads as falling
  through with the ``try``'s variables unset — write ``return abort(...)``;
- py/unreachable-statement: nor that ``pytest.raises`` swallows what is
  raised, so code after a ``with`` block ending in ``raise`` reads as never
  run — raise from a helper called in the block instead.
"""

import ast
import functools
import io
import tokenize
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
SOURCES = sorted(
    path
    for folder in ("app", "tests", "scripts")
    for path in (ROOT / folder).rglob("*.py")
    if "migrations" not in path.parts
)


@functools.cache
def _parsed() -> list[tuple[str, str, ast.Module]]:
    """Every source parsed once per process: the four sweeps below share it
    (parsing the whole tree took about 2 s for each)."""
    parsed = []
    for path in SOURCES:
        source = path.read_text(encoding="utf-8")
        parsed.append((str(path.relative_to(ROOT)), source, ast.parse(source)))
    return parsed


@functools.cache
def _nodes(tree: ast.Module) -> tuple[ast.AST, ...]:
    """ast.walk(tree), walked once per tree and shared by the checks."""
    return tuple(ast.walk(tree))


def mixed_imports(tree: ast.Module) -> list[str]:
    # The whole tree, not only module level: CodeQL also counts imports
    # made inside functions (#800).
    imported = {
        alias.name
        for node in _nodes(tree)
        if isinstance(node, ast.Import)
        for alias in node.names
    }
    from_imported = {
        node.module
        for node in _nodes(tree)
        if isinstance(node, ast.ImportFrom) and node.level == 0 and node.module
    }
    return sorted(imported & from_imported)


def silent_excepts(source: str, tree: ast.Module) -> list[int]:
    passes = [
        handler
        for node in _nodes(tree)
        if isinstance(node, ast.Try) and not node.orelse
        for handler in node.handlers
        if len(handler.body) == 1 and isinstance(handler.body[0], ast.Pass)
    ]
    if not passes:
        return []  # nothing to check: skip tokenizing, the slow part
    comments = {
        token.start[0]
        for token in tokenize.generate_tokens(io.StringIO(source).readline)
        if token.type == tokenize.COMMENT
    }
    return [
        handler.lineno
        for handler in passes
        if not comments & set(range(handler.lineno, handler.body[0].lineno + 1))
    ]


def bare_aborts_ending_excepts(tree: ast.Module) -> list[int]:
    return [
        last.lineno
        for node in _nodes(tree)
        if isinstance(node, ast.ExceptHandler)
        for last in node.body[-1:]
        if isinstance(last, ast.Expr)
        and isinstance(last.value, ast.Call)
        and isinstance(last.value.func, ast.Name)
        and last.value.func.id == "abort"
    ]


def raises_ending_with_blocks(tree: ast.Module) -> list[int]:
    return [
        statement.lineno
        for node in _nodes(tree)
        for field in ("body", "orelse", "finalbody")
        for statements in [getattr(node, field, None)]
        if isinstance(statements, list)
        for statement in statements[:-1]
        if isinstance(statement, ast.With) and isinstance(statement.body[-1], ast.Raise)
    ]


def test_each_module_is_imported_one_way() -> None:
    found = [
        f"{name}: {module}"
        for name, _source, tree in _parsed()
        for module in mixed_imports(tree)
    ]
    assert not found, "import x and from x import y in the same file:\n" + "\n".join(
        found
    )


def test_an_except_that_does_nothing_says_why() -> None:
    found = [
        f"{name}:{line}"
        for name, source, tree in _parsed()
        for line in silent_excepts(source, tree)
    ]
    assert not found, "except: pass without a comment:\n" + "\n".join(found)


def test_an_except_ending_in_abort_returns_it() -> None:
    found = [
        f"{name}:{line}"
        for name, _source, tree in _parsed()
        for line in bare_aborts_ending_excepts(tree)
    ]
    assert not found, "use return abort(...) to end an except:\n" + "\n".join(found)


def test_code_follows_a_with_that_raises_only_through_a_helper() -> None:
    found = [
        f"{name}:{line}"
        for name, _source, tree in _parsed()
        for line in raises_ending_with_blocks(tree)
    ]
    assert not found, "raise from a helper, not directly in the with:\n" + "\n".join(
        found
    )


def test_the_raise_in_a_with_check() -> None:
    flagged = "with pytest.raises(E):\n    raise E()\nx = 1\n"
    last = "with pytest.raises(E):\n    raise E()\n"
    helper = "with pytest.raises(E):\n    boom()\nx = 1\n"
    assert raises_ending_with_blocks(ast.parse(flagged)) == [1]
    assert raises_ending_with_blocks(ast.parse(last)) == []
    assert raises_ending_with_blocks(ast.parse(helper)) == []


@pytest.mark.parametrize(
    ("source", "mixed", "silent", "aborts"),
    [
        ("import os\nfrom os import path\n", ["os"], [], []),
        ("import os\ndef f():\n    from os import path\n", ["os"], [], []),
        ("try:\n    x = 1\nexcept ValueError:\n    pass\n", [], [3], []),
        ("try:\n    x = 1\nexcept ValueError:\n    # fine\n    pass\n", [], [], []),
        (
            "try:\n    x = 1\nexcept ValueError:\n    pass\nelse:\n    y = x\n",
            [],
            [],
            [],
        ),
        ("try:\n    x = 1\nexcept ValueError:\n    abort(400)\n", [], [], [4]),
        ("try:\n    x = 1\nexcept ValueError:\n    return abort(400)\n", [], [], []),
    ],
)
def test_the_checks_themselves(
    source: str, mixed: list[str], silent: list[int], aborts: list[int]
) -> None:
    if "return" in source:
        source = "def f():\n" + "".join(f"    {line}\n" for line in source.splitlines())
        aborts = [line + 1 for line in aborts]
    tree = ast.parse(source)
    assert mixed_imports(tree) == mixed
    assert silent_excepts(source, tree) == silent
    assert bare_aborts_ending_excepts(tree) == aborts
