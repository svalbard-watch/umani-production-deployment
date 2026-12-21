#!/bin/sh
# Forges visitor statistics older than 13 months (see month.sql and the README), and keeps
# only the country of new visits.
#
#   run.sh         run once a day, for the `retention` service
#   run.sh once    run once and exit
#
# UMAMI_RETENTION_MODE: dry-run (default) only reports, apply changes the data.
set -eu
export LC_ALL=C PGTZ=UTC
dir=$(dirname "$0")
mode=${UMAMI_RETENTION_MODE:-dry-run}

sql() { psql -X -q -At -v ON_ERROR_STOP=1 "$@"; }

# The privacy policy promises the country only, but Umami stores the region and city it looks
# up from the address too: a trigger empties them in every new or relocated session. Installed
# on every run, in either mode, so it comes back within a day if a migration rebuilds `session`.
# Sessions stored before keep theirs until month.sql forges their month.
country_only() {
  if [ "$(sql -c "SELECT to_regclass('session') IS NOT NULL")" != t ]; then
    echo "retention: Umami has not created its tables yet"
    return 1
  fi
  sql <<'SQL'
CREATE OR REPLACE FUNCTION swi_country_only() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
  NEW.region := NULL;
  NEW.city := NULL;
  RETURN NEW;
END
$$;
CREATE OR REPLACE TRIGGER swi_country_only BEFORE INSERT OR UPDATE OF region, city ON session
  FOR EACH ROW EXECUTE FUNCTION swi_country_only();
SQL
}

# Refuse to touch a database that differs from the one month.sql was written for: a new
# table or column may hold visitor data that would otherwise be kept.
check_schema() {
  sql -c "SELECT table_name || '.' || column_name FROM information_schema.columns
          WHERE table_schema = 'public'
            AND table_name NOT IN ('_prisma_migrations', 'swi_retention_month')" > /tmp/columns || return 1
  sort /tmp/columns > /tmp/actual
  sort "$dir/schema.txt" > /tmp/expected
  if ! diff -U0 /tmp/expected /tmp/actual > /tmp/diff; then
    echo "retention: the database does not match schema.txt (- missing, + unknown). Nothing changed."
    grep '^[-+][a-z_]' /tmp/diff
    return 1
  fi
}

# Website and first day of every calendar month (UTC) that started 13 months ago or more.
due_months() {
  done_filter=""
  if [ "$(sql -c "SELECT to_regclass('swi_retention_month') IS NOT NULL")" = t ]; then
    done_filter="AND NOT EXISTS (SELECT 1 FROM swi_retention_month d
                                 WHERE d.website_id = m.website_id AND d.month = m.month)"
  fi
  sql -F ' ' -c "
    SELECT website_id, to_char(month, 'YYYY-MM-DD') FROM (
      SELECT website_id, date_trunc('month', created_at, 'UTC') AS month FROM session
      UNION
      SELECT website_id, date_trunc('month', created_at, 'UTC') FROM website_event
    ) m
    WHERE month <= now() - interval '13 months' $done_filter
    ORDER BY month, website_id"
}

report() {
  sql -v website="$1" -v month="$2" <<'SQL'
SELECT count(*) || ' sessions, ' ||
       (SELECT count(*) FROM website_event e
        WHERE e.website_id = :'website'::uuid AND e.created_at >= :'month'::timestamptz
          AND e.created_at < :'month'::timestamptz + interval '1 month') || ' events'
FROM session
WHERE website_id = :'website'::uuid AND created_at >= :'month'::timestamptz
  AND created_at < :'month'::timestamptz + interval '1 month';
SQL
}

run_once() {
  country_only || return 1
  case $mode in
    dry-run | apply) ;;
    *) echo "retention: UMAMI_RETENTION_MODE must be dry-run or apply, not '$mode'"; return 1 ;;
  esac
  check_schema || return 1
  due=$(due_months) || return 1
  if [ -z "$due" ]; then
    echo "retention: nothing is older than 13 months ($mode)"
    return 0
  fi
  if [ "$mode" = apply ]; then
    sql -c "CREATE TABLE IF NOT EXISTS swi_retention_month (
              website_id uuid NOT NULL, month timestamptz NOT NULL,
              processed_at timestamptz NOT NULL DEFAULT now(), PRIMARY KEY (website_id, month))" || return 1
  fi
  echo "$due" | while read -r website month; do
    counts=$(report "$website" "$month") || exit 1
    if [ "$mode" = dry-run ]; then
      echo "retention: dry run, would forge website $website, month $month: $counts"
    else
      # One transaction per month: it is either fully forged or untouched.
      sql -1 -v website="$website" -v month="$month" -f "$dir/month.sql" || exit 1
      echo "retention: forged website $website, month $month: $counts"
    fi
  done || return 1
  if [ "$mode" = apply ]; then
    # Remove the old row versions, which would otherwise stay on disk for a while.
    sql -c "VACUUM session, website_event, event_data, session_data, session_link, revenue,
                   session_replay, session_replay_saved, heatmap_event, error_event, error_issue" || return 1
  fi
}

if [ "${1:-}" = once ]; then
  run_once
  exit
fi

while true; do
  if run_once; then
    touch /tmp/last-success
    sleep 86400
  else
    # Also the first start, before Umami has created its tables.
    sleep 60
  fi
done
