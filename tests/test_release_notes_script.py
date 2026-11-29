"""Tests for scripts/release_notes.py (ship PR title and body)."""

import importlib.util
import io
import sys
from pathlib import Path

_PATH = Path(__file__).resolve().parents[1] / "scripts" / "release_notes.py"
_spec = importlib.util.spec_from_file_location("release_notes", _PATH)
release_notes = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(release_notes)

SUBJECTS = [
    "feat(fuel): add a fuel log",
    "fix(import): keep the scroll position",
    "fix(ui): navbar labels on one line",
    "perf(import): cache Excel parses",
    "chore(deps): update dependency ruff to v0.17.2",
    "chore(deps): update dependency certifi",
    "docs(agent-install): detect 32-bit userland",
    "ci: tweak workflow",
]


def test_title_counts_by_kind():
    assert release_notes.title(SUBJECTS) == (
        "Release: 1 feature, 2 fixes, 1 performance, 1 docs, 1 other, "
        "2 dependency updates"
    )


def test_title_single_commit_and_empty():
    assert release_notes.title(["fix: one thing"]) == "fix: one thing"
    assert release_notes.title([]) == "ship"


def test_body_groups_and_summary():
    body = release_notes.body(SUBJECTS, "Fuel tracking!\n")
    assert body.index("## Summary") < body.index("## Features") < body.index("## Fixes")
    assert "Fuel tracking!" in body
    assert "- fix(ui): navbar labels on one line" in body
    assert "## Other changes\n\n- ci: tweak workflow" in body
    assert "- 2 routine dependency update(s)" in body
    assert "ruff" not in body


def test_body_without_summary():
    body = release_notes.body(["feat: x"], "   \n")
    assert "## Summary" not in body and "## Features\n\n- feat: x" in body


def test_cli(monkeypatch, capsys, tmp_path):
    summary = tmp_path / "next.md"
    summary.write_text("Hello")
    monkeypatch.setattr(sys, "stdin", io.StringIO("feat: a\nfix: b\n\n"))
    release_notes.main(["body", "--summary-file", str(summary)])
    assert "Hello" in capsys.readouterr().out
    monkeypatch.setattr(sys, "stdin", io.StringIO("feat: a\nfix: b\n"))
    release_notes.main(["title"])
    assert capsys.readouterr().out == "Release: 1 feature, 1 fix\n"


def test_later_title_and_body(monkeypatch, capsys):
    # No "[later]" prefix: it would end up in the release's PR list.
    assert release_notes.title(SUBJECTS, later=True) == (
        "feat(fuel): add a fuel log (+7 more)"
    )
    assert release_notes.title(["fix: one"], later=True) == "fix: one"
    assert release_notes.title([], later=True) == "ship-later"
    body = release_notes.body(["feat: x"], None, later=True)
    assert body.startswith("Auto-opened from `ship-later`")
    assert "without a release of its own" in body
    # The daily release is scheduled, not punctual: GitHub starts it late.
    assert "scheduled 23:20 UTC" in body and "hours later" in body
    monkeypatch.setattr(sys, "stdin", io.StringIO("feat: a\nfix: b\n"))
    release_notes.main(["title", "--later"])
    assert capsys.readouterr().out == "feat: a (+1 more)\n"
    monkeypatch.setattr(sys, "stdin", io.StringIO("feat: a\n"))
    release_notes.main(["body", "--later"])
    assert "ship-later" in capsys.readouterr().out


SUMMARY = (
    "# GPS import: several files per flight, ground runs\n\n**GPS**\n- Ground runs.\n"
)


def test_title_from_the_summary_title_line():
    assert release_notes.title(SUBJECTS, summary=SUMMARY) == (
        "GPS import: several files per flight, ground runs"
    )
    # A ship-later PR is one batch: named after its own commits, not the
    # release's title line.
    assert release_notes.title(SUBJECTS, later=True, summary=SUMMARY) == (
        "feat(fuel): add a fuel log (+7 more)"
    )
    # No title line, or an empty one: the counts, as before.
    assert release_notes.title(SUBJECTS, summary="**GPS**\n- x").startswith("Release: ")
    assert release_notes.title(SUBJECTS, summary="# \n- x").startswith("Release: ")
    # Too long (ship.sh refuses it; capped anyway).
    long = release_notes.title(["feat: x"], summary="# " + "word " * 30)
    assert len(long) == release_notes.MAX_TITLE and long.endswith("…")


