# SPDX-FileCopyrightText: 2026 Mikey Sklar for Adafruit Industries
#
# SPDX-License-Identifier: MIT

"""Check new and changed Adafruit PCB designs for open nets with KiCad DRC.

Looks at public ``adafruit`` repos with "PCB" in the name for pushes to the default
branch in the last ``--since`` hours that add or change an Eagle ``.brd`` or KiCad
``.kicad_pcb`` file.
Each changed board is imported with ``kicad-cli`` (Eagle boards are converted first),
checked with DRC, and filtered down to the kind of fault that breaks real boards:
an unconnected signal or power net where the same net also has a dangling track or
via. That is a track that stops short of the pad it should reach.

Each board with findings gets one issue in its own repo, tagging the reviewers. A
fingerprint hidden in the issue body keeps the same gap from being reported again,
including after the issue is closed. A gap that moves counts as a new gap.

Boards that were published before this check existed are never looked at: only
pushes inside the time window are read. The window is longer than the time between
runs because GitHub can list a push event a few hours late.

    python -m adabot.pcb_drc [--since HOURS] [--repo NAME] [--dry-run]

Needs ``kicad-cli`` (KiCad 10) on the PATH and ``ADABOT_GITHUB_ACCESS_TOKEN`` set to
a token that can open issues on adafruit repos.
"""

import argparse
import dataclasses
import datetime
import hashlib
import json
import logging
import os
import pathlib
import re
import subprocess
import sys
import tempfile
import urllib.parse

import requests

from adabot import github_requests as gh_reqs

BOARD_EXTENSIONS = (".brd", ".kicad_pcb")
GROUND_NETS = {"GND", "AGND", "DGND", "GNDA", "GNDD", "PGND"}
DANGLING_CHECKS = ("track_dangling", "via_dangling")
DEFAULT_REVIEWERS = "ladyada mikeysklar"
DEFAULT_HOURS = 48
MARKER = "adabot-pcb-drc"
RAW_URL = "https://raw.githubusercontent.com/adafruit/{repo}/{sha}/{path}"
IMPORT_TIMEOUT = 300
DRC_TIMEOUT = 900

logger = logging.getLogger(__name__)


@dataclasses.dataclass
class Finding:
    """One gap: the two KiCad items DRC could not connect, and the dangling checks."""

    net: str
    items: list = dataclasses.field(default_factory=list)
    dangling_checks: list = dataclasses.field(default_factory=list)


def net_of(description):
    """Return the net name in a KiCad item description, e.g. ``Track [3.3V] on F.Cu``."""
    match = re.search(r"\[(.*)\] (?:on|of) ", description)
    return match.group(1) if match else ""


def is_board(path):
    """Return True if ``path`` is an Eagle or KiCad board file."""
    return path.lower().endswith(BOARD_EXTENSIONS)


def is_eagle(path):
    """Return True if ``path`` is an Eagle board file."""
    return path.lower().endswith(".brd")


def find_open_nets(report):
    """Return the findings worth reporting from one KiCad DRC JSON report.

    A finding is an ``unconnected_items`` entry on a signal or power net (not ground
    only) where some item on the same net is also flagged ``track_dangling`` or
    ``via_dangling``. Each entry is one gap, so a net with two gaps gives two findings.
    """
    dangling = {}
    for violation in report.get("violations", []):
        if violation.get("type") in DANGLING_CHECKS:
            for item in violation.get("items", []):
                dangling.setdefault(net_of(item["description"]), set()).add(
                    violation["type"]
                )
    findings = []
    for entry in report.get("unconnected_items", []):
        items = entry.get("items", [])
        net = net_of(items[0]["description"]) if items else ""
        if net and net not in GROUND_NETS and net in dangling:
            findings.append(Finding(net, items, sorted(dangling[net])))
    return findings


def fingerprint(repo, path, finding):
    """Return a stable id for one finding, hidden in the issue body to avoid repeats.

    The id covers the net and where its items are, rounded to 0.1 mm, so a new gap on
    a net that was reported before still gets its own issue.
    """
    places = sorted(
        f"{item['pos']['x']:.1f},{item['pos']['y']:.1f}" for item in finding.items
    )
    key = "|".join([repo, path, finding.net, *places])
    return hashlib.sha1(key.encode()).hexdigest()[:12]


def _github_time(moment):
    """Return ``moment`` in the time format GitHub uses in searches and events."""
    return f"{moment:%Y-%m-%dT%H:%M:%SZ}"


def _repo_api(repo, endpoint=""):
    """Return the GitHub API path for an adafruit repo, or for one of its endpoints."""
    return f"/repos/adafruit/{repo}{endpoint}"


