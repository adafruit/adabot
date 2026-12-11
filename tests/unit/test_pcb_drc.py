# SPDX-FileCopyrightText: 2026 Mikey Sklar for Adafruit Industries
#
# SPDX-License-Identifier: MIT

"""Unit tests for 'adabot/pcb_drc.py'

The reports are cut down from real KiCad 10 DRC output on published Adafruit boards.
"""

import types

import pytest  # pylint: disable=unused-import

from adabot import pcb_drc


def _item(description, x=0.0, y=0.0):
    return {"description": description, "pos": {"x": x, "y": y}}


def _unconnected(*items):
    return {"type": "unconnected_items", "items": list(items)}


def _violation(kind, *items):
    return {"type": kind, "items": list(items)}


# BMP585 rev B: the 3.3V track stops short. Confirmed on hardware.
BMP585 = {
    "unconnected_items": [
        _unconnected(
            _item("Pad 2 [GND] of SJ1 on B.Cu", 17.78, -7.11),
            _item("Pad 1 [GND] of CONN3 on F.Cu", 20.22, -7.39),
        ),
        _unconnected(
            _item("Track [3.3V] on F.Cu, length 2.5010 mm", 15.75, -14.73),
            _item("Track [3.3V] on F.Cu, length 1.1040 mm", 12.45, -14.73),
        ),
    ],
    "violations": [
        _violation(
            "track_dangling",
            _item("Track [3.3V] on F.Cu, length 1.1040 mm", 12.45, -14.73),
        ),
        _violation("silk_overlap", _item("Segment on F.Silkscreen")),
    ],
}

# Fruit Jam Touch Deck rev B: button vias with no bottom track to the header.
TOUCH_DECK = {
    "unconnected_items": [
        _unconnected(
            _item("Track [BUTTON_43] on F.Cu, length 2.8737 mm", 50.8, -14.097),
            _item("Pad 22 [BUTTON_43] of J1 on B.Cu", 36.5125, -11.684),
        ),
    ],
    "violations": [
        _violation(
            "via_dangling", _item("Via [BUTTON_43] on F.Cu - B.Cu", 50.8, -14.61)
        ),
        _violation("via_dangling", _item("Via [3.3V] on F.Cu - B.Cu", 26.35, -9.53)),
    ],
}

# DotStar 2020 8x8: VDD pour pieces on the board edge, nothing dangling. Noise.
DOTSTAR = {
    "unconnected_items": [
        _unconnected(
            _item("Zone [VDD] on F.Cu, priority 6", 25.5, 0.1),
            _item("Zone [VDD] on F.Cu, priority 6", 25.5, 0.1),
        ),
    ],
    "violations": [],
}


def test_net_of():
    """Net names come from the brackets in an item description."""
    assert pcb_drc.net_of("Track [3.3V] on F.Cu, length 2.5010 mm") == "3.3V"
    assert pcb_drc.net_of("Pad 22 [BUTTON_43] of J1 on B.Cu") == "BUTTON_43"
    assert pcb_drc.net_of("Segment on F.Silkscreen") == ""
    assert pcb_drc.net_of("Track [D[0]] on F.Cu, length 1.0 mm") == "D[0]"
    assert pcb_drc.net_of("Pad 3 [A[7]] of U1 on F.Cu") == "A[7]"


def test_keeps_track_that_stops_short():
    """An open signal net with a dangling track is kept; the ground-only one is not."""
    findings = pcb_drc.find_open_nets(BMP585)
    assert [finding.net for finding in findings] == ["3.3V"]
    assert findings[0].dangling_checks == ["track_dangling"]


def test_keeps_dangling_via():
    """An open signal net with a dangling via on the same net is kept."""
    findings = pcb_drc.find_open_nets(TOUCH_DECK)
    assert [finding.net for finding in findings] == ["BUTTON_43"]
    assert findings[0].dangling_checks == ["via_dangling"]


def test_drops_open_net_without_dangling_copper():
    """An open net with nothing dangling on it is import noise."""
    assert not pcb_drc.find_open_nets(DOTSTAR)


SECOND_GAP = _unconnected(
    _item("Pad 1 [3.3V] of U1 on F.Cu", 60.0, -60.0),
    _item("Via [3.3V] on F.Cu - B.Cu", 61.0, -60.0),
)