def test_body_with_title_line_and_counts():
    body = release_notes.body(SUBJECTS, SUMMARY)
    assert "# GPS import" not in body
    assert "## Summary\n\n**GPS**\n- Ground runs." in body
    assert "8 commits: 1 feature, 2 fixes," in body
    assert "1 commit: 1 feature." in release_notes.body(["feat: x"], None)
    # Only a title line: no summary section.
    assert "## Summary" not in release_notes.body(["feat: x"], "# Just a title\n")


def test_heading_and_summary_cli(capsys, tmp_path):
    f = tmp_path / "next.md"
    f.write_text(SUMMARY)
    release_notes.main(["heading", str(f)])
    assert (
        capsys.readouterr().out == "GPS import: several files per flight, ground runs\n"
    )
    release_notes.main(["summary", str(f)])
    assert capsys.readouterr().out == "**GPS**\n- Ground runs.\n"
    f.write_text("- no title\n")
    release_notes.main(["heading", str(f)])
    assert capsys.readouterr().out == ""
    f.write_text("")
    release_notes.main(["summary", str(f)])
    assert capsys.readouterr().out == ""


def test_heading_check(capsys, tmp_path):
    f = tmp_path / "next.md"
    f.write_text("# " + "x" * 73 + "\n")
    assert release_notes.main(["heading", str(f), "--check"]) == 1
    assert "73 characters long" in capsys.readouterr().err
    f.write_text("# " + "x" * 72 + "\n")
    assert release_notes.main(["heading", str(f), "--check"]) == 0


NOTES = """## What's Changed
* GPX tracks from cameras by @e2jk in https://github.com/o/r/pull/434
* [later] refactor: address CodeQL notes by @e2jk in https://github.com/o/r/pull/435
  * refactor: one commit
  * docs: another

**Full Changelog**: https://github.com/o/r/compare/v1...v2
"""


def test_drop_released_prs():
    out = release_notes.drop_released(NOTES, {"https://github.com/o/r/pull/435"})
    assert "pull/434" in out and "pull/435" not in out and "one commit" not in out
    assert out.endswith("compare/v1...v2\n")
    # Nothing new left: no empty "What's Changed" heading.
    both = {"https://github.com/o/r/pull/434", "https://github.com/o/r/pull/435"}
    out = release_notes.drop_released("## Summary\n\nx\n\n" + NOTES, both)
    assert "What's Changed" not in out and out.startswith("## Summary")
    assert "**Full Changelog**" in out
    assert release_notes.drop_released(NOTES, set()) == NOTES


def test_fallback_title():
    one = NOTES.replace(
        "* GPX tracks from cameras by @e2jk in https://github.com/o/r/pull/434\n", ""
    )
    assert release_notes.fallback_title(one) == "refactor: address CodeQL notes"
    assert release_notes.fallback_title(NOTES) == "GPX tracks from cameras (+1 more)"
    deps = (
        "* chore(deps): update a by @renovate[bot] in u/1\n"
        "* fix(deps): update b [SECURITY] by @renovate[bot] in u/2\n"
    )
    assert release_notes.fallback_title(deps) == "Dependency updates"
    assert release_notes.fallback_title("no PR list") == ""
    long = "* feat: " + "word " * 30 + "by @e in u/3\n"
    capped = release_notes.fallback_title(long)
    assert len(capped) <= release_notes.MAX_TITLE and capped.endswith("…")


