-- One row per scheduled Bluesky post (the daily recap and the TLC update), so
-- each goes out at most once a day.
--
-- A worker claims (kind, post_date) with a single INSERT ... ON CONFLICT before
-- posting. Like sightings.posting_claimed_at, that stays atomic behind Neon's
-- connection pooler, where a session-level advisory lock does not.
--
-- post_uri is null while a post is in flight, or if the worker died mid-post.
CREATE TABLE IF NOT EXISTS daily_posts (
    kind TEXT NOT NULL,
    post_date DATE NOT NULL,
    claimed_at TIMESTAMPTZ NOT NULL DEFAULT now(),
    post_uri TEXT,
    PRIMARY KEY (kind, post_date)
);
