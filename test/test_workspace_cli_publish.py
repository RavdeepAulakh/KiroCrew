"""A workspace ``cli.json`` comes back the way it was in everything but its content.

``workspace_cli_publish.publish`` is the replacement both of its writers use: the
effort and Tool Search overlay, and native skill projection's inheritance overlay.
It does not replace a file another program saved after the writer read it, does not
replace one whose owner or group the replacement would lose, and the overlay writes
nothing at all when a merge changes nothing. Projection leaves a linked ``cli.json``
as it is and falls back to the authored agents.
"""

from __future__ import annotations

import json
import os
import stat
from pathlib import Path

import native_skill_projection_helpers
import pytest

from conftest import requires_symlinks
from kiro_crew import workspace_cli_publish as publish_mod
from kiro_crew.acp import skill_projection as projection
from kiro_crew.providers import acp_cli_overlay
from kiro_crew.providers.acp_cli_overlay import (
    _clear_cli_overlay_effort,
    _OverlayUnmergeable,
    _read_cli_overlay,
    _write_cli_overlay,
    _write_tool_search_overlay,
)

# The shared projection fixtures, bound here by name so pytest registers them.
_no_eager_prune = native_skill_projection_helpers._no_eager_prune
_end_projections_before_tmp_path_goes = (
    native_skill_projection_helpers._end_projections_before_tmp_path_goes
)
native_tree = native_skill_projection_helpers.native_tree

MODEL = "test-model"

#: The overlay's two writers, each called with the work dir.
WRITERS = {
    "tool-search": lambda work_dir: _write_tool_search_overlay(work_dir, True),
    "effort": lambda work_dir: _write_cli_overlay(work_dir, MODEL, "max"),
}


def _cli_json(work_dir: Path, text: str | None = None) -> Path:
    path = work_dir / ".kiro" / "settings" / "cli.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    if text is not None:
        path.write_text(text, encoding="utf-8")
    return path


class TestASaveAfterTheReadIsNotOverwritten:
    def test_the_publisher_refuses_a_file_saved_after_its_snapshot(self, tmp_path):
        path = _cli_json(tmp_path, '{"a": 1}')
        expected = publish_mod.snapshot(path)
        path.write_text('{"a": 2, "saved": "by the editor"}', encoding="utf-8")

        with pytest.raises(publish_mod.CliJsonChanged):
            publish_mod.publish(path, '{"x": 1}', expected=expected)
        assert path.read_text(encoding="utf-8") == '{"a": 2, "saved": "by the editor"}'

    def test_the_publisher_refuses_a_file_created_after_it_was_read_as_absent(self, tmp_path):
        path = _cli_json(tmp_path)
        assert publish_mod.snapshot(path) is None
        path.write_text('{"mine": true}', encoding="utf-8")

        with pytest.raises(publish_mod.CliJsonChanged):
            publish_mod.publish(path, '{"x": 1}', expected=None)
        assert path.read_text(encoding="utf-8") == '{"mine": true}'

    def test_the_publisher_does_not_recreate_a_file_removed_after_the_read(self, tmp_path):
        path = _cli_json(tmp_path, '{"a": 1}')
        expected = publish_mod.snapshot(path)
        path.unlink()

        with pytest.raises(publish_mod.CliJsonChanged):
            publish_mod.publish(path, '{"x": 1}', expected=expected)
        assert not path.exists()

    @pytest.mark.parametrize("write", list(WRITERS.values()), ids=list(WRITERS))
    def test_a_writer_merges_again_over_a_save_it_did_not_see(self, tmp_path, monkeypatch, write):
        path = _cli_json(tmp_path, json.dumps({"keep": "me"}))
        real = acp_cli_overlay._load_for_merge
        reads: list[int] = []

        def read_then_editor_saves(cli_json):
            document = real(cli_json)
            if not reads:
                cli_json.write_text(
                    json.dumps({"keep": "me", "saved": "by the editor"}), encoding="utf-8"
                )
            reads.append(1)
            return document

        monkeypatch.setattr(acp_cli_overlay, "_load_for_merge", read_then_editor_saves)
        write(tmp_path)

        data = json.loads(path.read_text(encoding="utf-8"))
        assert len(reads) == 2
        assert data["saved"] == "by the editor" and data["keep"] == "me"
        assert data.get("toolSearch.enabled") is True or _read_cli_overlay(tmp_path) == {
            MODEL: "max"
        }

    def test_a_writer_gives_up_on_a_file_saved_after_every_read(self, tmp_path, monkeypatch):
        path = _cli_json(tmp_path, json.dumps({"keep": "me"}))
        real = acp_cli_overlay._load_for_merge
        saves: list[str] = []

        def read_then_editor_saves(cli_json):
            document = real(cli_json)
            saves.append("x")
            cli_json.write_text(json.dumps({"saved": "".join(saves)}), encoding="utf-8")
            return document

        monkeypatch.setattr(acp_cli_overlay, "_load_for_merge", read_then_editor_saves)
        with pytest.raises(publish_mod.CliJsonChanged):
            _write_tool_search_overlay(tmp_path, True)
        assert len(saves) == acp_cli_overlay._MERGE_ATTEMPTS
        assert json.loads(path.read_text(encoding="utf-8")) == {"saved": "xxx"}

    def test_a_clear_reads_again_over_a_save_it_did_not_see(self, tmp_path, monkeypatch):
        _write_cli_overlay(tmp_path, MODEL, "max")
        path = _cli_json(tmp_path)
        real = acp_cli_overlay._load_cli_json
        reads: list[int] = []

        def read_then_editor_saves(cli_json):
            document = real(cli_json)
            if not reads:
                saved = dict(document, saved="by the editor")
                cli_json.write_text(json.dumps(saved), encoding="utf-8")
            reads.append(1)
            return document

        monkeypatch.setattr(acp_cli_overlay, "_load_cli_json", read_then_editor_saves)
        assert _clear_cli_overlay_effort(tmp_path, MODEL) is True

        monkeypatch.undo()
        assert json.loads(path.read_text(encoding="utf-8"))["saved"] == "by the editor"
        assert _read_cli_overlay(tmp_path) == {}