def test_release_name(capsys, tmp_path):
    one = NOTES.replace(
        "* GPX tracks from cameras by @e2jk in https://github.com/o/r/pull/434\n", ""
    )
    assert release_notes.release_name("3.37.0", "", one) == (
        "v3.37.0 — refactor: address CodeQL notes"
    )
    assert release_notes.release_name("3.38.0", "SkyDemon exports", NOTES) == (
        "v3.38.0 — SkyDemon exports"
    )
    assert release_notes.release_name("3.38.0", None, NOTES) == (
        "v3.38.0 — GPX tracks from cameras (+1 more)"
    )
    assert release_notes.release_name("3.38.0", None, "no PRs") == "v3.38.0"
    security = (
        "* chore(deps): update security patches [security] [security]"
        " by @renovate[bot] in u/9\n"
    )
    assert release_notes.release_name("3.38.1", "", security) == (
        "v3.38.1 — Dependency updates [SECURITY]"
    )
    assert release_notes.release_name(
        "3.39.0", "SkyDemon exports", NOTES + security
    ) == ("v3.39.0 — SkyDemon exports [SECURITY]")
    # Several PRs, no title line, one of them a security fix.
    assert release_notes.release_name("3.39.0", "", NOTES + security) == (
        "v3.39.0 — GPX tracks from cameras (+2 more) [SECURITY]"
    )
    notes = tmp_path / "notes.md"
    notes.write_text(security)
    release_notes.main(["release-name", "3.38.1", str(notes), "--heading", ""])
    assert capsys.readouterr().out == "v3.38.1 — Dependency updates [SECURITY]\n"


def test_drop_released_cli(tmp_path):
    notes = tmp_path / "notes.md"
    urls = tmp_path / "urls.txt"
    notes.write_text(NOTES)
    urls.write_text("https://github.com/o/r/pull/434\n\n")
    release_notes.main(["drop-released", str(notes), str(urls)])
    assert "pull/434" not in notes.read_text()


def test_previous_release(monkeypatch, capsys):
    tags = ["v3.37.0", "v3.36.0", "v3.9.9", "v3.36.1", "draft", "v3.38.0", ""]
    assert release_notes.previous_release("3.37.0", tags) == "v3.36.1"
    assert release_notes.previous_release("3.36.0", tags) == "v3.9.9"  # numeric order
    assert release_notes.previous_release("0.1.0", tags) == ""
    monkeypatch.setattr(sys, "stdin", io.StringIO("\n".join(tags)))
    release_notes.main(["previous-release", "3.38.0"])
    assert capsys.readouterr().out == "v3.37.0\n"
    monkeypatch.setattr(sys, "stdin", io.StringIO("v9.0.0\n"))
    release_notes.main(["previous-release", "1.0.0"])
    assert capsys.readouterr().out == ""


def test_latest_release(monkeypatch, capsys):
    tags = ["v3.60.0", "v3.9.9", "draft", "v3.61.1", ""]
    assert release_notes.latest_release(tags) == "v3.61.1"
    assert release_notes.latest_release(["v3.9.9", "v3.10.0"]) == "v3.10.0"  # numeric
    assert release_notes.latest_release(["draft", ""]) == ""
    monkeypatch.setattr(sys, "stdin", io.StringIO("\n".join(tags)))
    release_notes.main(["latest-release"])
    assert capsys.readouterr().out == "v3.61.1\n"
    monkeypatch.setattr(sys, "stdin", io.StringIO(""))
    release_notes.main(["latest-release"])
    assert capsys.readouterr().out == ""


def test_name_from_titles():
    name = release_notes.name_from_titles
    assert name([]) == ""
    assert name(["[later] fix: one thing"]) == "fix: one thing"
    assert name(["chore(deps): a", "fix(deps): b"]) == "Dependency updates"
    assert (
        name(["chore(deps-dev): pytest-cov", "chore(deps): c"]) == "Dependency updates"
    )
    # The first meaningful title, skipping dependency updates and generic
    # "Release: …" counts.
    assert (
        name(["chore(deps): a", "Release: 2 fixes", "feat: real"])
        == "feat: real (+2 more)"
    )
    assert name(["Release: 2 fixes", "chore(deps): a"]) == "Release: 2 fixes (+1 more)"
    long = name(["feat: " + "word " * 30, "fix: x"])
    assert len(long) <= release_notes.MAX_TITLE and long.endswith("… (+1 more)")


