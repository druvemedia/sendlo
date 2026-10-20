"""GMB-C2.1: guards for the opt-in migration tests, runnable WITHOUT a database.

The `tests/test_*_migration.py` tests each verify ONE historical migration against a
disposable database and are skipped by default, so a mistake in them only surfaces
when someone opts in. `test_gmb_post_schedule_migration` did exactly that: it upgraded
to the literal ``"head"`` and then asserted the version was its own revision — true
only until the next migration landed.

These checks read the real Alembic revision graph (`alembic/versions`, no env.py, no
connection) and every such test's pinned ``_PREV, _HEAD`` pair:
  * the graph has exactly one head (no unmerged branches);
  * each pin names real revisions and is an ADJACENT edge (`_HEAD.down_revision == _PREV`),
    so "downgrade to _PREV" undoes exactly the migration under test;
  * a pinned test never upgrades or downgrades to the literal ``"head"`` / ``"base"``
    — a test of the current head must derive it from the graph instead.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest
from alembic.config import Config
from alembic.script import ScriptDirectory

_ROOT = Path(__file__).resolve().parents[1]
_PIN = re.compile(r"""^_PREV,\s*_HEAD\s*=\s*["']([0-9a-f]+)["']\s*,\s*["']([0-9a-f]+)["']""", re.MULTILINE)
_FLOATING = re.compile(r"""_alembic\(\s*["'](?:upgrade|downgrade)["']\s*,\s*["'](?:head|heads|base)["']""")


def _scripts() -> ScriptDirectory:
    return ScriptDirectory.from_config(Config(str(_ROOT / "alembic.ini")))


def _pinned_tests() -> dict[str, tuple[str, str, str]]:
    out = {}
    for path in sorted((_ROOT / "tests").glob("test_*_migration.py")):
        source = path.read_text(encoding="utf-8")
        match = _PIN.search(source)
        if match:
            out[path.name] = (match.group(1), match.group(2), source)
    return out


def _down_revisions(scripts: ScriptDirectory, rev: str) -> set[str]:
    down = scripts.get_revision(rev).down_revision
    return set(down) if isinstance(down, tuple) else {down} if down else set()


def test_the_revision_graph_has_exactly_one_head():
    heads = _scripts().get_heads()
    assert len(heads) == 1, f"unmerged Alembic heads: {heads}"


def test_there_are_pinned_migration_tests_to_guard():
    # If the pin convention changes, this guard must be updated rather than silently pass.
    assert len(_pinned_tests()) >= 7


@pytest.mark.parametrize("name", sorted(_pinned_tests()))
def test_each_pinned_migration_test_names_an_adjacent_edge(name):
    prev, head, _source = _pinned_tests()[name]
    scripts = _scripts()
    assert scripts.get_revision(head) is not None and scripts.get_revision(prev) is not None, name
    assert _down_revisions(scripts, head) == {prev}, f"{name}: {prev} is not the direct parent of {head}"


@pytest.mark.parametrize("name", sorted(_pinned_tests()))
def test_a_pinned_migration_test_never_targets_a_floating_revision(name):
    _prev, _head, source = _pinned_tests()[name]
    assert not _FLOATING.search(source), f'{name} pins {_head} but migrates to "head"/"base"; use the pinned revision'


def test_the_floating_target_detector_itself():
    # The exact shape that went stale, and the fixed form.
    assert _FLOATING.search('    _alembic("upgrade", "head")  # and back again')
    assert _FLOATING.search("_alembic('downgrade', 'base')")
    assert not _FLOATING.search('    _alembic("upgrade", _HEAD)')
    assert not _FLOATING.search('    _alembic("downgrade", _PREV)')