def _get_json(url, **params):
    """Return the JSON of a GitHub API GET, or None after logging a failure.

    A repo with nothing pushed yet answers 409; that is not a failure.
    """
    response = gh_reqs.get(url, params=params)
    if response.status_code == 409:
        logger.info("GET %s: repo is empty", url)
        return None
    if not response.ok:
        logger.error("GET %s failed: %s", url, response.status_code)
        return None
    return response.json()


def changed_repos(since):
    """Return the public adafruit PCB repos pushed since ``since``.

    The result maps each repo name to its default branch. Archived repos and repos
    with issues turned off are left out.
    """
    query = f"org:adafruit PCB in:name is:public pushed:>={_github_time(since)}"
    repos, page = {}, 1
    while True:
        result = _get_json("/search/repositories", q=query, per_page=100, page=page)
        if not result:
            break
        for repo in result.get("items", []):
            if repo["archived"]:
                continue
            if not repo["has_issues"]:
                logger.warning("%s has issues turned off", repo["name"])
                continue
            repos[repo["name"]] = repo["default_branch"]
        if len(result.get("items", [])) < 100:
            break
        page += 1
    return repos


def _boards_in_tree(repo, branch):
    """Return every board file on ``branch``, mapped to the commit it was read at."""
    commit = _get_json(_repo_api(repo, f"/commits/{branch}"))
    if not commit:
        return {}
    sha = commit["sha"]
    tree = _get_json(_repo_api(repo, f"/git/trees/{sha}"), recursive=1)
    return {
        entry["path"]: sha
        for entry in (tree or {}).get("tree", [])
        if entry["type"] == "blob" and is_board(entry["path"])
    }


def _boards_in_push(repo, before, head):
    """Return the board files a push added or changed, and the ones it removed.

    The added or changed files are mapped to ``head``; the removed ones are a set.
    A renamed board counts as its old path removed and its new path added.
    """
    diff = _get_json(_repo_api(repo, f"/compare/{before}...{head}"))
    changed, removed = {}, set()
    for file in (diff or {}).get("files", []):
        if file["status"] == "renamed" and is_board(file["previous_filename"]):
            removed.add(file["previous_filename"])
        path = file["filename"]
        if not is_board(path):
            continue
        if file["status"] == "removed":
            removed.add(path)
        else:
            changed[path] = head
    return changed, removed


def _recent_events(repo, since):
    """Return the events of ``repo`` since ``since``, oldest first."""
    stamp = _github_time(since)
    events = []
    for page in (1, 2, 3):  # the API keeps at most 300 events
        batch = _get_json(_repo_api(repo, "/events"), per_page=100, page=page)
        events += [event for event in batch or [] if event["created_at"] >= stamp]
        if not batch or len(batch) < 100 or batch[-1]["created_at"] < stamp:
            break
    return list(reversed(events))


def _starts_branch(event, branch):
    """Return True if ``event`` creates the repo or ``branch``, or makes it public.

    Any of these means every board on the branch is new to this check.
    """
    payload = event.get("payload", {})
    if event["type"] == "PublicEvent":
        return True
    if event["type"] == "CreateEvent":
        return payload.get("ref_type") == "repository" or (
            payload.get("ref_type") == "branch" and payload.get("ref") == branch
        )
    if event["type"] == "PushEvent" and payload.get("ref") == f"refs/heads/{branch}":
        before = payload.get("before")
        return not before or set(before) == {"0"}
    return False


def changed_boards(repo, branch, since):
    """Return the board files added or changed on ``branch`` by pushes since ``since``.

    This uses the repo's push events, which carry the push time, so a commit made days
    before it was pushed is still caught. A new repo has no push event for its first
    push, only a create event, and pushes made while a repo was private are not
    listed once it is public. After either of those, every board on the branch as it
    is now counts as new.

    The result maps each board path to the newest pushed commit that has it. Deleted
    boards are left out.
    """
    events = _recent_events(repo, since)
    if any(_starts_branch(event, branch) for event in events):
        return _boards_in_tree(repo, branch)
    boards = {}
    for event in events:
        payload = event.get("payload", {})
        if event["type"] != "PushEvent" or payload.get("ref") != f"refs/heads/{branch}":
            continue
        if not payload.get("head"):
            continue
        changed, removed = _boards_in_push(repo, payload["before"], payload["head"])
        boards.update(changed)
        for path in removed:
            boards.pop(path, None)
    return boards


