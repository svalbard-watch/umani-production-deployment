"""update_versions.py end to end: image discovery, the registry and GitHub clients
(urllib replaced), release notes, the compose edit and main(). No network."""

import io
import json
import sys
import urllib.error
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import update_versions as uv  # noqa: E402

COMPOSE = """\
services:
  umami:
    image: "ghcr.io/umami-software/umami:postgresql-v2.19.0"  # pinned by the updater
  db:
    image: postgres:17.6-alpine
  proxy:
    image: traefik@sha256:abc
  worker: {}
"""


def test_pick_latest_needs_a_recognisable_current_tag():
    assert uv.pick_latest("latest", ["1.0.0", "2.0.0"]) is None


def test_find_images_reads_compose_files_only(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    (tmp_path / "compose.yml").write_text(COMPOSE)
    (tmp_path / "sub").mkdir()
    (tmp_path / "sub" / "compose.yml").write_text("services:\n  a:\n    image: postgres:17.6-alpine\n")
    (tmp_path / "compose.broken.yml").write_text("services: [unclosed\n")  # skipped
    (tmp_path / "compose.override.yml").write_text("")  # empty file
    (tmp_path / "stack.yml").write_text(COMPOSE)  # not read here (unlike swi-production-deployment)
    (tmp_path / "other.yml").write_text(COMPOSE)

    assert uv.find_images() == [
        ("compose.yml", "ghcr.io/umami-software/umami:postgresql-v2.19.0"),
        ("compose.yml", "postgres:17.6-alpine"),
        ("compose.yml", "traefik@sha256:abc"),
        (str(Path("sub/compose.yml")), "postgres:17.6-alpine"),
    ]


def test_the_repository_compose_files_are_found(monkeypatch):
    monkeypatch.chdir(Path(__file__).resolve().parent.parent)
    files = {f for f, _ in uv.find_images()}
    assert {"compose.yml", str(Path("traefik-testing/compose.yml"))} <= files


# --- registry and GitHub clients ----------------------------------------------------


class FakeResponse(io.BytesIO):
    def __init__(self, data, headers=None):
        super().__init__(json.dumps(data).encode())
        self.headers = headers or {}

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


def http_error(url, code, headers=None):
    return urllib.error.HTTPError(url, code, "error", headers or {}, None)


@pytest.fixture
def web(monkeypatch):
    """urlopen replaced by a queue of answers; every request is recorded."""
    answers, requests = [], []

    def urlopen(req, timeout):
        requests.append(req)
        answer = answers.pop(0)
        if isinstance(answer, Exception):
            raise answer
        return answer

    monkeypatch.setattr(uv.urllib.request, "urlopen", urlopen)
    monkeypatch.delenv("GITHUB_TOKEN", raising=False)
    return answers, requests


def test_get_sends_the_user_agent(web):
    answers, requests = web
    answers.append(FakeResponse({"ok": 1}, {"X": "y"}))
    assert uv._get("https://example.org/x", {"Accept": "a"}) == ({"ok": 1}, {"X": "y"})
    assert requests[0].get_header("User-agent") == "umani-version-updater"
    assert requests[0].get_header("Accept") == "a"


CHALLENGE = 'Bearer realm="https://ghcr.io/token",service="ghcr.io",scope="repository:o/r:pull"'


def test_list_tags_follows_the_auth_challenge_and_pagination(web):
    answers, requests = web
    answers += [
        http_error("u", 401, {"WWW-Authenticate": CHALLENGE}),
        FakeResponse({"token": "T"}),
        FakeResponse({"tags": ["1.0.0"]}, {"Link": '</v2/o/r/tags/list?last=1.0.0&n=1000>; rel="next"'}),
        FakeResponse({"tags": None}),
    ]
    assert uv.list_tags("ghcr.io", "o/r") == ["1.0.0"]
    assert requests[1].full_url == "https://ghcr.io/token?service=ghcr.io&scope=repository%3Ao%2Fr%3Apull"
    assert requests[1].get_header("Authorization") is None  # anonymous without GITHUB_TOKEN
    assert requests[2].get_header("Authorization") == "Bearer T"
    assert requests[3].full_url == "https://ghcr.io/v2/o/r/tags/list?last=1.0.0&n=1000"


def test_token_uses_github_token_for_ghcr_only(web, monkeypatch):
    answers, requests = web
    monkeypatch.setenv("GITHUB_TOKEN", "gh")
    answers += [FakeResponse({"access_token": "A"}), FakeResponse({"token": "B"})]
    assert uv._bearer_token(CHALLENGE) == "A"
    assert requests[0].get_header("Authorization") == "Basic Z2l0aHViLWFjdGlvbnM6Z2g="
    assert uv._bearer_token('Bearer realm="https://auth.docker.io/token",service="x"') == "B"
    assert requests[1].get_header("Authorization") is None


@pytest.mark.parametrize("second", [401, 404])
def test_list_tags_gives_up_after_one_challenge_or_on_other_errors(web, second):
    answers, _ = web
    if second == 401:
        answers += [
            http_error("u", 401, {"WWW-Authenticate": CHALLENGE}),
            FakeResponse({"token": "T"}),
            http_error("u", 401),
        ]
    else:
        answers.append(http_error("u", 404))
    with pytest.raises(urllib.error.HTTPError):
        uv.list_tags("ghcr.io", "o/r")


def test_github_releases_pages_until_a_short_page(web, monkeypatch):
    answers, requests = web
    monkeypatch.setenv("GITHUB_TOKEN", "gh")
    answers += [FakeResponse([{"n": i} for i in range(100)]), FakeResponse([{"n": 100}])]
    assert len(uv.github_releases("umami-software/umami")) == 101
    assert requests[1].full_url.endswith("per_page=100&page=2")
    assert requests[0].get_header("Authorization") == "Bearer gh"


def test_github_releases_stops_after_three_pages(web):
    answers, requests = web
    answers += [FakeResponse([{}] * 100) for _ in range(3)]
    assert len(uv.github_releases("o/r")) == 300
    assert len(requests) == 3


# --- release notes ------------------------------------------------------------------


def release(tag, body="", draft=False, prerelease=False):
    return {
        "tag_name": tag,
        "body": body,
        "draft": draft,
        "prerelease": prerelease,
        "html_url": f"https://github.com/o/r/releases/tag/{tag}",
        "published_at": "2026-11-01T10:00:00Z",
    }


def test_releases_between_skips_drafts_prereleases_and_suffixes():
    releases = [
        release("v17.7.1"),
        release("v17.7.0"),
        release("v17.8.0", draft=True),
        release("v17.8.1", prerelease=True),
        release("v17.9.0-rc1"),
        release("v17.6.9"),  # still the pinned 17.6 line
        release("nightly"),
    ]
    picked = uv.releases_between(releases, (17, 6), (17, 9))
    assert [r["tag_name"] for r in picked] == ["v17.7.1", "v17.7.0"]


CHANGE = {"name": "postgres", "old": "17.6-alpine", "new": "17.7-alpine", "kind": "external"}
NOTES_CONFIG = {"release_notes_repo": "postgres/postgres"}


def test_notes_for_internal_images_link_the_release():
    change = {**CHANGE, "kind": "internal", "notes_url": "https://x/rel"}
    assert uv.render_notes(change, {}).endswith("Release notes: https://x/rel")


def test_notes_without_a_notes_repo():
    assert "No `release_notes_repo` configured" in uv.render_notes(CHANGE, {})
    assert "Update type" not in uv.render_notes(CHANGE, {})


def test_notes_state_the_update_type():
    notes = uv.render_notes({**CHANGE, "update_type": "major"}, {})
    assert "\n\nUpdate type: **major**\n\n" in notes


def test_notes_when_github_fails(monkeypatch):
    def fail(repo):
        raise OSError("timed out")

    monkeypatch.setattr(uv, "github_releases", fail)
    notes = uv.render_notes(CHANGE, NOTES_CONFIG)
    assert "_Could not fetch release notes from postgres/postgres: timed out_" in notes


def test_notes_without_matching_release(monkeypatch):
    monkeypatch.setattr(uv, "github_releases", lambda repo: [release("v17.5")])
    assert "No matching releases found" in uv.render_notes(CHANGE, NOTES_CONFIG)


def test_notes_list_releases_and_truncate_long_bodies(monkeypatch):
    releases = [release(f"v17.7.{i}", body="fix") for i in range(uv.MAX_NOTES_RELEASES + 2)]
    releases[-1]["body"] = "x" * (uv.MAX_NOTES_BODY + 100)  # the newest release is listed first
    releases[-2]["body"] = None
    monkeypatch.setattr(uv, "github_releases", lambda repo: releases)

    notes = uv.render_notes(CHANGE, NOTES_CONFIG)

    assert notes.startswith("### `postgres` `17.6-alpine` → `17.7-alpine`")
    assert notes.count("<details>") == uv.MAX_NOTES_RELEASES
    assert "x" * uv.MAX_NOTES_BODY + "\n\n_… truncated, see the release page._" in notes
    assert "x" * (uv.MAX_NOTES_BODY + 1) not in notes
    assert "_No release notes._" in notes
    assert "<b>v17.7.16</b> (2026-11-01)" in notes
    assert "Older releases in this range: [v17.7.1](https://github.com/o/r/releases/tag/v17.7.1), [v17.7.0](" in notes


@pytest.mark.xfail(
    strict=True,
    reason="bug: upstream release notes are pasted as they are, so every @user and @org/team "
    "in them is mentioned (and notified) by the bump PR; swi-production-deployment's copy "
    "of this script neutralizes mentions",
)
def test_notes_do_not_mention_upstream_people(monkeypatch):
    monkeypatch.setattr(uv, "github_releases", lambda repo: [release("v17.7", "fix by @alice for @org/team")])
    notes = uv.render_notes(CHANGE, NOTES_CONFIG)
    assert "@alice" not in notes.replace("`@alice`", "")


# --- applying a change --------------------------------------------------------------


def test_apply_change_keeps_quotes_comments_and_line_endings(tmp_path):
    compose = tmp_path / "compose.yml"
    compose.write_bytes(COMPOSE.replace("\n", "\r\n").encode())
    uv.apply_change(
        {
            "file": str(compose),
            "name": "ghcr.io/umami-software/umami",
            "old": "postgresql-v2.19.0",
            "new": "postgresql-v2.20.1",
        }
    )
    text = compose.read_bytes().decode()
    assert 'image: "ghcr.io/umami-software/umami:postgresql-v2.20.1"  # pinned by the updater\r\n' in text
    assert "image: postgres:17.6-alpine\r\n" in text


def test_apply_change_refuses_when_the_line_is_gone(tmp_path):
    compose = tmp_path / "compose.yml"
    compose.write_text(COMPOSE)
    with pytest.raises(RuntimeError, match="could not find image line for postgres:16.0"):
        uv.apply_change({"file": str(compose), "name": "postgres", "old": "16.0", "new": "17.0"})


# --- config, check, summary, main ---------------------------------------------------


def test_load_config(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    assert uv.load_config() == {"ignore": [], "images": {}}
    (tmp_path / ".github").mkdir()
    (tmp_path / uv.CONFIG_PATH).write_text("ignore:\nimages:\n")
    assert uv.load_config() == {"ignore": [], "images": {}}
    (tmp_path / uv.CONFIG_PATH).write_text("ignore: [traefik]\nimages:\n  postgres: {release_notes_repo: p/p}\n")
    assert uv.load_config() == {"ignore": ["traefik"], "images": {"postgres": {"release_notes_repo": "p/p"}}}


def test_the_repository_config_is_readable(monkeypatch):
    monkeypatch.chdir(Path(__file__).resolve().parent.parent)
    config = uv.load_config()
    assert isinstance(config["ignore"], list) and isinstance(config["images"], dict)


@pytest.mark.parametrize("actions, prefix", [("true", "::warning::"), (None, "WARNING: ")])
def test_warn(monkeypatch, capsys, actions, prefix):
    if actions:
        monkeypatch.setenv("GITHUB_ACTIONS", actions)
    else:
        monkeypatch.delenv("GITHUB_ACTIONS", raising=False)
    uv.warn("careful")
    assert capsys.readouterr().err == f"{prefix}careful\n"


TAGS = {
    ("ghcr.io", "umami-software/umami"): ["postgresql-v2.19.0", "postgresql-v2.20.1", "postgresql-latest"],
    ("registry-1.docker.io", "library/postgres"): ["17.6-alpine", "17.7-alpine", "18.1"],
    ("registry-1.docker.io", "library/nginx"): ["1.27"],
    ("ghcr.io", "svalbard-watch/swi-titiller"): ["0.1.0", "0.2.0"],
}

IMAGES = [
    ("compose.yml", "ghcr.io/umami-software/umami:postgresql-v2.19.0"),
    ("compose.yml", "postgres:17.6-alpine"),
    ("compose.yml", "traefik@sha256:abc"),
    ("compose.yml", "nginx:1.27"),
    ("compose.yml", "nginx:stable"),
    ("compose.yml", "ghcr.io/gone/app:1.0.0"),
    ("compose.yml", "ghcr.io/svalbard-watch/swi-titiller:0.1.0"),
    ("compose.yml", "ghcr.io/ignored/app:1.0.0"),
]


@pytest.fixture
def registry(monkeypatch):
    calls = []

    def list_tags(registry, repository):
        calls.append((registry, repository))
        if (registry, repository) not in TAGS:
            raise urllib.error.URLError("unknown image")
        return TAGS[(registry, repository)]

    monkeypatch.setattr(uv, "list_tags", list_tags)
    monkeypatch.delenv("GITHUB_ACTIONS", raising=False)
    return calls


CONFIG = {"ignore": ["ghcr.io/ignored/app"], "images": {}}


def test_check_reports_every_image(registry):
    changes, rows = uv.check(IMAGES, CONFIG)

    assert [(c["name"], c["old"], c["new"], c["kind"]) for c in changes] == [
        ("ghcr.io/umami-software/umami", "postgresql-v2.19.0", "postgresql-v2.20.1", "external"),
        ("postgres", "17.6-alpine", "17.7-alpine", "external"),
        ("ghcr.io/svalbard-watch/swi-titiller", "0.1.0", "0.2.0", "internal"),
    ]
    assert changes[0]["notes_url"] is None
    assert [c["update_type"] for c in changes] == ["minor", "minor", "minor"]
    assert changes[2]["notes_url"] == "https://github.com/svalbard-watch/swi-titiller/releases/tag/0.2.0"
    assert [r[3] for r in rows] == [
        "→ postgresql-v2.20.1 (minor, PR)",
        "→ 17.7-alpine (minor, PR)",
        "skipped: no plain tag",
        "up to date",
        "skipped: unrecognised tag",
        "error listing tags",
        "→ 0.2.0 (minor, commit)",
        "ignored (config)",
    ]
    assert registry.count(("registry-1.docker.io", "library/nginx")) == 1  # tags cached


@pytest.mark.parametrize(
    "only, image, names",
    [
        ("internal", None, ["ghcr.io/svalbard-watch/swi-titiller"]),
        ("external", "postgres", ["postgres"]),
        (None, "umami", ["ghcr.io/umami-software/umami"]),
    ],
)
def test_check_filters(registry, only, image, names):
    changes, _ = uv.check(IMAGES, CONFIG, only=only, image_filter=image)
    assert [c["name"] for c in changes] == names


def test_write_summary(tmp_path, monkeypatch):
    rows = [("compose.yml", "postgres", "17.6", "→ 17.7 (PR)")]
    monkeypatch.delenv("GITHUB_STEP_SUMMARY", raising=False)
    uv.write_summary(rows, dry_run=False)  # no summary file: nothing happens
    summary = tmp_path / "summary.md"
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(summary))
    uv.write_summary(rows, dry_run=True)
    text = summary.read_text(encoding="utf-8")
    assert text.startswith("## Component versions (dry run)\n")
    assert "| `compose.yml` | `postgres` | `17.6` | → 17.7 (PR) |" in text


@pytest.fixture
def repo(tmp_path, monkeypatch, registry):
    monkeypatch.chdir(tmp_path)
    (tmp_path / "compose.yml").write_text(COMPOSE)
    (tmp_path / ".github").mkdir()
    (tmp_path / uv.CONFIG_PATH).write_text("images:\n  postgres: {release_notes_repo: postgres/postgres}\n")
    monkeypatch.setattr(uv, "github_releases", lambda repo: [release("v17.7", "notes")])
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(tmp_path / "summary.md"))
    return tmp_path


