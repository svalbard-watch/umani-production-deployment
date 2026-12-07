"""scan_images.py: the two subcommands the scan workflow calls, and the summary details
not covered by test_scan_images.py."""

import datetime
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))

import scan_images as si  # noqa: E402

LATER = (datetime.date.today() + datetime.timedelta(days=30)).isoformat()


def report(*ids, severity="HIGH"):
    return {
        "Results": [
            {"Vulnerabilities": None},
            {
                "Vulnerabilities": [
                    {
                        "VulnerabilityID": vuln_id,
                        "Severity": severity,
                        "PkgName": "libc",
                        "InstalledVersion": "1",
                        "FixedVersion": "2",
                    }
                    for vuln_id in ids
                ]
            },
        ]
    }


def test_summary_caps_the_table():
    ids = [f"CVE-{i:03d}" for i in range(si.MAX_ROWS + 3)]
    text, count = si.summarize(report(*ids))
    assert count == si.MAX_ROWS + 3
    assert text.count("| HIGH |") == si.MAX_ROWS
    assert text.endswith("... and 3 more.\n")


def test_collect_findings_fills_missing_fields():
    assert si.collect_findings({"Results": [{"Vulnerabilities": [{}]}]}) == [("?", "?", "?", "?", "-")]


def run(*args):
    return si.main(["scan_images.py", *map(str, args)])


def test_cli_matrix(tmp_path, capsys):
    compose = tmp_path / "compose.yml"
    compose.write_text("services:\n  a:\n    image: postgres:17.6\n  b:\n    image: ghcr.io/o/app:1\n")
    exceptions = tmp_path / "exceptions.json"
    exceptions.write_text(json.dumps([{"image": "postgres", "reason": "r", "expires": LATER}]))
    assert run("matrix", compose, exceptions) == 0
    matrix = json.loads(capsys.readouterr().out)
    assert [(e["name"], e["mode"]) for e in matrix["include"]] == [("postgres", "report"), ("app", "enforce")]


def test_cli_matrix_of_the_repository_compose_file(capsys):
    root = Path(__file__).resolve().parent.parent
    assert run("matrix", root / "compose.yml", root / ".github" / "image-scan-exceptions.json") == 0
    names = [e["name"] for e in json.loads(capsys.readouterr().out)["include"]]
    assert names and all(names)


def test_cli_summary(tmp_path, capsys):
    path = tmp_path / "r.json"
    path.write_text(json.dumps(report("CVE-1")))
    assert run("summary", path) == 0
    out = capsys.readouterr().out
    assert "| HIGH | CVE-1 | libc | 1 | 2 |" in out
    assert out.endswith("findings=1\n")


def test_cli_usage(capsys):
    assert run("nope") == 2
    assert "Two subcommands" in capsys.readouterr().err
