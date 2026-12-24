"""Database tests for what the Bluesky posts are built from."""

from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

import pytest

from database import SightingsDatabase

pytestmark = pytest.mark.db


@pytest.fixture
def db(test_db_url, clean_db):
    return SightingsDatabase(test_db_url)


def sql(conn, query, params=()):
    cursor = conn.cursor()
    cursor.execute(query, params)
    rows = cursor.fetchall() if cursor.description else None
    conn.commit()
    return rows


def add_sighting(conn, contributor_id, vin, hours_ago=0.0, at=None):
    """Insert a sighting reported `hours_ago`, or at a fixed UTC time."""
    return sql(
        conn,
        """
        INSERT INTO sightings
            (license_plate, timestamp, created_at, contributor_id, vin, image_filename)
        SELECT 'T' || right(%(vin)s, 6) || 'C', t, t, %(contributor)s, %(vin)s,
               gen_random_uuid() || '.jpg'
        FROM (SELECT COALESCE(%(at)s::timestamptz, NOW() - %(hours)s * INTERVAL '1 hour') AS t) x
        RETURNING id
        """,
        {"vin": vin, "contributor": contributor_id, "at": at, "hours": hours_ago},
    )[0][0]


def add_tlc(conn, vin, first, last, plate=None):
    sql(
        conn,
        "INSERT INTO tlc_vehicles (vin, license_plate, first_reported_on, most_recently_reported_on)"
        " VALUES (%s, %s, %s, %s)",
        (vin, plate or f"T{vin[-6:]}C", first, last),
    )


VIN_A, VIN_B, VIN_C, VIN_D, VIN_E = (f"VCF1ABCD{n * 111111:09}" for n in range(1, 6))


class TestFirstSightings:
    def test_only_first_sightings_with_gap(self, db, clean_db, sample_contributor):
        first = add_sighting(clean_db, sample_contributor, VIN_A, hours_ago=10)
        add_sighting(clean_db, sample_contributor, VIN_A, hours_ago=8)
        add_sighting(clean_db, sample_contributor, VIN_A, hours_ago=7)
        second = add_sighting(clean_db, sample_contributor, VIN_B, hours_ago=5)

        finds = db.get_unposted_first_sightings()

        assert [f["sighting_id"] for f in finds] == [first, second]
        assert finds[0]["previous_find_at"] is None
        assert finds[1]["sightings_since_previous_find"] == 2
        # One first sighting among the three sightings before it
        assert float(finds[1]["rolling_first_sighting_rate"]) == pytest.approx(1 / 3)
        assert float(finds[1]["ocean_points"]) == pytest.approx(3)
        assert finds[1]["contributor_sighting_index"] == 4
        gap = finds[1]["timestamp_et"] - finds[1]["previous_find_at"]
        assert gap.total_seconds() == pytest.approx(5 * 3600, abs=5)

    def test_skips_posted_claimed_and_old(self, db, clean_db, sample_contributor):
        old = add_sighting(clean_db, sample_contributor, VIN_A, hours_ago=100)
        posted = add_sighting(clean_db, sample_contributor, VIN_B, hours_ago=3)
        claimed = add_sighting(clean_db, sample_contributor, VIN_C, hours_ago=2)
        fresh = add_sighting(clean_db, sample_contributor, VIN_D, hours_ago=1)
        db.mark_as_posted(posted, "at://x")
        db.claim_sightings_for_posting([claimed])

        assert [f["sighting_id"] for f in db.get_unposted_first_sightings()] == [fresh]
        assert db.get_first_sighting(posted)["post_uri"] == "at://x"
        assert db.get_first_sighting(old)["post_uri"] is None
        assert db.get_first_sighting()["sighting_id"] == fresh

    def test_repeat_is_not_a_first_sighting(self, db, clean_db, sample_contributor):
        add_sighting(clean_db, sample_contributor, VIN_A, hours_ago=2)
        repeat = add_sighting(clean_db, sample_contributor, VIN_A, hours_ago=1)
        assert db.get_first_sighting(repeat) is None


def test_progress_counts_a_replated_ocean_once(db, clean_db, sample_contributor):
    today = date.today().isoformat()
    add_tlc(clean_db, VIN_A, "2023-01-01", "2023-06-01", plate="T000001C")
    add_tlc(clean_db, VIN_A, "2023-06-02", today, plate="T000002C")
    add_tlc(clean_db, VIN_B, "2023-01-01", today)
    add_tlc(clean_db, VIN_C, "2023-01-01", "2023-06-01")  # retired, never found
    for plate in ("T000001C", "T000002C"):
        sighting = add_sighting(clean_db, sample_contributor, VIN_A)
        sql(clean_db, "UPDATE sightings SET license_plate = %s WHERE id = %s", (plate, sighting))

    assert db.get_ocean_progress() == {"found": 1, "total": 2}
    # Days are ET days; the UTC date is already tomorrow's in the evening
    today_et = datetime.now(ZoneInfo("America/New_York")).date()
    yesterday_et = today_et - timedelta(days=1)
    assert db.get_ocean_progress(as_of=today_et) == {"found": 1, "total": 2}
    assert db.get_ocean_progress(as_of=yesterday_et) == {"found": 0, "total": 2}
    find = db.get_first_sighting()
    assert find["tlc_debut_on"] == find["tlc_tracking_began_on"] == date(2023, 1, 1)


