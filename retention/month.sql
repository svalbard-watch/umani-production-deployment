-- Forges one website's statistics for one calendar month (psql variables: website, month).
-- Run in a single transaction by run.sh.
--
-- Each visit keeps its date, its number of events and the time between them. Everything that
-- describes the visitor or the page is shuffled between the rows of the month, or removed, so
-- totals stay true while no row describes a real visit.
--
-- Randomness comes only from gen_random_uuid(), which Postgres draws from its
-- cryptographically strong generator. There is no seed to guess, and the mapping from old to
-- new rows exists only in temporary tables that disappear at commit.

SET LOCAL timezone = 'UTC';

CREATE TEMP TABLE old_session ON COMMIT DROP AS
SELECT session_id AS old_id, gen_random_uuid() AS new_id,
       row_number() OVER (ORDER BY session_id) AS n,
       browser, os, device, country
FROM session
WHERE website_id = :'website'::uuid
  AND created_at >= :'month'::timestamptz
  AND created_at < :'month'::timestamptz + interval '1 month';

-- With under 10 sessions a shuffle hides little, so the visitor details are removed instead.
CREATE TEMP TABLE small ON COMMIT DROP AS SELECT count(*) < 10 AS yes FROM old_session;

-- Visitor details that must not be kept at all.
DELETE FROM event_data WHERE website_event_id IN
  (SELECT e.event_id FROM website_event e JOIN old_session s ON e.session_id = s.old_id);
DELETE FROM session_data WHERE session_id IN (SELECT old_id FROM old_session);
DELETE FROM session_link WHERE session_id IN (SELECT old_id FROM old_session);
DELETE FROM revenue WHERE session_id IN (SELECT old_id FROM old_session);
DELETE FROM session_replay_saved WHERE visit_id IN
  (SELECT e.visit_id FROM website_event e JOIN old_session s ON e.session_id = s.old_id);
DELETE FROM session_replay WHERE session_id IN (SELECT old_id FROM old_session);
DELETE FROM heatmap_event WHERE session_id IN (SELECT old_id FROM old_session);
DELETE FROM error_event WHERE session_id IN (SELECT old_id FROM old_session);
-- Performance measurements (event type 5) are nothing but values to remove.
DELETE FROM website_event WHERE event_type = 5 AND session_id IN (SELECT old_id FROM old_session);

CREATE TEMP TABLE old_event ON COMMIT DROP AS
SELECT e.event_id AS old_id, gen_random_uuid() AS new_id, e.session_id, e.visit_id,
       e.event_type, e.url_path, e.hostname, e.referrer_domain, e.created_at
FROM website_event e
JOIN old_session s ON e.session_id = s.old_id
WHERE e.website_id = :'website'::uuid;

CREATE TEMP TABLE old_visit ON COMMIT DROP AS
SELECT visit_id AS old_id, gen_random_uuid() AS new_id, min(created_at) AS started,
       row_number() OVER (ORDER BY visit_id) AS n,
       -- the external referrer the visit came from, if any
       (array_agg(referrer_domain ORDER BY created_at)
          FILTER (WHERE referrer_domain <> ''
                    AND referrer_domain <> regexp_replace(hostname, '^www.', '')))[1] AS referrer,
       -- the event that carries the referrer afterwards: the first page view, if any
       (array_agg(old_id ORDER BY event_type = 2, created_at, old_id))[1] AS first_event
FROM old_event
GROUP BY visit_id;

-- (browser, os, device) move together, so no impossible combination appears.
CREATE TEMP TABLE shuffled_agent ON COMMIT DROP AS
SELECT row_number() OVER (ORDER BY gen_random_uuid()) AS n, browser, os, device FROM old_session;

CREATE TEMP TABLE shuffled_country ON COMMIT DROP AS
SELECT row_number() OVER (ORDER BY gen_random_uuid()) AS n, country FROM old_session;

CREATE TEMP TABLE shuffled_referrer ON COMMIT DROP AS
SELECT row_number() OVER (ORDER BY gen_random_uuid()) AS n, referrer FROM old_visit;

