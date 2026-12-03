-- Moto Tracker — database schema (PostgreSQL)
-- Tracks AMA Supercross (SX), Pro Motocross (MX), and SuperMotocross (SMX):
-- schedules, results, riders, standings, and news.
--
-- This file is idempotent: it uses CREATE TABLE IF NOT EXISTS so it can be
-- re-applied safely. scripts/init_db.py runs it against your DATABASE_URL.

-- ---------------------------------------------------------------------------
-- Core reference data
-- ---------------------------------------------------------------------------

-- A racing series, e.g. Supercross (SX), Pro Motocross (MX), SuperMotocross (SMX).
CREATE TABLE IF NOT EXISTS series (
    id             SERIAL PRIMARY KEY,
    name           TEXT NOT NULL,
    abbrev         TEXT NOT NULL UNIQUE,        -- 'SX', 'MX', 'SMX'
    governing_body TEXT,                        -- 'AMA'
    created_at     TIMESTAMPTZ NOT NULL DEFAULT now()
);

-- One year of a series, e.g. Supercross 2026.
CREATE TABLE IF NOT EXISTS seasons (
    id          SERIAL PRIMARY KEY,
    series_id   INTEGER NOT NULL REFERENCES series(id) ON DELETE CASCADE,
    year        INTEGER NOT NULL,
    created_at  TIMESTAMPTZ NOT NULL DEFAULT now(),
    UNIQUE (series_id, year)
);

-- ---------------------------------------------------------------------------
-- Schedule
-- ---------------------------------------------------------------------------

-- A single round/event within a season. Upsert target: (season_id, round_number).
CREATE TABLE IF NOT EXISTS events (
    id             SERIAL PRIMARY KEY,
    season_id      INTEGER NOT NULL REFERENCES seasons(id) ON DELETE CASCADE,
    round_number   INTEGER NOT NULL,
    round_label    TEXT,                        -- raw label, e.g. 'Round 28/MX Championship Round'
    region_250     TEXT,                        -- SX only: 'E' | 'W' | 'EW' (showdown)
    venue          TEXT,
    city           TEXT,
    state          TEXT,
    event_date     DATE,
    start_time_utc TIMESTAMPTZ,
    -- Lifecycle: scheduled -> live -> final (the scheduler flips this).
    status         TEXT NOT NULL DEFAULT 'scheduled',
    broadcast      TEXT,                        -- JSON array of US broadcast listings
    source_url     TEXT,
    created_at     TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at     TIMESTAMPTZ NOT NULL DEFAULT now(),
    UNIQUE (season_id, round_number)
);

CREATE INDEX IF NOT EXISTS idx_events_status ON events (status);
CREATE INDEX IF NOT EXISTS idx_events_date   ON events (event_date);

-- ---------------------------------------------------------------------------
-- News
-- ---------------------------------------------------------------------------

-- A content source we pull from (RSS feed, scrape target, or JSON API).
CREATE TABLE IF NOT EXISTS sources (
    id          SERIAL PRIMARY KEY,
    name        TEXT NOT NULL UNIQUE,
    url         TEXT NOT NULL,                  -- the site homepage
    feed_url    TEXT,                           -- the RSS feed, when type = 'rss'
    type        TEXT NOT NULL DEFAULT 'rss',    -- 'rss' | 'scrape' | 'api'
    active      BOOLEAN NOT NULL DEFAULT TRUE,
    created_at  TIMESTAMPTZ NOT NULL DEFAULT now()
);