def test_two_gaps_on_one_net(monkeypatch):
    """Each gap gets its own row and fingerprint; the title names the net once."""
    monkeypatch.delenv("GITHUB_RUN_ID", raising=False)
    report = {
        "unconnected_items": BMP585["unconnected_items"] + [SECOND_GAP],
        "violations": BMP585["violations"],
    }
    findings = pcb_drc.find_open_nets(report)
    assert [finding.net for finding in findings] == ["3.3V", "3.3V"]
    title, body = pcb_drc.issue_text("Repo-PCB", "board.brd", "6ce79de0", findings)
    assert title == "Possible open net: 3.3V (board.brd)"
    assert (
        "| 3.3V | Pad 1 [3.3V] of U1 on F.Cu at (60.00, 60.00) | "
        "Via [3.3V] on F.Cu - B.Cu at (61.00, 60.00) |" in body
    )
    first, second = (
        pcb_drc.fingerprint("Repo-PCB", "board.brd", finding) for finding in findings
    )
    assert first != second
    # Fixing the second gap leaves the first gap's fingerprint unchanged.
    alone = pcb_drc.find_open_nets(BMP585)
    assert pcb_drc.fingerprint("Repo-PCB", "board.brd", alone[0]) == first


def test_drops_empty_report():
    """A clean report has no findings."""
    assert not pcb_drc.find_open_nets({"unconnected_items": [], "violations": []})


def test_fingerprint_is_stable():
    """A gap keeps its fingerprint; a moved gap or another board gets a new one."""

    def finding(x):
        return pcb_drc.Finding("3.3V", [_item("Track [3.3V]", x, -14.73)])

    first = pcb_drc.fingerprint("Repo-PCB", "board.brd", finding(15.75))
    assert len(first) == 12
    assert first == pcb_drc.fingerprint("Repo-PCB", "board.brd", finding(15.7501))
    assert first != pcb_drc.fingerprint("Repo-PCB", "board.brd", finding(20.0))
    assert first != pcb_drc.fingerprint("Repo-PCB", "other.brd", finding(15.75))


def test_issue_text(monkeypatch):
    """The issue tags the reviewers, uses Eagle coordinates and hides the fingerprint."""
    monkeypatch.delenv("GITHUB_RUN_ID", raising=False)
    monkeypatch.delenv("PCB_DRC_REVIEWERS", raising=False)
    findings = pcb_drc.find_open_nets(BMP585)
    title, body = pcb_drc.issue_text(
        "Repo-PCB", "board rev B.brd", "6ce79de0", findings
    )
    assert title == "Possible open net: 3.3V (board rev B.brd)"
    assert "@ladyada @mikeysklar" in body
    assert "Track [3.3V] on F.Cu at (15.75, 14.73)" in body
    assert "length" not in body
    assert "Locations are Eagle coordinates in mm." in body
    assert pcb_drc.fingerprint("Repo-PCB", "board rev B.brd", findings[0]) in body


def test_issue_text_reviewers_from_environment(monkeypatch):
    """PCB_DRC_REVIEWERS replaces the default reviewers."""
    monkeypatch.setenv("PCB_DRC_REVIEWERS", "alice  bob")
    findings = pcb_drc.find_open_nets(BMP585)
    _, body = pcb_drc.issue_text("Repo-PCB", "board.brd", "6ce79de0", findings)
    assert body.startswith("@alice @bob ")
    assert "ladyada" not in body


def test_issue_text_kicad_board(monkeypatch):
    """KiCad boards keep KiCad coordinates."""
    monkeypatch.delenv("GITHUB_RUN_ID", raising=False)
    findings = pcb_drc.find_open_nets(BMP585)
    _, body = pcb_drc.issue_text("Repo-PCB", "board.kicad_pcb", "6ce79de0", findings)
    assert "at (15.75, -14.73)" in body
    assert "Locations are KiCad coordinates in mm." in body


def _fake_api(monkeypatch, responses):
    """Answer pcb_drc's GitHub GETs from a dict of url -> json."""

    def fake_get_json(url, **params):  # pylint: disable=unused-argument
        if url.endswith("/events") and params.get("page", 1) > 1:
            return []
        return responses.get(url)

    monkeypatch.setattr(pcb_drc, "_get_json", fake_get_json)


SINCE = pcb_drc.datetime.datetime(2026, 12, 1, tzinfo=pcb_drc.datetime.timezone.utc)
REPO = "/repos/adafruit/Foo-PCB"