def _download(repo, sha, path, destination):
    """Save one file of ``repo`` at ``sha`` to ``destination``; return True on success."""
    url = RAW_URL.format(repo=repo, sha=sha, path=urllib.parse.quote(path))
    response = requests.get(url, timeout=gh_reqs.TIMEOUT)
    if not response.ok:
        return False
    destination.parent.mkdir(parents=True, exist_ok=True)
    destination.write_bytes(response.content)
    return True


def run_drc(repo, sha, path, work):
    """Fetch one board at ``sha``, convert it if it is Eagle, and run KiCad DRC.

    Returns the DRC report as a dict, or None with a logged reason if the board
    could not be checked.
    """
    source = work / "source" / path
    if not _download(repo, sha, path, source):
        logger.error("%s: could not download %s", repo, path)
        return None
    if is_eagle(path):
        if not source.read_bytes()[:200].lstrip().startswith(b"<?xml"):
            logger.warning("%s: %s is not an Eagle XML board", repo, path)
            return None
        board = work / "kicad" / (pathlib.Path(path).stem + ".kicad_pcb")
        board.parent.mkdir(parents=True, exist_ok=True)
        result = subprocess.run(
            [
                "kicad-cli",
                "pcb",
                "import",
                "--format",
                "eagle",
                str(source),
                "-o",
                str(board),
            ],
            capture_output=True,
            text=True,
            timeout=IMPORT_TIMEOUT,
            check=False,
        )
        if result.returncode or not board.exists():
            logger.error(
                "%s: import of %s failed: %s", repo, path, result.stderr[-200:]
            )
            return None
        # Eagle layers with no KiCad match land on UNDEFINED, which kicad-cli refuses
        # to load, so they are moved to a comments layer.
        text = board.read_text(errors="replace")
        if '(layer "UNDEFINED")' in text:
            board.write_text(text.replace('(layer "UNDEFINED")', '(layer "Cmts.User")'))
    else:
        board = source
        # The project and custom rules files carry the board's DRC settings.
        stem = path[: -len(".kicad_pcb")]
        for extension in (".kicad_pro", ".kicad_dru"):
            _download(repo, sha, stem + extension, work / "source" / (stem + extension))

    report_file = work / "drc.json"
    subprocess.run(
        [
            "kicad-cli",
            "pcb",
            "drc",
            "--refill-zones",
            "--severity-error",
            "--severity-warning",
            "--format",
            "json",
            "-o",
            str(report_file),
            str(board),
        ],
        capture_output=True,
        text=True,
        timeout=DRC_TIMEOUT,
        check=False,
    )
    if not report_file.exists():
        logger.error("%s: DRC of %s produced no report", repo, path)
        return None
    return json.loads(report_file.read_text())


def _describe(item, eagle):
    """Return the item's text and location, in Eagle coordinates for Eagle boards.

    The Eagle import keeps x and flips y, so Eagle (x, y) is KiCad (x, -y).
    """
    text = re.sub(r", length [\d.]+ mm", "", item["description"])
    x, y = item["pos"]["x"], item["pos"]["y"]
    if eagle:
        y = -y
    return f"{text} at ({x:.2f}, {y:.2f})"


def issue_text(repo, path, sha, findings):
    """Return the title and body of the issue for one board's findings."""
    nets = ", ".join(dict.fromkeys(finding.net for finding in findings))
    title = f"Possible open net: {nets} ({pathlib.PurePosixPath(path).name})"
    eagle = is_eagle(path)
    rows = [
        f"| {finding.net} | {_describe(finding.items[0], eagle)} | "
        f"{_describe(finding.items[-1], eagle)} | "
        f"unconnected_items, {', '.join(finding.dangling_checks)} |"
        for finding in findings
    ]
    units = "Eagle" if eagle else "KiCad"
    reviewers = os.environ.get("PCB_DRC_REVIEWERS") or DEFAULT_REVIEWERS
    mentions = " ".join(f"@{name}" for name in reviewers.split())
    lines = [
        f"{mentions} adabot's KiCad DRC check found a track that may not reach its "
        "pad. Please review.",
        "",
        "| net | from | to | DRC |",
        "|---|---|---|---|",
        *rows,
        "",
        f"Board: `{path}` at {sha[:7]}. Locations are {units} coordinates in mm.",
    ]
    run_id = os.environ.get("GITHUB_RUN_ID")
    if run_id:
        server = os.environ.get("GITHUB_SERVER_URL", "https://github.com")
        lines.append(
            f"Run: {server}/{os.environ.get('GITHUB_REPOSITORY', 'adafruit/adabot')}"
            f"/actions/runs/{run_id}"
        )
    lines += [
        "",
        "If this is intended, close this issue. The same gap will not be "
        "reported again.",
        "",
        *(
            f"<!-- {MARKER}: {fingerprint(repo, path, finding)} -->"
            for finding in findings
        ),
    ]
    return title, "\n".join(lines)