def test_versions_json(monkeypatch, capsys):
    tags = ["v3.37.0", "v3.9.9", "v3.36.1", "draft", "v0.5.0", ""]
    assert release_notes.versions_list("3.38.0", tags) == [
        "3.38.0",
        "3.37.0",
        "3.36.1",
        "3.9.9",
        "0.5.0",
    ]
    # The version being released already listed: once.
    assert release_notes.versions_list("3.37.0", ["v3.37.0"]) == ["3.37.0"]
    monkeypatch.setattr(sys, "stdin", io.StringIO("v1.0.0\nv1.0.1\n"))
    release_notes.main(["versions-json", "1.1.0"])
    assert capsys.readouterr().out == '["1.1.0", "1.0.1", "1.0.0"]\n'


def test_most_significant_and_security_only_for_dependency_updates():
    name = release_notes.name_from_titles
    assert name(["docs: a", "fix: b", "feat: c", "feat: d"]) == "feat: c (+3 more)"
    assert (
        name(["feat: c", "GPX tracks from cameras"])
        == "GPX tracks from cameras (+1 more)"
    )
    assert name(["ci: x", "fix: b"]) == "fix: b (+1 more)"
    fix = release_notes.is_security_fix
    assert fix("chore(deps): update security patches [security] [security]")
    assert not fix("feat(security): log failures with [SECURITY] tag")
    notes = "* feat(security): add [SECURITY] logging by @e in u/1\n"
    assert release_notes.release_name("1.40.0", "", notes) == (
        "v1.40.0 — feat(security): add [SECURITY] logging"
    )


def test_already_released(capsys, tmp_path):
    notes = "## Summary\n\n**GPS import**\n- Old fix, already out.\n\n## Docker Image\n"
    stale = "# Old title\n\n**GPS import**\n- Old fix, already out.\n- New fix.\n"
    found = release_notes.already_released(stale, notes, "v3.42.0 — Old title")
    # The title and the released line; the shared section heading and the
    # new line are not flagged.
    assert found == ["# Old title", "- Old fix, already out."]
    fresh = "# New title\n\n**GPS import**\n- New fix.\n"
    assert release_notes.already_released(fresh, notes, "v3.42.0 — Old title") == []
    # A release named after its version only: no title to compare.
    assert release_notes.already_released("# v3.42.0\n", "", "v3.42.0") == []

    summary_file = tmp_path / "next.md"
    notes_file = tmp_path / "notes"
    notes_file.write_text(notes, encoding="utf-8")
    summary_file.write_text(stale, encoding="utf-8")
    assert (
        release_notes.main(
            ["already-released", str(summary_file), str(notes_file), "--heading", ""]
        )
        == 1
    )
    assert capsys.readouterr().out == "- Old fix, already out.\n"
    summary_file.write_text(fresh, encoding="utf-8")
    assert (
        release_notes.main(["already-released", str(summary_file), str(notes_file)])
        == 0
    )
    assert capsys.readouterr().out == ""


def test_generated_prs_group_chores_without_losing_commit_details():
    intro = "Release summary\n\n## What's Changed\n"
    deps = (
        "* chore(deps): update package by @renovate in https://github.com/o/r/pull/1\n"
    )
    feature = "* feat: add maps by @pilot in https://github.com/o/r/pull/2\n"
    chore = "* [later] chore: tidy files by @owner in https://github.com/o/r/pull/3\n  * chore: first commit\n  * docs: explain it\n"
    fix = "* fix: keep stamps by @pilot in https://github.com/o/r/pull/4\n"
    security = "* chore(deps): patch [security] by @renovate in https://github.com/o/r/pull/5\n"
    mixed = "* [later] feat: improve maps (+1 more) by @pilot in https://github.com/o/r/pull/6\n  * feat: improve maps\n  * chore: cleanup\n"
    footer = "\n## New Contributors\n* @new made their first contribution in https://github.com/o/r/pull/2\n\n**Full Changelog**: https://github.com/o/r/compare/v1...v2\n"
    notes = intro + deps + feature + chore + fix + security + mixed + footer
    # Older ship-later PRs' "[later] " prefix is dropped from the list.
    chore = chore.replace("* [later] ", "* ", 1)
    mixed = mixed.replace("* [later] ", "* ", 1)
    expected = intro + feature + fix + mixed + deps + chore + security + footer
    assert release_notes.group_prs(notes) == expected
    assert release_notes.group_prs(expected) == expected
    # Reordering does not hide vulnerability fixes from the release title.
    assert release_notes.release_name("2.0.0", "New maps", expected).endswith(
        "[SECURITY]"
    )