class TestAMergeThatChangesNothingWritesNothing:
    @pytest.mark.parametrize("write", list(WRITERS.values()), ids=list(WRITERS))
    def test_a_file_that_holds_the_values_is_left_byte_for_byte(self, tmp_path, write):
        """A tracked ``cli.json`` with a final newline stays clean in ``git status``."""
        write(tmp_path)
        path = _cli_json(tmp_path)
        path.write_text(path.read_text(encoding="utf-8") + "\n", encoding="utf-8")
        before = path.read_bytes()
        inode = path.stat().st_ino

        write(tmp_path)

        assert path.read_bytes() == before
        assert path.stat().st_ino == inode

    def test_a_value_of_another_type_is_still_written(self, tmp_path):
        """``1`` is not ``true`` to kiro-cli, so a merge that sets ``True`` over it writes."""
        path = _cli_json(tmp_path, json.dumps({"toolSearch.enabled": 1}))
        _write_tool_search_overlay(tmp_path, True)
        assert json.loads(path.read_text(encoding="utf-8"))["toolSearch.enabled"] is True


@pytest.mark.skipif(os.name == "nt", reason="POSIX owners and groups")
class TestTheOwnerAndGroupAreKept:
    def test_a_replacement_that_would_change_the_group_is_not_made(self, tmp_path, monkeypatch):
        path = _cli_json(tmp_path, json.dumps({"keep": "me"}))
        before = path.read_bytes()
        gid = path.stat().st_gid
        monkeypatch.setattr(publish_mod, "_new_file_group", lambda folder: gid + 1)

        for write in WRITERS.values():
            with pytest.raises(_OverlayUnmergeable):
                write(tmp_path)
        assert path.read_bytes() == before

    def test_a_file_in_another_of_this_users_groups(self, tmp_path):
        """Left as it is in a plain folder; replaced with its group kept in a setgid one."""
        path = _cli_json(tmp_path, json.dumps({"keep": "me"}))
        group = None
        for other in sorted({g for g in os.getgroups() if g != os.getegid()}):
            try:
                # A group unmapped in this user namespace (the overflow id) refuses.
                os.chown(path, -1, other)
            except OSError:
                continue
            group = other
            break
        if group is None:
            pytest.skip("this user can set no group but its own here")
        before = path.read_bytes()

        folder = path.parent
        if folder.stat().st_gid != group:
            with pytest.raises(_OverlayUnmergeable):
                _write_tool_search_overlay(tmp_path, True)
            assert path.read_bytes() == before

        os.chown(folder, -1, group)
        folder.chmod(folder.stat().st_mode | stat.S_ISGID)
        _write_tool_search_overlay(tmp_path, True)
        assert path.stat().st_gid == group
        assert json.loads(path.read_text(encoding="utf-8"))["keep"] == "me"

    def test_a_staged_replacement_with_another_group_is_undone(self, tmp_path):
        """The check on the staged file, behind the prediction."""
        path = _cli_json(tmp_path, "{}")
        held = os.stat(path)
        other = os.stat_result((*held[:5], held.st_gid + 1, *held[6:10]))
        fd = os.open(path, os.O_RDONLY)
        try:
            with pytest.raises(publish_mod.CliJsonNotReplaceable):
                publish_mod._check_staged_ownership(path, other, fd)
            publish_mod._check_staged_ownership(path, held, fd)
        finally:
            os.close(fd)


@requires_symlinks
def test_projection_leaves_a_linked_cli_json_and_uses_the_authored_agents(native_tree):
    _home, agents, project = native_tree
    (agents / "custom.json").write_text('{"name":"custom"}', encoding="utf-8")
    target = project.parent / "dotfiles-cli.json"
    target.write_text('{"keep": "me"}', encoding="utf-8")
    path = _cli_json(project)
    path.symlink_to(target)

    assert projection.prepare_native_skill_projection(project) is None
    assert path.is_symlink()
    assert target.read_text(encoding="utf-8") == '{"keep": "me"}'


def test_projection_does_not_overwrite_a_save_made_after_its_read(native_tree, monkeypatch):
    _home, agents, project = native_tree
    (agents / "custom.json").write_text('{"name":"custom"}', encoding="utf-8")
    path = _cli_json(project, '{"keep": "me"}')
    real = projection._settings

    def read_then_editor_saves(settings_path, **kwargs):
        document = real(settings_path, **kwargs)
        if settings_path == path:
            path.write_text('{"keep": "me", "saved": "by the editor"}', encoding="utf-8")
        return document

    monkeypatch.setattr(projection, "_settings", read_then_editor_saves)
    assert projection.prepare_native_skill_projection(project) is None
    assert path.read_text(encoding="utf-8") == '{"keep": "me", "saved": "by the editor"}'