def test_daily_recap_uses_the_et_day(db, clean_db, sample_contributor):
    other = db.get_or_create_contributor(phone_number="+15550000000")
    # Dec 2 in New York runs from 05:00 UTC on Dec 2 to 05:00 UTC on Dec 3
    before = add_sighting(clean_db, sample_contributor, VIN_A, at="2026-12-02T04:59:00Z")
    add_sighting(clean_db, sample_contributor, VIN_A, at="2026-12-02T05:01:00Z")
    earning = add_sighting(clean_db, other, VIN_B, at="2026-12-02T20:00:00Z")
    add_sighting(clean_db, other, VIN_A, at="2026-12-03T04:59:00Z")
    add_sighting(clean_db, other, VIN_C, at="2026-12-03T05:01:00Z")
    db.save_badge(other, "ocean_spotter", earning)
    db.save_badge(sample_contributor, "ocean_spotter", before)

    recap = db.get_daily_recap(date(2026, 12, 2))

    assert [
        (c["contributor_id"], c["sighting_count"], c["first_sighting_count"], c["badges"])
        for c in recap
    ] == [(other, 2, 1, ["ocean_spotter"]), (sample_contributor, 1, 0, [])]
    assert db.get_daily_recap(date(2026, 12, 25)) == []


class TestTlcChanges:
    def snapshots(self, conn, *days):
        for day in days:
            sql(
                conn,
                "INSERT INTO tlc_vehicle_history (date, global_ocean_count, active_ocean_count)"
                " VALUES (%s, 1, 1)",
                (day,),
            )

    def test_added_and_retired(self, db, clean_db, sample_contributor):
        # No snapshot on the 2nd (failed import), so the 3rd compares with the 1st
        self.snapshots(clean_db, "2026-11-30", "2026-12-01", "2026-12-03")
        add_tlc(clean_db, VIN_A, "2023-01-01", "2026-12-03")  # still active
        add_tlc(clean_db, VIN_B, "2026-12-03", "2026-12-03")  # added
        add_tlc(clean_db, VIN_C, "2023-01-01", "2026-12-01")  # retired
        add_tlc(clean_db, VIN_D, "2023-01-01", "2026-11-30")  # retired earlier
        add_tlc(clean_db, VIN_E, "2023-01-01", "2026-12-01", plate="T000001C")
        add_tlc(clean_db, VIN_E, "2026-12-03", "2026-12-03", plate="T000002C")  # new plate only
        add_sighting(clean_db, sample_contributor, VIN_C)

        changes = db.get_tlc_changes()

        assert changes["snapshot_date"] == date(2026, 12, 3)
        assert [o["vin"] for o in changes["added"]] == [VIN_B]
        assert [(o["vin"], o["sighting_count"]) for o in changes["retired"]] == [(VIN_C, 1)]

    def test_quiet_day_does_not_repeat_older_retirements(self, db, clean_db):
        self.snapshots(clean_db, "2026-12-01", "2026-12-02", "2026-12-03")
        add_tlc(clean_db, VIN_A, "2023-01-01", "2026-12-03")
        add_tlc(clean_db, VIN_B, "2023-01-01", "2026-12-01")
        changes = db.get_tlc_changes()
        assert changes["added"] == changes["retired"] == []

    def test_needs_two_snapshots(self, db, clean_db):
        self.snapshots(clean_db, "2026-12-03")
        add_tlc(clean_db, VIN_A, "2026-12-03", "2026-12-03")
        assert db.get_tlc_changes() is None


class TestDailyPostClaim:
    DAY = date(2026, 12, 2)

    def test_claimed_once(self, db):
        assert db.claim_daily_post("recap", self.DAY)
        assert not db.claim_daily_post("recap", self.DAY)
        assert db.claim_daily_post("tlc", self.DAY)

    def test_failed_post_can_be_retried_but_finished_one_cannot(self, db, clean_db):
        db.claim_daily_post("recap", self.DAY)
        db.finish_daily_post("recap", self.DAY, None)
        assert db.claim_daily_post("recap", self.DAY)

        db.finish_daily_post("recap", self.DAY, "at://x")
        sql(clean_db, "UPDATE daily_posts SET claimed_at = %s", (datetime(2020, 1, 1),))
        assert not db.claim_daily_post("recap", self.DAY)

    def test_stale_claim_expires(self, db, clean_db):
        db.claim_daily_post("recap", self.DAY)
        sql(clean_db, "UPDATE daily_posts SET claimed_at = NOW() - INTERVAL '11 minutes'")
        assert db.claim_daily_post("recap", self.DAY)