def test_generated_prs_drop_the_later_prefix_even_without_reordering():
    notes = (
        "## What's Changed\n"
        "* [later] feat: maps by @p in url\n"
        "  * [later] stays: only the PR line's prefix goes\n"
        "* fix: [later] in the middle stays by @p in url\n"
    )
    assert release_notes.group_prs(notes) == (
        "## What's Changed\n"
        "* feat: maps by @p in url\n"
        "  * [later] stays: only the PR line's prefix goes\n"
        "* fix: [later] in the middle stays by @p in url\n"
    )


def test_generated_pr_grouping_preserves_other_sections_and_untyped_titles():
    before = "## Summary\n* chore: explanation by @someone in https://github.com/o/r/pull/0\n\n"
    notes = "## What's Changed\n\n* chore!: change defaults by @owner in https://github.com/o/r/pull/1\n* A more useful map by @pilot in https://github.com/o/r/pull/2\n\n**Full Changelog**: compare\n"
    result = release_notes.group_prs(before + notes)
    assert result.startswith(before + "## What's Changed\n\n* A more useful map")
    assert result.endswith(
        "* chore!: change defaults by @owner in https://github.com/o/r/pull/1\n\n**Full Changelog**: compare\n"
    )
    assert result.count("https://github.com/o/r/pull/0") == 1


def test_generated_pr_grouping_noop_and_cli(tmp_path):
    for notes in (
        "",
        "No generated PR list\n",
        "## What's Changed\n\n**Full Changelog**: compare\n",
        "## What's Changed\n* feat: maps by @p in url\n* chore: tidy by @p in url\n",
        "## What's Changed\n* chore: first by @p in url\n* chore: second by @p in url\n",
        "## What's Changed\n* fix: a chore problem by @p in url\n",
    ):
        assert release_notes.group_prs(notes) == notes
    path = tmp_path / "notes.md"
    path.write_text(
        "## What's Changed\n* chore: tidy by @p in url\n* fix: maps by @p in url\n",
        encoding="utf-8",
    )
    assert release_notes.main(["group-prs", str(path)]) == 0
    assert (
        path.read_text()
        == "## What's Changed\n* fix: maps by @p in url\n* chore: tidy by @p in url\n"
    )


BASE_SUMMARY = """# Airfield tips

Group passports now have a conversation for each airfield.

**Maintenance**

- Prefetches no longer create competing sign-in forms.
"""


def test_later_body_shows_only_this_batch_entries():
    # next.md keeps everything since the previous release; a ship-later PR
    # must not present the earlier batches' features as its own.
    summary = BASE_SUMMARY + (
        "\n- Planning only: a new Phase 42.\n- Two ideas added to the backlog.\n"
    )
    body = release_notes.body(["docs: plan"], summary, later=True, base=BASE_SUMMARY)
    assert "conversation for each airfield" not in body
    assert "Prefetches" not in body
    assert "**Maintenance**\n\n- Planning only: a new Phase 42." in body
    assert "- Two ideas added to the backlog." in body
    # The release title line is never repeated in the body.
    assert "Airfield tips" not in body


def test_later_body_new_paragraph_and_reworded_entry():
    summary = BASE_SUMMARY.replace(
        "Group passports now have a conversation for each airfield.",
        "Group passports now have a conversation for each airfield.\n\n"
        "Print a personal passport.",
    ).replace("competing sign-in forms.", "competing sign-in forms any more.")
    body = release_notes.body(["feat: print"], summary, later=True, base=BASE_SUMMARY)
    summary_part = body.split("## Summary")[1]
    assert "Print a personal passport." in summary_part
    assert "conversation for each airfield" not in summary_part
    # A reworded earlier entry isn't presented as this batch's news: counted.
    assert "Prefetches" not in summary_part
    assert "rewords one earlier entry" in summary_part


