"""Static checks on the retention service; scripts/check_retention.py runs it for real."""

import hashlib
import re
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[1]

# The content each config name stands for. Swarm cannot change a config in place, so a
# changed file needs a new _vN name in compose.yml, and its new hash here.
CONFIGS = {
    "retention_run_v2": "323b9b8370f6f2404851b94dab751716260dc5f90061b380614de8e02e00f88b",
    "retention_month_v1": "00411c69386e5f8658d3d149769c8c6d9fe8fdda67dd585702e29b33e509a430",
    "retention_schema_v1": "73e1f18286d8ddc4372570a2ba96dbb5d82d9f702edb9f33307ff698bc505eea",
}


def compose():
    return yaml.safe_load((ROOT / "compose.yml").read_text(encoding="utf-8"))


def digest(path):
    return hashlib.sha256(path.read_bytes().replace(b"\r\n", b"\n")).hexdigest()


def test_a_changed_file_gets_a_new_config_name():
    configs = compose()["configs"]
    assert {name: digest(ROOT / c["file"]) for name, c in configs.items()} == CONFIGS


def test_the_service_mounts_every_config():
    mounted = [c["source"] for c in compose()["services"]["retention"]["configs"]]
    assert sorted(mounted) == sorted(CONFIGS)


def test_the_service_only_reports_unless_told_to_apply():
    environment = compose()["services"]["retention"]["environment"]
    assert "UMAMI_RETENTION_MODE=${UMAMI_RETENTION_MODE:-dry-run}" in environment


def test_the_country_only_trigger_comes_before_anything_can_fail():
    """A schema mismatch or a bad mode must not leave Umami storing cities."""
    script = (ROOT / "retention" / "run.sh").read_text(encoding="utf-8")
    run_once = script[script.index("run_once() {"):]
    assert run_once.split("\n")[1].strip() == "country_only || return 1"
    assert "BEFORE INSERT OR UPDATE OF region, city ON session" in script


def test_retention_uses_the_database_image():
    services = compose()["services"]
    assert services["retention"]["image"] == services["db"]["image"]


def test_shuffles_use_only_the_strong_random_generator():
    """random() can be seeded and predicted; gen_random_uuid() cannot."""
    sql = (ROOT / "retention" / "month.sql").read_text(encoding="utf-8").lower()
    assert not re.search(r"\brandom\s*\(|setseed", sql)
    assert "order by gen_random_uuid()" in sql