-- A news article. Upsert target: url (unique) so re-runs never duplicate.
CREATE TABLE IF NOT EXISTS news_articles (
    id           SERIAL PRIMARY KEY,
    source_id    INTEGER REFERENCES sources(id) ON DELETE SET NULL,
    title        TEXT NOT NULL,
    url          TEXT NOT NULL UNIQUE,
    summary      TEXT,
    author       TEXT,
    published_at TIMESTAMPTZ,
    fetched_at   TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE INDEX IF NOT EXISTS idx_news_published ON news_articles (published_at DESC);

-- ---------------------------------------------------------------------------
-- Riders + entity resolution
-- ---------------------------------------------------------------------------

-- A canonical rider. Parsed names from results resolve to one of these.
CREATE TABLE IF NOT EXISTS riders (
    id          SERIAL PRIMARY KEY,
    full_name   TEXT NOT NULL,
    number      TEXT,                           -- race number, kept as text (e.g. '1', '94')
    country     TEXT,
    team        TEXT,
    manufacturer TEXT,                          -- bike make: KTM, Honda, Yamaha, ...
    created_at  TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE INDEX IF NOT EXISTS idx_riders_name_lower ON riders (lower(full_name));

-- Known alternate spellings/forms that map to a canonical rider.
CREATE TABLE IF NOT EXISTS rider_aliases (
    id          SERIAL PRIMARY KEY,
    rider_id    INTEGER NOT NULL REFERENCES riders(id) ON DELETE CASCADE,
    alias       TEXT NOT NULL UNIQUE
);

-- Low-confidence name matches parked here for a human to confirm or reject.
CREATE TABLE IF NOT EXISTS rider_match_review (
    id              SERIAL PRIMARY KEY,
    parsed_name     TEXT NOT NULL,
    suggested_rider INTEGER REFERENCES riders(id) ON DELETE SET NULL,
    score           REAL,                       -- fuzzy match score 0..100
    context         TEXT,                       -- where it came from (event/session)
    resolved        BOOLEAN NOT NULL DEFAULT FALSE,
    created_at      TIMESTAMPTZ NOT NULL DEFAULT now()
);

-- ---------------------------------------------------------------------------
-- Results
-- ---------------------------------------------------------------------------

-- A timed session within an event, e.g. 450 Main Event, 250 Heat 1, Moto 1.
CREATE TABLE IF NOT EXISTS sessions (
    id          SERIAL PRIMARY KEY,
    event_id    INTEGER NOT NULL REFERENCES events(id) ON DELETE CASCADE,
    class       TEXT,                           -- '450' | '250'
    type        TEXT,                           -- 'qualifying' | 'heat' | 'lcq' | 'main' | 'moto'
    label       TEXT,                           -- human label, e.g. 'Heat 1', 'Moto 2'
    started_at  TIMESTAMPTZ,
    created_at  TIMESTAMPTZ NOT NULL DEFAULT now(),
    UNIQUE (event_id, class, type, label)
);

-- A rider's finishing line in a session. Upsert target: (session_id, rider_id).
CREATE TABLE IF NOT EXISTS results (
    id          SERIAL PRIMARY KEY,
    session_id  INTEGER NOT NULL REFERENCES sessions(id) ON DELETE CASCADE,
    rider_id    INTEGER REFERENCES riders(id) ON DELETE SET NULL,
    position    INTEGER,
    points      INTEGER,
    laps        INTEGER,
    status      TEXT,                           -- 'finished' | 'dnf' | 'dns' | 'dsq'
    created_at  TIMESTAMPTZ NOT NULL DEFAULT now(),
    UNIQUE (session_id, rider_id)
);

-- ---------------------------------------------------------------------------
-- Standings (recomputed from results)
-- ---------------------------------------------------------------------------

CREATE TABLE IF NOT EXISTS standings (
    id          SERIAL PRIMARY KEY,
    season_id   INTEGER NOT NULL REFERENCES seasons(id) ON DELETE CASCADE,
    class       TEXT NOT NULL,                  -- '450' | '250'
    rider_id    INTEGER NOT NULL REFERENCES riders(id) ON DELETE CASCADE,
    points      INTEGER NOT NULL DEFAULT 0,
    position    INTEGER,
    wins        INTEGER NOT NULL DEFAULT 0,
    podiums     INTEGER NOT NULL DEFAULT 0,
    updated_at  TIMESTAMPTZ NOT NULL DEFAULT now(),
    UNIQUE (season_id, class, rider_id)
);

-- ---------------------------------------------------------------------------
-- Migrations — additive, idempotent. Bring already-created tables up to date.
-- (CREATE TABLE IF NOT EXISTS above won't add columns to an existing table.)
-- ---------------------------------------------------------------------------

ALTER TABLE events ADD COLUMN IF NOT EXISTS round_label TEXT;
ALTER TABLE events ADD COLUMN IF NOT EXISTS region_250 TEXT;
-- JSON array of US broadcast listings: [{"label","time_et","providers":[...]}]
ALTER TABLE events ADD COLUMN IF NOT EXISTS broadcast TEXT;
-- Live Race Media event id (for the live-timing JSON), derived + cached lazily.
ALTER TABLE events ADD COLUMN IF NOT EXISTS lrm_id TEXT;
-- Ticket purchase link from the event card's "Buy Tickets" button.
ALTER TABLE events ADD COLUMN IF NOT EXISTS tickets_url TEXT;
-- Bike make (KTM, Honda, Yamaha, ...) derived from the rider's team on results.
ALTER TABLE riders ADD COLUMN IF NOT EXISTS manufacturer TEXT;
ALTER TABLE riders ADD COLUMN IF NOT EXISTS hometown TEXT;
ALTER TABLE riders ADD COLUMN IF NOT EXISTS headshot_url TEXT;
-- Headshot sources, in the order the API prefers them:
--   headshot_override  a URL pinned by hand (scripts/audit_headshots.py --set)
--   headshot_racerx    Racer X (scripts/sync_racerx_headshots.py) — PREFERRED
--   headshot_url       Feld's bucket (sync_headshots.py), fills what Racer X lacks
-- Every API headshot query serves COALESCE of the three in that order.
--
-- Racer X leads on measurement, not preference: ~55KB at w=320 with
-- Cache-Control max-age=9331200 (108 days), against Feld's ~500KB at
-- max-age=3600 (one hour). Feld's photos fell out of the iOS cache hourly and
-- were big enough that a cold launch showed number plates instead of faces.
ALTER TABLE riders ADD COLUMN IF NOT EXISTS headshot_override TEXT;
ALTER TABLE riders ADD COLUMN IF NOT EXISTS headshot_racerx TEXT;
-- A confirmed departure with no new team yet (Sexton left Kawasaki 10-23 and
-- his page kept saying Monster Energy Kawasaki). Only true while riders.team
-- is still that team, so a new signing ends it with nothing to clear.
ALTER TABLE riders ADD COLUMN IF NOT EXISTS left_team TEXT;
ALTER TABLE riders ADD COLUMN IF NOT EXISTS left_on DATE;
ALTER TABLE riders ADD COLUMN IF NOT EXISTS left_source TEXT;
-- Each round's official finish (the series-points table), for a rider's
-- season line: rounds, best and average ROUND finish. Written by
-- apply_official_standings; null until it has run.
ALTER TABLE standings ADD COLUMN IF NOT EXISTS round_finishes INTEGER[];
-- The bike the official table lists the rider on, for that championship.
ALTER TABLE standings ADD COLUMN IF NOT EXISTS bike TEXT;
-- A season row's scope, hand-curated from the announcement: series = 'SX'
-- for a Supercross-only deal (NULL = no limit announced); kind = 'arrival'
-- for a rider coming in full-time from elsewhere (MXGP), whose team name
-- may not change at all.
ALTER TABLE rider_seasons ADD COLUMN IF NOT EXISTS series TEXT;
ALTER TABLE rider_seasons ADD COLUMN IF NOT EXISTS kind TEXT;
-- The class an ANNOUNCEMENT gave (source 'news'). Entry lists and results
-- overwrite `class`, but an A1 entry list says nothing about Pro Motocross:
-- only an announcement (or that series' own entries) confirms a class there.
ALTER TABLE rider_seasons ADD COLUMN IF NOT EXISTS announced_class TEXT;

-- Who an entry list put in which series and class, per season. One row per
-- rider/season/series/class; region is the SX 250 region when the event has one.
CREATE TABLE IF NOT EXISTS rider_entries (
    rider_id    INTEGER NOT NULL REFERENCES riders(id),
    year        INTEGER NOT NULL,
    series      TEXT NOT NULL,
    class       TEXT NOT NULL,
    region      TEXT,
    updated_at  TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (rider_id, year, series, class)
);
-- Last-Modified of the Feld image + when we last asked, so audit_headshots.py
-- can flag riders whose photo predates their team change (= last season's kit).
ALTER TABLE riders ADD COLUMN IF NOT EXISTS headshot_source_mtime TIMESTAMPTZ;
ALTER TABLE riders ADD COLUMN IF NOT EXISTS headshot_checked_at TIMESTAMPTZ;
ALTER TABLE riders ADD COLUMN IF NOT EXISTS team_changed_at TIMESTAMPTZ;

-- Durable cache of scraped race-day session results. The API serves the session
-- browser from here (a ~50ms DB read) instead of re-scraping the results site on
-- every tap; it also survives server restarts and the results site going down.
-- Keyed by 'list' (the event's session list) or '{view}:{race_id}' (one session).
CREATE TABLE IF NOT EXISTS scraped_session_cache (
    cache_key   TEXT PRIMARY KEY,
    payload     JSONB NOT NULL,
    updated_at  TIMESTAMPTZ NOT NULL DEFAULT now()
);

-- Expo push-notification device tokens. No accounts — the token is the identity.
-- rider_ids holds the riders that device follows, so we can target "your rider"
-- alerts to just the people who care.
CREATE TABLE IF NOT EXISTS push_tokens (
    token       TEXT PRIMARY KEY,
    rider_ids   JSONB NOT NULL DEFAULT '[]'::jsonb,
    platform    TEXT,
    updated_at  TIMESTAMPTZ NOT NULL DEFAULT now()
);

-- Ledger so each notification fires exactly once. 'key' identifies the event
-- (e.g. 'result:{session}:{rider}', 'gate:{event}', 'leader:{season}:{class}');
-- 'value' holds state for stateful triggers (the class's last-notified leader).
CREATE TABLE IF NOT EXISTS push_sent (
    key      TEXT PRIMARY KEY,
    value    TEXT,
    sent_at  TIMESTAMPTZ NOT NULL DEFAULT now()
);

-- Per-device notification preferences (all on by default). Keys mirror the
-- triggers in src/notify.py: results | gate | leader | news.
ALTER TABLE push_tokens ADD COLUMN IF NOT EXISTS prefs JSONB NOT NULL
    DEFAULT '{"results": true, "gate": true, "leader": true, "news": true}'::jsonb;
-- Per-rider overrides for the rider-scoped alert types, keyed by rider id:
-- {"41": {"results": true, "news": false}, ...}. Missing rider/key falls back
-- to the device's global prefs above.
ALTER TABLE push_tokens ADD COLUMN IF NOT EXISTS rider_prefs JSONB NOT NULL
    DEFAULT '{}'::jsonb;

-- Live Activity push tokens (lock-screen running order). 'update' tokens
-- address one running activity; 'start' tokens (iOS 17.2+) let the server
-- launch the activity remotely on race day. Tokens rotate; stale ones are
-- pruned when APNs rejects them.
CREATE TABLE IF NOT EXISTS live_activity_tokens (
    token       TEXT PRIMARY KEY,
    kind        TEXT NOT NULL DEFAULT 'update',   -- 'update' | 'start'
    updated_at  TIMESTAMPTZ NOT NULL DEFAULT now()
);

-- A rider's number, team, bike and class FOR ONE SEASON. riders.team is "the
-- latest we know", which is right for a rider page and wrong for last season's
-- standings: riders change teams over the winter, and 2026's table must keep
-- showing what they raced in 2026. `source`, least to most trusted: 'news' (an
-- announced move, hand-checked, before any entry list), 'entry_list' (the
-- series' entry list for a round), 'results' (what they actually raced under).
-- A less trusted source never overwrites a more trusted one; see
-- src/rider_seasons.py.
CREATE TABLE IF NOT EXISTS rider_seasons (
    rider_id      INTEGER NOT NULL REFERENCES riders(id),
    year          INTEGER NOT NULL,
    number        TEXT,
    team          TEXT,
    manufacturer  TEXT,
    class         TEXT,
    source        TEXT NOT NULL,
    note          TEXT,
    updated_at    TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (rider_id, year)
);

-- Rider moves spotted in the news MXT collects (src/pipeline/watch_moves.py).
-- One row per article per rider. 'applied' went into rider_seasons as source
-- 'news' (a signing reported by two or more outlets that names a team we
-- recognise); 'pending' needs a person to confirm (a departure, a team we do
-- not recognise, one outlet only); 'rumour' never reaches the app.
CREATE TABLE IF NOT EXISTS rider_move_candidates (
    id          SERIAL PRIMARY KEY,
    article_id  INTEGER NOT NULL REFERENCES news_articles(id) ON DELETE CASCADE,
    rider_id    INTEGER NOT NULL REFERENCES riders(id),
    season      INTEGER NOT NULL,
    kind        TEXT NOT NULL,
    team        TEXT,
    class       TEXT,
    status      TEXT NOT NULL,
    seen_at     TIMESTAMPTZ NOT NULL DEFAULT now(),
    UNIQUE (article_id, rider_id)
);
-- One row per pipeline: who is running it, and when it last worked. See
-- scheduler.run_job and src/heartbeat.py.
CREATE TABLE IF NOT EXISTS job_runs (
    job        TEXT PRIMARY KEY,
    started_at TIMESTAMPTZ,          -- set while a runner has it
    last_ok    TIMESTAMPTZ,
    last_by    TEXT,                 -- server, github or local
    last_error TEXT,                 -- NULL once it works again
    alerted_at TIMESTAMPTZ
);
-- When Mitch's phone was told this one is stuck (watch_moves.alert_stuck).
ALTER TABLE rider_move_candidates ADD COLUMN IF NOT EXISTS alerted_at TIMESTAMPTZ;

-- The last season a rider raced, once he has announced his retirement. Set by
-- scripts/apply_announced_moves.py from an announcement; NULL for everyone
-- still racing. Rider pages say so rather than show a team as if he were.
ALTER TABLE riders ADD COLUMN IF NOT EXISTS retired_after INTEGER;