-- Pages move between events of the same type, so page views and named events stay apart.
CREATE TEMP TABLE shuffled_page ON COMMIT DROP AS
SELECT t.old_id, p.url_path, p.hostname
FROM (SELECT old_id, event_type,
             row_number() OVER (PARTITION BY event_type ORDER BY old_id) AS n
      FROM old_event) t
JOIN (SELECT url_path, hostname, event_type,
             row_number() OVER (PARTITION BY event_type ORDER BY gen_random_uuid()) AS n
      FROM old_event) p USING (event_type, n);

UPDATE session s SET
  session_id = o.new_id,
  browser = CASE WHEN small.yes THEN NULL ELSE a.browser END,
  os = CASE WHEN small.yes THEN NULL ELSE a.os END,
  device = CASE WHEN small.yes THEN NULL ELSE a.device END,
  country = CASE WHEN small.yes THEN NULL ELSE c.country END,
  screen = NULL, language = NULL, region = NULL, city = NULL, distinct_id = NULL,
  created_at = date_trunc('day', s.created_at) + interval '12 hours'
FROM old_session o
JOIN shuffled_agent a USING (n)
JOIN shuffled_country c USING (n)
CROSS JOIN small
WHERE s.session_id = o.old_id;

UPDATE website_event e SET
  event_id = o.new_id,
  session_id = s.new_id,
  visit_id = v.new_id,
  url_path = p.url_path,
  hostname = p.hostname,
  referrer_domain = CASE WHEN o.old_id = v.first_event AND NOT small.yes THEN r.referrer END,
  url_query = NULL, referrer_path = NULL, referrer_query = NULL, page_title = NULL, tag = NULL,
  fbclid = NULL, gclid = NULL, li_fat_id = NULL, msclkid = NULL, ttclid = NULL, twclid = NULL,
  utm_campaign = NULL, utm_content = NULL, utm_medium = NULL, utm_source = NULL, utm_term = NULL,
  cls = NULL, fcp = NULL, inp = NULL, lcp = NULL, ttfb = NULL,
  created_at = date_trunc('day', v.started) + interval '12 hours' + (e.created_at - v.started)
FROM old_event o
JOIN old_session s ON s.old_id = o.session_id
JOIN old_visit v ON v.old_id = o.visit_id
JOIN shuffled_referrer r ON r.n = v.n
JOIN shuffled_page p ON p.old_id = o.old_id
CROSS JOIN small
WHERE e.event_id = o.old_id;

-- Rows of the month that belong to no session, so nothing above reached them.
DELETE FROM website_event e
WHERE e.website_id = :'website'::uuid
  AND e.created_at < :'month'::timestamptz + interval '1 month'
  AND NOT EXISTS (SELECT 1 FROM session s WHERE s.session_id = e.session_id);
DELETE FROM event_data WHERE website_id = :'website'::uuid AND created_at < :'month'::timestamptz + interval '1 month';
DELETE FROM session_data WHERE website_id = :'website'::uuid AND created_at < :'month'::timestamptz + interval '1 month';
DELETE FROM session_link WHERE website_id = :'website'::uuid AND created_at < :'month'::timestamptz + interval '1 month';
DELETE FROM revenue WHERE website_id = :'website'::uuid AND created_at < :'month'::timestamptz + interval '1 month';
DELETE FROM session_replay WHERE website_id = :'website'::uuid AND created_at < :'month'::timestamptz + interval '1 month';
DELETE FROM session_replay_saved WHERE website_id = :'website'::uuid AND created_at < :'month'::timestamptz + interval '1 month';
DELETE FROM heatmap_event WHERE website_id = :'website'::uuid AND created_at < :'month'::timestamptz + interval '1 month';
DELETE FROM error_event WHERE website_id = :'website'::uuid AND created_at < :'month'::timestamptz + interval '1 month';
DELETE FROM error_issue i
WHERE i.website_id = :'website'::uuid
  AND i.created_at < :'month'::timestamptz + interval '1 month'
  AND NOT EXISTS (SELECT 1 FROM error_event e WHERE e.issue_id = i.issue_id);

INSERT INTO swi_retention_month (website_id, month) VALUES (:'website'::uuid, :'month'::timestamptz);