def test_changed_boards_from_pushes(monkeypatch):
    """Pushes to the default branch inside the window count; the newest push wins."""
    _fake_api(
        monkeypatch,
        {
            f"{REPO}/events": [  # newest first, like the API
                {
                    "type": "PushEvent",
                    "created_at": "2026-12-03T00:00:00Z",
                    "payload": {"ref": "refs/heads/main", "before": "b2", "head": "c3"},
                },
                {
                    "type": "PushEvent",
                    "created_at": "2026-12-02T00:00:00Z",
                    "payload": {"ref": "refs/heads/wip", "before": "x1", "head": "x2"},
                },
                {
                    "type": "PushEvent",
                    "created_at": "2026-12-02T00:00:00Z",
                    "payload": {"ref": "refs/heads/main", "before": "a1", "head": "b2"},
                },
                {
                    "type": "PushEvent",
                    "created_at": "2026-11-20T00:00:00Z",
                    "payload": {"ref": "refs/heads/main", "before": "z0", "head": "a1"},
                },
            ],
            f"{REPO}/compare/a1...b2": {
                "files": [
                    {"filename": "Foo rev A.brd", "status": "added"},
                    {"filename": "Old.brd", "status": "added"},
                    {"filename": "README.md", "status": "modified"},
                ]
            },
            f"{REPO}/compare/b2...c3": {
                "files": [
                    {"filename": "Foo rev A.brd", "status": "modified"},
                    {"filename": "Old.brd", "status": "removed"},
                    {
                        "filename": "Bar rev B.brd",
                        "previous_filename": "Bar.brd",
                        "status": "renamed",
                    },
                ]
            },
            # Outside the window: its board must not be checked.
            f"{REPO}/compare/z0...a1": {
                "files": [{"filename": "Before.brd", "status": "added"}]
            },
        },
    )
    assert pcb_drc.changed_boards("Foo-PCB", "main", SINCE) == {
        "Foo rev A.brd": "c3",
        "Bar rev B.brd": "c3",
    }


def test_changed_boards_new_repo(monkeypatch):
    """A new repo has only a create event; every board in it is new."""
    _fake_api(
        monkeypatch,
        {
            f"{REPO}/events": [
                {
                    "type": "CreateEvent",
                    "created_at": "2026-12-04T00:00:00Z",
                    "payload": {"ref": "main", "ref_type": "repository"},
                },
            ],
            f"{REPO}/commits/main": {"sha": "d4"},
            f"{REPO}/git/trees/d4": {
                "tree": [
                    {"path": "Foo.brd", "type": "blob"},
                    {"path": "Foo.sch", "type": "blob"},
                    {"path": "kicad/Foo.kicad_pcb", "type": "blob"},
                ]
            },
        },
    )
    assert pcb_drc.changed_boards("Foo-PCB", "main", SINCE) == {
        "Foo.brd": "d4",
        "kicad/Foo.kicad_pcb": "d4",
    }


def test_changed_boards_reads_tree_once(monkeypatch):
    """A new repo's create events and first push read the file tree only once."""
    reads = []

    def boards_in_tree(repo, branch):
        reads.append((repo, branch))
        return {"Foo.brd": "d4"}

    _fake_api(
        monkeypatch,
        {
            f"{REPO}/events": [
                {
                    "type": "PushEvent",
                    "created_at": "2026-12-04T00:02:00Z",
                    "payload": {
                        "ref": "refs/heads/main",
                        "before": "0" * 40,
                        "head": "d4",
                    },
                },
                {
                    "type": "CreateEvent",
                    "created_at": "2026-12-04T00:01:00Z",
                    "payload": {"ref": "main", "ref_type": "branch"},
                },
                {
                    "type": "CreateEvent",
                    "created_at": "2026-12-04T00:00:00Z",
                    "payload": {"ref": None, "ref_type": "repository"},
                },
            ],
        },
    )
    monkeypatch.setattr(pcb_drc, "_boards_in_tree", boards_in_tree)
    assert pcb_drc.changed_boards("Foo-PCB", "main", SINCE) == {"Foo.brd": "d4"}
    assert reads == [("Foo-PCB", "main")]


def test_changed_boards_empty_repo(monkeypatch):
    """A repo created with nothing pushed yet has no boards and is not an error."""

    empty = types.SimpleNamespace(status_code=409, ok=False)
    monkeypatch.setattr(pcb_drc.gh_reqs, "get", lambda url, params=None: empty)
    assert (
        pcb_drc._boards_in_tree("Foo-PCB", "main")  # pylint: disable=protected-access
        == {}
    )


