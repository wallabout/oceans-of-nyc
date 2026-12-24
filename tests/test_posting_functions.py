"""Tests for the Modal functions that decide what gets posted to Bluesky and when."""

from datetime import date
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
from freezegun import freeze_time

import modal_app
from tests.test_compose import make_contributor, make_find, make_ocean

NINE_AM_ET = "2026-12-23T14:00:00Z"
NOON_ET = "2026-12-23T17:00:00Z"


@pytest.fixture
def db():
    db = MagicMock()
    db.get_ocean_progress.side_effect = lambda **_: {"found": 1903, "total": 2000}
    db.get_badges_for_sightings.return_value = {}
    db.claim_sightings_for_posting.side_effect = lambda ids: ids
    db.claim_daily_post.return_value = True
    with patch("database.SightingsDatabase", return_value=db):
        yield db


@pytest.fixture
def bluesky():
    client = MagicMock()
    client.publish.return_value = SimpleNamespace(uri="at://post")
    client.publish_thread.side_effect = lambda posts: [
        SimpleNamespace(uri=f"at://post/{i}") for i in range(len(posts))
    ]
    with patch("post.bluesky.BlueskyClient", return_value=client):
        yield client


@pytest.fixture(autouse=True)
def modal_stubs():
    with (
        patch.object(modal_app, "volume"),
        patch.object(modal_app.process_sightings_queue, "spawn"),
        patch("time.sleep"),
    ):
        yield


def published_texts(bluesky):
    return [call.args[0].text for call in bluesky.publish.call_args_list]


def published_threads(bluesky):
    return [[post.text for post in call.args[0]] for call in bluesky.publish_thread.call_args_list]


class TestAnnounceNewOceans:
    def finds(self):
        return [
            make_find(sighting_id=1, license_plate="T1", image_filename="a.jpg"),
            make_find(sighting_id=2, license_plate="T2", image_filename="b.jpg"),
        ]

    def test_one_post_each_counting_down(self, db, bluesky):
        db.get_unposted_first_sightings.return_value = self.finds()
        assert modal_app.process_sightings_queue.local()["posted"] == 2
        first, second = published_texts(bluesky)
        assert "T1" in first and "(98 of 2,000 left)" in first
        assert "T2" in second and "(97 of 2,000 left)" in second
        assert db.mark_as_posted.call_count == 2

    def test_skips_find_claimed_by_another_worker(self, db, bluesky):
        db.get_unposted_first_sightings.return_value = self.finds()
        db.claim_sightings_for_posting.side_effect = lambda ids: [i for i in ids if i != 1]
        assert modal_app.process_sightings_queue.local()["posted"] == 1
        assert "T2" in published_texts(bluesky)[0]

    def test_failed_post_releases_claim(self, db, bluesky):
        db.get_unposted_first_sightings.return_value = self.finds()
        bluesky.publish.side_effect = RuntimeError("down")
        assert modal_app.process_sightings_queue.local()["error"] == "down"
        db.release_sighting_claims.assert_called_once_with([1])
        db.mark_as_posted.assert_not_called()

    def test_dry_run_posts_nothing(self, db, bluesky):
        db.get_unposted_first_sightings.return_value = self.finds()
        modal_app.process_sightings_queue.local(dry_run=True)
        bluesky.publish.assert_not_called()
        bluesky.publish_thread.assert_not_called()
        db.claim_sightings_for_posting.assert_not_called()


class TestDailyUpdate:
    def tlc(self, added, retired, day=date(2026, 12, 23)):
        return {"snapshot_date": day, "added": added, "retired": retired}

    @freeze_time(NINE_AM_ET)
    def test_morning_recaps_yesterday(self, db, bluesky):
        db.get_daily_recap.return_value = [make_contributor(1, 3)]
        assert modal_app.post_daily_update.local()["posted"]
        ((root,),) = published_threads(bluesky)
        assert root.startswith("📅 Oceans of NYC - day 383\n")
        db.finish_daily_post.assert_called_once_with("recap", date(2026, 12, 22), "at://post/0")
        db.get_ocean_progress.assert_called_with(as_of=date(2026, 12, 22))

    @freeze_time(NOON_ET)
    def test_noon_posts_tlc_changes(self, db, bluesky):
        db.get_tlc_changes.return_value = self.tlc([make_ocean(1)], [])
        assert modal_app.post_daily_update.local()["posted"]
        assert "1 Ocean added" in published_threads(bluesky)[0][0]

    @freeze_time(NOON_ET)
    @pytest.mark.parametrize(
        ("added", "retired", "day"),
        [
            (0, 0, date(2026, 12, 23)),  # nothing changed
            (1, 0, date(2026, 12, 22)),  # today's import failed
            (0, 101, date(2026, 12, 23)),  # truncated export
        ],
    )
    def test_no_tlc_post(self, db, bluesky, added, retired, day):
        db.get_tlc_changes.return_value = self.tlc(
            [make_ocean(n) for n in range(added)], [make_ocean(n) for n in range(retired)], day
        )
        assert not modal_app.post_daily_update.local()["posted"]
        bluesky.publish.assert_not_called()
        bluesky.publish_thread.assert_not_called()

    @freeze_time(NINE_AM_ET)
    def test_quiet_day_has_no_recap(self, db, bluesky):
        db.get_daily_recap.return_value = []
        assert not modal_app.post_daily_update.local()["posted"]
        bluesky.publish.assert_not_called()
        bluesky.publish_thread.assert_not_called()

    @freeze_time(NINE_AM_ET)
    def test_already_posted(self, db, bluesky):
        db.get_daily_recap.return_value = [make_contributor(1, 3)]
        db.claim_daily_post.return_value = False
        assert not modal_app.post_daily_update.local()["posted"]
        bluesky.publish.assert_not_called()
        bluesky.publish_thread.assert_not_called()

    @freeze_time(NINE_AM_ET)
    def test_failed_post_gives_up_claim(self, db, bluesky):
        db.get_daily_recap.return_value = [make_contributor(1, 3)]
        bluesky.publish_thread.side_effect = RuntimeError("down")
        with pytest.raises(RuntimeError):
            modal_app.post_daily_update.local()
        db.finish_daily_post.assert_called_once_with("recap", date(2026, 12, 22), None)
