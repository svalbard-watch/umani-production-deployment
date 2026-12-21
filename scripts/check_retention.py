#!/usr/bin/env python3
"""End-to-end check of the retention service against a real Umami, across an update.

Needs Docker and the Traefik of traefik-testing/ (see README). Run from the repository root:

  python scripts/check_retention.py                    current images only
  python scripts/check_retention.py --base-ref origin/main
      start on the images of that ref, write data, update to the current compose.yml

Visitor data is created through Umami's own API, so a column that a new Umami version starts
to fill is seen here. The stack is left running.
"""

import argparse
import json
import os
import ssl
import subprocess
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone

BASE_URL = os.environ.get("UMAMI_URL", "https://127.0.0.1")
HOST = os.environ.get("UMAMI_HOST_HEADER", "umami.localhost")
BASE_COMPOSE = "compose.base.yml"
MARK = "SWIMARK"

TLS = ssl.create_default_context()
TLS.check_hostname = False
TLS.verify_mode = ssl.CERT_NONE  # the local, self-signed certificate

AGENTS = [
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/131.0 Safari/537.36",
    "Mozilla/5.0 (X11; Linux x86_64; rv:133.0) Gecko/20100101 Firefox/133.0",
    "Mozilla/5.0 (iPhone; CPU iPhone OS 18_1 like Mac OS X) AppleWebKit/605.1.15 "
    "(KHTML, like Gecko) Version/18.1 Mobile/15E148 Safari/604.1",
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/605.1.15 "
    "(KHTML, like Gecko) Version/18.1 Safari/605.1.15",
]
ADDRESSES = ["129.242.4.", "130.237.28.", "141.30.62.", "131.111.8.", "8.8.8."]
PATHS = ["/map", "/layers", "/station", "/forecast", "/about"]
REFERRERS = ["ref-a.example", "ref-b.example", None]

# Columns that must be empty in a forged row.
CLEARED = {
    "session": ["screen", "language", "region", "city", "distinct_id"],
    "website_event": [
        "url_query", "referrer_path", "referrer_query", "page_title", "tag", "fbclid", "gclid",
        "li_fat_id", "msclkid", "ttclid", "twclid", "utm_campaign", "utm_content",
        "utm_medium", "utm_source", "utm_term", "cls", "fcp", "inp", "lcp", "ttfb",
    ],
}
# Tables that must hold nothing about a forged month.
EMPTIED = [
    "event_data", "session_data", "session_link", "revenue", "session_replay",
    "session_replay_saved", "heatmap_event", "error_event",
]


def check(condition, message):
    if not condition:
        raise SystemExit(f"FAILED: {message}")
    print(f"ok: {message}")


# --------------------------------------------------------------------------- docker


def run(*args, **kwargs):
    return subprocess.run(args, check=True, text=True, capture_output=True, **kwargs).stdout


def compose(*args, file="compose.yml"):
    return run("docker", "compose", "-f", file, *args)


def psql(query):
    return compose(
        "exec", "-T", "db", "psql", "-U", "umami", "-d", "umami", "-At",
        "-v", "ON_ERROR_STOP=1", "-c", query,
    ).strip()


def retention(mode):
    """One run of the retention script; returns (succeeded, output)."""
    result = subprocess.run(
        ["docker", "compose", "-f", "compose.yml", "exec", "-T",
         "-e", f"UMAMI_RETENTION_MODE={mode}", "retention", "sh", "/retention/run.sh", "once"],
        text=True, capture_output=True,
    )
    output = result.stdout + result.stderr
    print(output.rstrip())
    return result.returncode == 0, output


def wait_healthy(services, file="compose.yml", timeout=300):
    deadline = time.time() + timeout
    while True:
        states = {}
        for service in services:
            container = compose("ps", "-q", service, file=file).strip()
            states[service] = run(
                "docker", "inspect", "--format", "{{.State.Health.Status}}", container
            ).strip() if container else "missing"
        if all(state == "healthy" for state in states.values()):
            break
        if time.time() > deadline:
            raise SystemExit(f"FAILED: not healthy after {timeout}s: {states}")
        time.sleep(5)
    # Traefik notices a replaced container a moment after Docker reports it healthy.
    while True:
        try:
            request("GET", "/api/heartbeat")
            return
        except (urllib.error.URLError, ConnectionError):
            if time.time() > deadline:
                raise
            time.sleep(2)