def test_changed_boards_made_public(monkeypatch):
    """A repo made public counts every board as new, as private pushes are not listed."""
    _fake_api(
        monkeypatch,
        {
            f"{REPO}/events": [
                {"type": "PublicEvent", "created_at": "2026-12-04T00:00:00Z"},
            ],
            f"{REPO}/commits/main": {"sha": "e5"},
            f"{REPO}/git/trees/e5": {"tree": [{"path": "Foo.brd", "type": "blob"}]},
        },
    )
    assert pcb_drc.changed_boards("Foo-PCB", "main", SINCE) == {"Foo.brd": "e5"}


def _two_boards(monkeypatch, run_drc):
    """Make check_repo see two changed boards and run ``run_drc`` on each."""
    monkeypatch.setattr(
        pcb_drc,
        "changed_boards",
        lambda repo, branch, since: {"a.brd": "a1", "b.brd": "b2"},
    )
    monkeypatch.setattr(pcb_drc, "run_drc", run_drc)


def test_check_repo_skips_when_issue_list_fails(monkeypatch):
    """If the existing issues can't be read, nothing is reported."""
    _two_boards(monkeypatch, lambda repo, sha, path, work: BMP585)
    monkeypatch.setattr(pcb_drc, "_get_json", lambda url, **params: None)
    assert pcb_drc.check_repo("Foo-PCB", "main", SINCE, dry_run=True) == 0


def test_check_repo_skips_reported_findings(monkeypatch):
    """A finding whose fingerprint is in an earlier issue is not reported again."""
    _two_boards(monkeypatch, lambda repo, sha, path, work: BMP585)
    marker = pcb_drc.fingerprint("Foo-PCB", "a.brd", pcb_drc.find_open_nets(BMP585)[0])
    old_issue = {"body": f"<!-- {pcb_drc.MARKER}: {marker} -->"}
    monkeypatch.setattr(pcb_drc, "_get_json", lambda url, **params: [old_issue])
    assert pcb_drc.check_repo("Foo-PCB", "main", SINCE, dry_run=True) == 1


def test_check_repo_survives_bad_board(monkeypatch):
    """A board that times out in KiCad is logged and the next board is still checked."""

    def run_drc(repo, sha, path, work):  # pylint: disable=unused-argument
        if path == "a.brd":
            raise pcb_drc.subprocess.TimeoutExpired("kicad-cli", 900)
        return BMP585

    _two_boards(monkeypatch, run_drc)
    monkeypatch.setattr(pcb_drc, "_get_json", lambda url, **params: [])
    assert pcb_drc.check_repo("Foo-PCB", "main", SINCE, dry_run=True) == 1


def test_main_fails_when_anything_failed(monkeypatch):
    """Any error during the run makes the job exit non-zero."""
    monkeypatch.setattr(pcb_drc, "changed_repos", lambda since: {"Foo-PCB": "main"})

    def check_repo(repo, branch, since, dry_run):
        raise RuntimeError("network down")

    monkeypatch.setattr(pcb_drc, "check_repo", check_repo)
    assert pcb_drc.main(["--dry-run"]) == 1


def test_main_passes_when_clean(monkeypatch):
    """A run with no errors exits zero."""
    monkeypatch.setattr(pcb_drc, "changed_repos", lambda since: {"Foo-PCB": "main"})
    monkeypatch.setattr(pcb_drc, "check_repo", lambda *args: 0)
    assert pcb_drc.main(["--dry-run"]) == 0


def test_check_repo_survives_odd_report(monkeypatch):
    """A DRC report in an unexpected shape is logged and the next board is checked."""

    def run_drc(repo, sha, path, work):  # pylint: disable=unused-argument
        if path == "a.brd":
            return {"unconnected_items": [{"items": [{"no": "description"}]}]}
        return BMP585

    _two_boards(monkeypatch, run_drc)
    monkeypatch.setattr(pcb_drc, "_get_json", lambda url, **params: [])
    assert pcb_drc.check_repo("Foo-PCB", "main", SINCE, dry_run=True) == 1


def test_main_keeps_going_after_a_failed_repo(monkeypatch):
    """A repo that fails is logged, the next repo is still checked, and the run fails."""
    monkeypatch.setattr(
        pcb_drc, "changed_repos", lambda since: {"Bad-PCB": "main", "Good-PCB": "main"}
    )
    checked = []

    def check_repo(repo, branch, since, dry_run):  # pylint: disable=unused-argument
        checked.append(repo)
        if repo == "Bad-PCB":
            raise KeyError("created_at")
        return 1

    monkeypatch.setattr(pcb_drc, "check_repo", check_repo)
    assert pcb_drc.main(["--dry-run"]) == 1
    assert checked == ["Bad-PCB", "Good-PCB"]