def reported_fingerprints(repo):
    """Return the fingerprints in every issue of ``repo``, open or closed.

    Returns None if any page of the issue list could not be read, so that a finding
    is not filed again just because its earlier issue was not seen.
    """
    seen, page = set(), 1
    while True:
        issues = _get_json(
            _repo_api(repo, "/issues"), state="all", per_page=100, page=page
        )
        if not isinstance(issues, list):  # a failed or unreadable page
            return None
        for issue in issues:
            seen.update(
                re.findall(MARKER + r": ([0-9a-f]{12})", issue.get("body") or "")
            )
        if len(issues) < 100:
            break
        page += 1
    return seen


def _check_board(repo, sha, path):
    """Return the findings for one board, or an empty list if it could not be checked.

    A board that hangs KiCad or gives a report in an unexpected shape is logged and
    skipped, so it does not stop the other boards.
    """
    logger.info("%s: checking %s at %s", repo, path, sha[:7])
    try:
        with tempfile.TemporaryDirectory() as temporary_directory:
            report = run_drc(repo, sha, path, pathlib.Path(temporary_directory))
        return find_open_nets(report) if report else []
    except Exception:  # pylint: disable=broad-exception-caught
        logger.exception("%s: could not check %s", repo, path)
        return []


def check_repo(repo, branch, since, dry_run):
    """Check every changed board in one repo and report new findings.

    Returns the number of issues opened (or printed, in a dry run).
    """
    boards = changed_boards(repo, branch, since)
    if not boards:
        return 0
    seen = None
    opened = 0
    for path, sha in sorted(boards.items()):
        findings = _check_board(repo, sha, path)
        if not findings:
            continue
        if seen is None:
            seen = reported_fingerprints(repo)
            if seen is None:
                logger.error("%s: could not read existing issues, not reporting", repo)
                return opened
        findings = [
            finding
            for finding in findings
            if fingerprint(repo, path, finding) not in seen
        ]
        if not findings:
            logger.info("%s: %s findings already reported", repo, path)
            continue
        title, body = issue_text(repo, path, sha, findings)
        if dry_run:
            print(f"--- would open in adafruit/{repo}: {title}\n{body}\n")
            opened += 1
            continue
        response = gh_reqs.post(
            _repo_api(repo, "/issues"), json={"title": title, "body": body}
        )
        if response.ok:
            logger.info("%s: opened %s", repo, response.json().get("html_url"))
            opened += 1
        else:
            logger.error("%s: could not open issue: %s", repo, response.status_code)
    return opened


class _ErrorCount(logging.Handler):
    """The logging handler that counts messages at error level or above."""

    def __init__(self):
        super().__init__(logging.ERROR)
        self.count = 0

    def emit(self, record):
        self.count += 1


def _check_all(args):
    """Check every repo the arguments select and return the number of issues."""
    since = datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(
        hours=args.since
    )
    if args.repo:
        repo_info = _get_json(_repo_api(args.repo))
        if not repo_info:
            return 0
        if not repo_info["has_issues"]:
            logger.warning("%s has issues turned off", args.repo)
            return 0
        repos = {args.repo: repo_info["default_branch"]}
    else:
        repos = changed_repos(since)
    logger.info(
        "%d repos pushed since %s", len(repos), since.isoformat(timespec="minutes")
    )
    opened = 0
    for repo, branch in repos.items():
        # One repo with a network error or an odd API response must not stop the rest.
        try:
            opened += check_repo(repo, branch, since, args.dry_run)
        except Exception:  # pylint: disable=broad-exception-caught
            logger.exception("%s: check failed", repo)
    return opened


def main(argv=None):
    """Run the check from the command line and return the exit status."""
    parser = argparse.ArgumentParser(description=__doc__.split("\n", 1)[0])
    parser.add_argument(
        "--since",
        type=float,
        default=DEFAULT_HOURS,
        help=f"look back this many hours of pushes (default {DEFAULT_HOURS})",
    )
    parser.add_argument("--repo", help="check only this repo, e.g. Adafruit-Foo-PCB")
    parser.add_argument(
        "--dry-run", action="store_true", help="print issues instead of opening them"
    )
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s")
    errors = _ErrorCount()
    logging.getLogger().addHandler(errors)
    try:
        opened = _check_all(args)
    finally:
        logging.getLogger().removeHandler(errors)
    logger.info("%d issues %s", opened, "to open" if args.dry_run else "opened")
    if errors.count:
        logger.info("%d problems logged above, failing the run", errors.count)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