# --------------------------------------------------------------------------- Umami


def request(method, path, body=None, token=None, headers=None):
    headers = {
        "Host": HOST, "Content-Type": "application/json", "User-Agent": AGENTS[0],
        **(headers or {}),
    }
    if token:
        headers["Authorization"] = f"Bearer {token}"
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(BASE_URL + path, data=data, headers=headers, method=method)
    with urllib.request.urlopen(req, context=TLS, timeout=30) as response:
        return json.load(response)


def send(website, when, visitor, kind="event", **payload):
    payload = {
        "website": website,
        "hostname": "app.example.test",
        "url": "/map",
        "timestamp": int(when.timestamp()),
        "ip": ADDRESSES[visitor % len(ADDRESSES)] + str(visitor % 250 + 1),
        "userAgent": AGENTS[visitor % len(AGENTS)],
        **payload,
    }
    answer = request("POST", "/api/send", {"type": kind, "payload": payload})
    check_answer = "sessionId" in answer
    if not check_answer:
        raise SystemExit(f"FAILED: Umami did not record an event: {answer}")


def create_visits(website, start, visitors, first=0, marker=MARK):
    """One visit per visitor, from `start`, with every optional field filled."""
    for i in range(first, first + visitors):
        when = start + timedelta(days=i % 5, minutes=i * 7)
        identity = {"id": f"{marker}-{i}"} if i % 3 == 0 else {}
        common = {
            "screen": "1234x777", "language": "nb-NO", "title": f"{marker} title",
            "tag": f"{marker}tag", **identity,
        }
        query = f"?q={marker}&utm_source={marker}&utm_medium={marker}&utm_campaign={marker}" \
                f"&utm_content={marker}&utm_term={marker}&fbclid={marker}&gclid={marker}" \
                f"&msclkid={marker}&ttclid={marker}&twclid={marker}&li_fat_id={marker}"
        referrer = REFERRERS[i % len(REFERRERS)]
        if referrer:
            common_first = {"referrer": f"https://{referrer}/{marker}?x={marker}"}
        else:
            common_first = {}
        for page in range(1 + i % 3):
            send(website, when + timedelta(seconds=30 * page), i,
                 url=PATHS[(i + page) % len(PATHS)] + query,
                 **common, **(common_first if page == 0 else {}))
        if i % 2 == 0:
            send(website, when + timedelta(seconds=100), i, url="/map", name="zoom",
                 data={"range": f"{marker}data"}, **common)
        if identity:
            send(website, when + timedelta(seconds=110), i, kind="identify",
                 data={"role": f"{marker}identify"}, **identity)
        if i % 4 == 0:
            send(website, when + timedelta(seconds=120), i, kind="performance",
                 url="/map", lcp=1234, inp=56, cls=0.1, fcp=789, ttfb=12, **identity)


