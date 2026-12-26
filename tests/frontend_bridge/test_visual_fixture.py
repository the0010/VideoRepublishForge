"""The screenshot fixture's planning and refusal rules (nothing here starts a window or a process)."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from tests.frontend_bridge import visual_fixture as fixture


def test_default_matrix_covers_size_theme_and_every_page_with_unique_files():
    shots = fixture.build_matrix()
    assert len(shots) == 2 * 2 * len(fixture.PAGES)
    names = [shot.filename for shot in shots]
    assert len(set(names)) == len(names)
    assert {shot.page for shot in shots} == {page for page, _ in fixture.PAGES}
    assert {(shot.width, shot.height) for shot in shots} == {(800, 620), (1200, 850)}
    assert {shot.theme for shot in shots} == {"light", "dark"}
    # A theme is changed through the settings page, so it is the outermost loop.
    themes = [shot.theme for shot in shots]
    assert themes == sorted(themes, key=["light", "dark"].index)
    assert "translation_800x620_light_bg-off.png" in names


@pytest.mark.parametrize("text", ["799x620", "800x619", "800", "axb", "", "800x620x1"])
def test_sizes_below_the_product_minimum_or_malformed_are_refused(text):
    with pytest.raises(fixture.FixtureError):
        fixture.parse_sizes(text)


def test_sizes_are_parsed_deduplicated_and_ordered():
    assert fixture.parse_sizes("1200x850, 800x620,1200X850") == ((1200, 850), (800, 620))


def test_choices_reject_unknown_values():
    assert fixture.parse_choices("light, dark,light", fixture.DEFAULT_THEMES, "--themes") == ("light", "dark")
    with pytest.raises(fixture.FixtureError):
        fixture.parse_choices("sepia", fixture.DEFAULT_THEMES, "--themes")


def test_screenshots_can_only_be_written_below_the_ui_reference_folder(tmp_path):
    root = fixture.output_root()
    assert root.parts[-3:] == ("temp", "ui-reference", "winui")
    assert fixture.resolve_output_dir(None, "20261030-120000") == (root / "20261030-120000").resolve()
    assert fixture.resolve_output_dir(root / "before", "x") == (root / "before").resolve()
    for outside in (tmp_path / "shots", root.parent, root / ".." / "elsewhere", Path(fixture.ROOT)):
        with pytest.raises(fixture.FixtureError):
            fixture.resolve_output_dir(outside, "x")


def test_the_output_folder_is_ignored_by_git():
    ignore = (Path(fixture.ROOT) / ".gitignore").read_text(encoding="utf-8")
    assert any(line.strip() == "local_data/" for line in ignore.splitlines())
    assert fixture.output_root().relative_to(Path(fixture.ROOT)).parts[0] == "local_data"


def test_background_on_is_refused_instead_of_faked():
    with pytest.raises(fixture.FixtureError, match="--backgrounds off"):
        fixture.require_reachable(("off", "on"))
    fixture.require_reachable(("off",))


def test_dry_run_prints_the_plan_and_starts_nothing(capsys, monkeypatch):
    def forbidden(*_args, **_kwargs):
        raise AssertionError("a dry run must not start anything")

    monkeypatch.setattr(fixture, "launch", forbidden)
    monkeypatch.setattr(fixture, "another_instance_running", forbidden)
    assert fixture.main(["--dry-run", "--themes", "dark", "--sizes", "800x620"]) == 0
    plan = json.loads(capsys.readouterr().out)
    assert plan["count"] == len(fixture.PAGES)
    assert all(name.endswith("_800x620_dark_bg-off.png") for name in plan["files"])
    assert Path(plan["output"]).resolve().is_relative_to(fixture.output_root().resolve())


def test_bad_arguments_exit_with_code_two_and_a_message(capsys):
    assert fixture.main(["--dry-run", "--backgrounds", "on"]) == 2
    assert "--backgrounds off" in capsys.readouterr().err
    assert fixture.main(["--dry-run", "--sizes", "640x480"]) == 2
    assert "800x620" in capsys.readouterr().err
    assert fixture.main(["--dry-run", "--out", "C:/somewhere/else"]) == 2
    assert "ui-reference" in capsys.readouterr().err


def test_host_launch_is_refused_while_a_real_instance_owns_the_single_instance_key(tmp_path, monkeypatch, capsys):
    """Starting the synthetic host would activate the user's real window, so it must not even be spawned."""
    fake_exe = tmp_path / "VideoRepublishForge.Frontend.exe"
    fake_exe.write_bytes(b"")
    monkeypatch.setattr(fixture, "another_instance_running", lambda: True)

    def forbidden(*_args, **_kwargs):
        raise AssertionError("no process may be started")

    monkeypatch.setattr(fixture, "launch", forbidden)
    before = sorted(fixture.output_root().glob("*")) if fixture.output_root().exists() else []
    assert fixture.main(["--exe", str(fake_exe)]) == 2
    assert "已有 VideoRepublishForge 实例" in capsys.readouterr().err
    after = sorted(fixture.output_root().glob("*")) if fixture.output_root().exists() else []
    assert after == before  # a refused run creates nothing


def test_script_stays_text_only_and_synthetic():
    source = Path(fixture.__file__).read_text(encoding="utf-8")
    assert "--synthetic" in source
    for forbidden in ("api_config", "tasks.json", "ui_settings", "UserSettingsStore", "components_domain"):
        assert forbidden not in source, f"the fixture must not touch {forbidden}"