def test_main_applies_and_reports(repo, capsys):
    uv.main(["--json", "changes.json", "--notes", "notes.md", "--summary"])

    compose = (repo / "compose.yml").read_text()
    assert "umami:postgresql-v2.20.1" in compose and "postgres:17.7-alpine" in compose
    changes = json.loads((repo / "changes.json").read_text())
    assert [c["new"] for c in changes] == ["postgresql-v2.20.1", "17.7-alpine"]
    notes = (repo / "notes.md").read_text(encoding="utf-8")
    assert "_No `release_notes_repo` configured" in notes  # umami has none in this config
    assert "<b>v17.7</b>" in notes
    assert "## Component versions\n" in (repo / "summary.md").read_text(encoding="utf-8")
    assert "compose.yml: postgres:17.6-alpine → 17.7-alpine (minor, PR)" in capsys.readouterr().out


def test_main_dry_run_edits_nothing(repo):
    uv.main(["--dry-run", "--only", "external"])
    assert (repo / "compose.yml").read_text() == COMPOSE


def test_main_truncates_huge_notes(repo, monkeypatch):
    monkeypatch.setattr(uv, "MAX_NOTES_TOTAL", 50)
    uv.main(["--dry-run", "--notes", "notes.md"])
    notes = (repo / "notes.md").read_text(encoding="utf-8")
    assert notes.endswith("\n\n_… truncated._\n") and len(notes) < 80


def test_main_up_to_date(repo, capsys):
    uv.main(["--image", "nginx"])
    assert capsys.readouterr().out.endswith("Up-to-date - Nothing to change\n")