def month_start(months_ago):
    now = datetime.now(timezone.utc)
    index = now.year * 12 + now.month - 1 - months_ago
    return datetime(index // 12, index % 12 + 1, 1, tzinfo=timezone.utc)


def statistics(website, token, start):
    """What the Umami dashboard shows for one month."""
    end = month_start_after(start)
    span = f"startAt={int(start.timestamp() * 1000)}&endAt={int(end.timestamp() * 1000) - 1}"
    base = f"/api/websites/{website}"

    def metrics(kind, path="metrics"):
        rows = request("GET", f"{base}/{path}?type={kind}&{span}", token=token)
        return rows

    stats = request("GET", f"{base}/stats?{span}", token=token)
    return {
        "totals": {k: int(stats[k]) for k in
                   ("pageviews", "visitors", "visits", "bounces", "totaltime")},
        "visitors": {
            kind: sorted((r["x"], int(r["y"])) for r in metrics(kind))
            for kind in ("country", "browser", "os", "device")
        },
        "pageviews": {
            kind: sorted((r["name"], int(r["pageviews"])) for r in
                         metrics(kind, "metrics/expanded"))
            for kind in ("path",)
        },
        "events": sorted((r["x"], int(r["y"])) for r in metrics("event")),
        "path": {r["x"]: int(r["y"]) for r in metrics("path")},
        "referrer": {r["x"]: int(r["y"]) for r in metrics("referrer")},
    }


def month_start_after(start):
    return (start + timedelta(days=32)).replace(day=1)


# --------------------------------------------------------------------------- database


def between(column, start):
    end = month_start_after(start)
    return f"{column} >= '{start.isoformat()}' AND {column} < '{end.isoformat()}'"


def rows(website, start):
    """Every visitor row of one month, to compare before and after."""
    out = {}
    for table in ("session", "website_event", *EMPTIED):
        out[table] = sorted(psql(
            f"SELECT row_to_json(t) FROM {table} t "
            f"WHERE website_id = '{website}' AND {between('created_at', start)}"
        ).splitlines())
    return out


def ids(dump):
    found = set()
    for table in ("session", "website_event"):
        for line in dump[table]:
            record = json.loads(line)
            found |= {record[k] for k in ("event_id", "session_id", "visit_id") if k in record}
    return found


def combinations(website, start):
    """Who did what: page paths, country, browser and referrer of each visit."""
    return psql(f"""
        SELECT string_agg(e.url_path, ',' ORDER BY e.created_at, e.url_path) || '|' ||
               coalesce(min(s.country), '') || '|' || coalesce(min(s.browser), '') || '|' ||
               coalesce(max(e.referrer_domain), '')
        FROM website_event e JOIN session s USING (session_id)
        WHERE e.website_id = '{website}' AND {between('e.created_at', start)}
          AND e.event_type <> 5
        GROUP BY e.visit_id ORDER BY 1
    """).splitlines()


def check_forged(website, start, label):
    for table, columns in CLEARED.items():
        where = " OR ".join(f"coalesce({c}::text, '') <> ''" for c in columns)
        left = psql(f"SELECT count(*) FROM {table} WHERE website_id = '{website}' "
                    f"AND {between('created_at', start)} AND ({where})")
        check(left == "0", f"{label}: no cleared value left in {table}")
    for table in EMPTIED:
        left = psql(f"SELECT count(*) FROM {table} WHERE website_id = '{website}' "
                    f"AND {between('created_at', start)}")
        check(left == "0", f"{label}: {table} is empty")
    dump = rows(website, start)
    marked = [line for lines in dump.values() for line in lines if MARK in line]
    check(not marked, f"{label}: no marker value in any row {marked[:2]}")


# --------------------------------------------------------------------------- scenario


def check_country_only(website):
    """Every run installs the trigger: a session keeps its country, never its region or city."""
    probe = "00000000-0000-4000-8000-00000000c0de"
    located = "coalesce(country, '') || '|' || coalesce(region, '') || '|' || coalesce(city, '')"
    try:
        stored = psql(f"""
            WITH s AS (
              INSERT INTO session (session_id, website_id, country, region, city, created_at)
              VALUES ('{probe}', '{website}', 'NO', 'NO-21', 'Longyearbyen', now())
              RETURNING {located})
            SELECT * FROM s""")
        check(stored == "NO||", f"a new session keeps the country only ({stored})")
        moved = psql(f"""
            WITH s AS (
              UPDATE session SET region = 'NO-03', city = 'Oslo' WHERE session_id = '{probe}'
              RETURNING {located})
            SELECT * FROM s""")
        check(moved == "NO||", f"an update cannot add a region or city ({moved})")
    finally:
        psql(f"DELETE FROM session WHERE session_id = '{probe}'")


def check_client_address(website):
    """Only the frontend's internal requests may set the visitor's address (CLIENT_IP_HEADER)."""
    forged = {"x-swi-client-ip": ADDRESSES[0] + "7"}
    event = {"type": "event", "payload": {
        "website": website, "hostname": "app.example.test", "url": "/map",
        "userAgent": AGENTS[1], "name": "client_address_probe",
    }}

    def country(session):
        return psql(f"SELECT coalesce(country, '') FROM session WHERE session_id = '{session}'")

    public = request("POST", "/api/send", event, headers={**forged, "User-Agent": AGENTS[1]})
    check(country(public["sessionId"]) == "",
          "through Traefik, a visitor-address header is dropped (no country from it)")

    inside = json.loads(compose(
        "exec", "-T", "umami", "curl", "-sS", "-X", "POST", "http://127.0.0.1:3000/api/send",
        "-H", "content-type: application/json", "-H", f"user-agent: {AGENTS[2]}",
        "-H", f"x-swi-client-ip: {forged['x-swi-client-ip']}", "--data", json.dumps(event),
    ))
    check(country(inside["sessionId"]) != "",
          "over the internal network, the header gives the visit its country")


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--base-ref", help="git ref whose compose.yml to start from")
    args = parser.parse_args(argv)

    big, small, recent = month_start(15), month_start(14), month_start(1)
    start_file = "compose.yml"
    try:
        if args.base_ref:
            with open(BASE_COMPOSE, "w", encoding="utf-8", newline="") as f:
                f.write(run("git", "show", f"{args.base_ref}:compose.yml"))
            start_file = BASE_COMPOSE
        compose("up", "-d", "db", "umami", file=start_file)
        wait_healthy(["db", "umami"], file=start_file)

        token = request("POST", "/api/auth/login", {
            "username": "admin", "password": os.environ.get("UMAMI_ADMIN_PASSWORD", "umami"),
        })["token"]
        website = request("POST", "/api/websites", {
            "name": f"retention check {int(time.time())}", "domain": "app.example.test",
        }, token=token)["id"]

        create_visits(website, big + timedelta(days=9), 20)

        # The update: the current images, Umami's migrations and the retention service.
        compose("up", "-d")
        wait_healthy(["db", "umami"])
    finally:
        if os.path.exists(BASE_COMPOSE):
            os.remove(BASE_COMPOSE)

    create_visits(website, big + timedelta(days=9), 20, first=20)
    create_visits(website, small + timedelta(days=9), 4, first=100)
    create_visits(website, recent + timedelta(days=9), 6, first=200, marker="recent")

    before = {m: rows(website, m) for m in (big, small, recent)}
    check(any(MARK in line for line in before[big]["event_data"]), "the test data is stored")
    stats_before = {m: statistics(website, token, m) for m in (big, small)}
    combined_before = combinations(website, big)

    ok, output = retention("dry-run")
    check(ok, "dry run succeeds, so the database matches retention/schema.txt")
    check("dry run, would forge" in output, "dry run reports the old months")
    check(all(rows(website, m) == before[m] for m in before), "dry run changes nothing")
    check_country_only(website)
    check_client_address(website)

    ok, _ = retention("apply")
    check(ok, "apply succeeds")
    after = {m: rows(website, m) for m in before}
    check(after[recent] == before[recent], "recent rows are untouched")

    for month, label in ((big, "month of 40 visitors"), (small, "month of 4 visitors")):
        check_forged(website, month, label)
        check(not ids(before[month]) & ids(after[month]), f"{label}: every ID is new")
        old, new = stats_before[month], statistics(website, token, month)
        for key in ("totals", "pageviews", "events"):
            check(new[key] == old[key], f"{label}: {key} unchanged ({old[key]} -> {new[key]})")

    old, new = stats_before[big], statistics(website, token, big)
    check(new["visitors"] == old["visitors"],
          f"visitors per country, browser, OS and device unchanged ({old['visitors']})")
    for kind in ("path", "referrer"):
        check(set(new[kind]) == set(old[kind]), f"the same {kind} values are listed")
        total_old, total_new = sum(old[kind].values()), sum(new[kind].values())
        # A shuffle can give one visit the same page twice, which lowers these counts.
        check(total_old * 0.6 <= total_new <= total_old * 1.1,
              f"visitors per {kind} in the same range ({total_old} -> {total_new})")
    check(combinations(website, big) != combined_before, "visit attributes are mixed")
    hidden = statistics(website, token, small)["visitors"]
    check(not any(hidden.values()), f"small month: visitor details are removed ({hidden})")

    ok, _ = retention("apply")
    check(ok and all(rows(website, m) == after[m] for m in after), "a second run changes nothing")

    psql("ALTER TABLE session ADD COLUMN swi_probe text")
    try:
        ok, output = retention("apply")
        check(not ok and "session.swi_probe" in output, "an unknown column stops the run")
    finally:
        psql("ALTER TABLE session DROP COLUMN swi_probe")

    wait_healthy(["retention"])
    print("retention check passed")


if __name__ == "__main__":
    try:
        main()
    except subprocess.CalledProcessError as error:
        sys.exit(f"FAILED: {' '.join(error.cmd)}\n{error.stdout}{error.stderr}")