def test_later_body_only_rewordings():
    summary = BASE_SUMMARY.replace("each airfield.", "each airfield they fly to.")
    summary = summary.replace("sign-in forms.", "sign-in forms any more.")
    text, reworded = release_notes.batch_summary(summary, BASE_SUMMARY)
    assert (text, reworded) == ("", 2)
    body = release_notes.body(["docs: reword"], summary, later=True, base=BASE_SUMMARY)
    assert "rewords 2 earlier entries" in body
    assert "adds nothing new" not in body


def test_later_body_list_items_without_blank_lines():
    base = "**Maintenance**\n\n- one\n- two\n"
    summary = "**Maintenance**\n\n- one\n- two\n- three\n"
    assert release_notes.batch_summary(summary, base) == (
        "**Maintenance**\n\n- three",
        0,
    )


def test_later_body_when_batch_only_removed_text():
    summary = "# Airfield tips\n\nGroup passports now have a conversation for each airfield.\n"
    body = release_notes.body(["docs: trim"], summary, later=True, base=BASE_SUMMARY)
    assert "adds nothing new to the release summary" in body
    assert "conversation for each airfield" not in body


def test_later_body_first_batch_after_release_and_unchanged_summary():
    # No base (next.md emptied or new): everything in it is this batch's.
    body = release_notes.body(["feat: x"], BASE_SUMMARY, later=True, base="")
    assert "conversation for each airfield" in body and "Prefetches" in body
    # next.md untouched by the batch: no summary at all, as before.
    assert "## Summary" not in release_notes.body(["feat: x"], None, later=True)


def test_ship_body_keeps_the_whole_summary():
    # A ship PR becomes the release: it lists everything since the last one.
    body = release_notes.body(["feat: x"], BASE_SUMMARY, base=BASE_SUMMARY)
    assert "conversation for each airfield" in body and "Prefetches" in body


def test_body_cli_with_base_summary(monkeypatch, capsys, tmp_path):
    base = tmp_path / "base.md"
    base.write_text(BASE_SUMMARY, encoding="utf-8")
    new = tmp_path / "next.md"
    new.write_text(BASE_SUMMARY + "\n- New entry.\n", encoding="utf-8")
    monkeypatch.setattr(sys, "stdin", io.StringIO("docs: a\n"))
    release_notes.main(
        [
            "body",
            "--later",
            "--summary-file",
            str(new),
            "--base-summary-file",
            str(base),
        ]
    )
    out = capsys.readouterr().out
    assert "- New entry." in out and "conversation for each airfield" not in out


def test_later_body_merged_rewording_and_tight_lists():
    base = (
        "Friends with passport-only accounts can also create and edit their own\n"
        "passports, add missing airfields and prepare a linked next edition.\n"
    )
    summary = (
        "An airfield passport is a list of places. Friends with passport-only\n"
        "accounts can create and edit their own passports, add missing airfields\n"
        "and prepare a linked next edition.\n\n"
        "**Export my passport data** downloads a ZIP with your visits.\n\n"
        "**Maintenance**\n\n- one new check\n\n- another new check\n"
    )
    text, reworded = release_notes.batch_summary(summary, base)
    assert reworded == 1
    assert text == (
        "**Export my passport data** downloads a ZIP with your visits.\n\n"
        "**Maintenance**\n\n- one new check\n- another new check"
    )


def test_lane_body_names_its_own_branch(monkeypatch, capsys):
    monkeypatch.setattr(sys, "stdin", io.StringIO("feat(places): add collections\n"))
    release_notes.main(["body", "--later", "--branch", "ship-later--phase42"])
    out = capsys.readouterr().out
    assert out.startswith("Auto-opened from `ship-later--phase42`")
    # Without a branch, a --later body keeps naming ship-later.
    assert release_notes.body(["fix: a"], None, later=True).startswith(
        "Auto-opened from `ship-later`"
    )