def test_changed_repos_skips_archived_and_no_issues(monkeypatch):
    """Archived repos and repos with issues turned off are not checked."""

    def repo(name, archived=False, has_issues=True):
        return {
            "name": name,
            "archived": archived,
            "has_issues": has_issues,
            "default_branch": "main",
        }

    found = {
        "items": [
            repo("Foo-PCB"),
            repo("Old-PCB", archived=True),
            repo("Quiet-PCB", has_issues=False),
        ]
    }
    monkeypatch.setattr(pcb_drc, "_get_json", lambda url, **params: found)
    assert pcb_drc.changed_repos(SINCE) == {"Foo-PCB": "main"}


def _fake_kicad(monkeypatch, board_bytes):
    """Fake downloads and kicad-cli; return the list of commands and downloads."""
    calls = {"commands": [], "downloads": []}

    def download(repo, sha, path, destination):  # pylint: disable=unused-argument
        calls["downloads"].append(path)
        destination.parent.mkdir(parents=True, exist_ok=True)
        destination.write_bytes(board_bytes)
        return True

    def run(command, **kwargs):  # pylint: disable=unused-argument
        calls["commands"].append(command)
        output = pcb_drc.pathlib.Path(command[command.index("-o") + 1])
        if command[2] == "import":
            output.write_text('(footprint (layer "UNDEFINED"))')
        else:
            calls["drc_input"] = pcb_drc.pathlib.Path(command[-1]).read_text()
            output.write_text('{"unconnected_items": [], "violations": []}')
        return types.SimpleNamespace(returncode=0, stderr="")

    monkeypatch.setattr(pcb_drc, "_download", download)
    monkeypatch.setattr(pcb_drc.subprocess, "run", run)
    return calls


def test_run_drc_eagle_board(monkeypatch, tmp_path):
    """An Eagle board is imported, its UNDEFINED layer moved, then checked."""
    calls = _fake_kicad(monkeypatch, b'<?xml version="1.0"?><eagle/>')
    report = pcb_drc.run_drc("Foo-PCB", "a1", "Foo.brd", tmp_path)
    assert report == {"unconnected_items": [], "violations": []}
    assert [command[2] for command in calls["commands"]] == ["import", "drc"]
    assert calls["drc_input"] == '(footprint (layer "Cmts.User"))'


def test_run_drc_skips_binary_eagle_board(monkeypatch, tmp_path):
    """An old binary Eagle board is skipped without running KiCad."""
    calls = _fake_kicad(monkeypatch, b"\x10\x80binary")
    assert pcb_drc.run_drc("Foo-PCB", "a1", "Old.brd", tmp_path) is None
    assert not calls["commands"]


def test_run_drc_kicad_board(monkeypatch, tmp_path):
    """A KiCad board is checked as is, with its project and rules files."""
    calls = _fake_kicad(monkeypatch, b"(kicad_pcb)")
    pcb_drc.run_drc("Foo-PCB", "a1", "hw/Foo.kicad_pcb", tmp_path)
    assert calls["downloads"] == [
        "hw/Foo.kicad_pcb",
        "hw/Foo.kicad_pro",
        "hw/Foo.kicad_dru",
    ]
    assert [command[2] for command in calls["commands"]] == ["drc"]


def test_check_repo_opens_issue(monkeypatch):
    """A live run posts one issue per board and counts only the ones that worked."""
    _two_boards(monkeypatch, lambda repo, sha, path, work: BMP585)
    monkeypatch.setattr(pcb_drc, "_get_json", lambda url, **params: [])
    posts = []

    def post(url, json):
        posts.append((url, json["title"]))
        worked = len(posts) == 1
        return types.SimpleNamespace(
            ok=worked, status_code=201 if worked else 410, json=lambda: {}
        )

    monkeypatch.setattr(pcb_drc.gh_reqs, "post", post)
    assert pcb_drc.check_repo("Foo-PCB", "main", SINCE, dry_run=False) == 1
    assert posts == [
        ("/repos/adafruit/Foo-PCB/issues", "Possible open net: 3.3V (a.brd)"),
        ("/repos/adafruit/Foo-PCB/issues", "Possible open net: 3.3V (b.brd)"),
    ]


def test_unreadable_issue_list_is_a_failure(monkeypatch):
    """An issue page that is not a list counts as unread, so nothing is reported."""
    monkeypatch.setattr(pcb_drc, "_get_json", lambda url, **params: {})
    assert pcb_drc.reported_fingerprints("Foo-PCB") is None
