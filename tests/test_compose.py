"""Tests for the text of Bluesky posts."""

from datetime import date, datetime, timedelta

import pytest

from badges.definitions import BADGE_DEFINITIONS
from post.compose import (
    MAX_POST_LENGTH,
    compose_daily_recap,
    compose_first_sighting,
    compose_tlc_update,
    format_age,
    format_duration,
    ordinal,
    progress_bar,
    progress_text,
    project_day,
)

PROGRESS = {"found": 1903, "total": 2000}


def make_find(**overrides) -> dict:
    now = datetime(2026, 12, 23, 12, 0)
    return {
        "sighting_id": 1,
        "vin": "VCF1ABCD123456789",
        "license_plate": "T123456C",
        "contributor_id": 7,
        "preferred_name": "Andy",
        "bluesky_handle": None,
        "borough": "Queens",
        "timestamp_et": now,
        "global_unique_sighting_index": 1903,
        "ocean_points": 17.8,
        "rolling_first_sighting_rate": 0.0562,
        "tlc_debut_on": date(2026, 8, 12),
        "tlc_tracking_began_on": date(2025, 12, 4),
        "contributor_sighting_index": 412,
        "previous_find_at": now - timedelta(days=2, hours=4),
        "sightings_since_previous_find": 36,
        **overrides,
    }


def make_contributor(contributor_id: int, count: int, new: int = 0, badges=(), **overrides):
    return {
        "contributor_id": contributor_id,
        "preferred_name": f"Spotter Number {contributor_id}",
        "bluesky_handle": None,
        "sighting_count": count,
        "first_sighting_count": new,
        "badges": list(badges),
        **overrides,
    }


def make_ocean(n: int, sighting_count: int = 0) -> dict:
    return {"vin": f"VCF1{n:013}", "license_plate": f"T{n:06}C", "sighting_count": sighting_count}


class TestProgress:
    @pytest.mark.parametrize(
        ("found", "total", "expected"),
        [
            (0, 100, "▒▒▒▒▒▒▒▒▒▒"),
            (452, 1000, "████▒▒▒▒▒▒"),
            (899, 1000, "████████▒▒"),
            (900, 1000, "██▱▱▱▱▱▱▱▱▱▱"),
            (928, 1000, "██▰▰▱▱▱▱▱▱▱▱"),
            (951, 1000, "██▰▰▰▰▰▱▱▱▱▱"),
            (1999, 2000, "██▰▰▰▰▰▰▰▰▰▱"),
            (2000, 2000, "██▰▰▰▰▰▰▰▰▰▰"),
            (0, 0, "▒▒▒▒▒▒▒▒▒▒"),
        ],
    )
    def test_bar_zooms_in_from_90_percent(self, found, total, expected):
        assert progress_bar(found, total) == expected

    def test_counts_down(self):
        assert progress_text(2602, 2803) == "📈 92.8% ██▰▰▱▱▱▱▱▱▱▱ (201 of 2,803 left)"
        assert progress_text(1267, 2803) == "📈 45.2% ████▒▒▒▒▒▒ (1,536 of 2,803 left)"
        assert progress_text(1999, 2000).endswith("(1 of 2,000 left)")
        assert progress_text(2000, 2000) == "🏁 100% ██▰▰▰▰▰▰▰▰▰▰ Every Ocean found!"


@pytest.mark.parametrize(
    ("elapsed", "expected"),
    [
        (timedelta(seconds=5), "1 minute"),
        (timedelta(minutes=59), "59 minutes"),
        (timedelta(hours=1, minutes=30), "1 hour"),
        (timedelta(days=1), "1 day"),
        (timedelta(days=3, hours=1), "3 days, 1 hour"),
    ],
)
def test_format_duration(elapsed, expected):
    assert format_duration(elapsed) == expected


class TestFirstSighting:
    def test_full_post(self):
        post = compose_first_sighting(make_find(), PROGRESS)
        assert post.text == (
            "🌊 New Ocean sighting!\n"
            "📈 95.1% ██▰▰▰▰▰▱▱▱▱▱ (97 of 2,000 left)\n\n"
            "T123456C\n"
            "- spotted by Andy in Queens, their 412th sighting\n"
            "- entered the fleet 4 months, 11 days ago\n\n"
            "17.8 ◎p earned (5.6% 🌊 lately)\n\n"
            "since the last 🌊\n"
            "- 36 sightings\n"
            "- 2 days, 4 hours"
        )
        links = {s.text: s.link for s in post.segments if s.link}
        assert links == {
            "T123456C": "https://oceansofnyc.com/ocean/VCF1ABCD123456789",
            "Andy": "https://oceansofnyc.com/contributor/7",
        }

    def test_mentions_handle_with_or_without_at(self):
        for handle in ("@a.bsky.social", "a.bsky.social"):
            post = compose_first_sighting(make_find(bluesky_handle=handle), PROGRESS)
            assert "- spotted by @a.bsky.social in Queens, their 412th" in post.text
            assert [s.handle for s in post.segments if s.handle] == ["a.bsky.social"]

    def test_the_bronx(self):
        text = compose_first_sighting(make_find(borough="Bronx"), PROGRESS).text
        assert "- spotted by Andy in the Bronx, their 412th sighting\n" in text

    def test_back_to_back_finds(self):
        find = make_find(sightings_since_previous_find=0)
        find["previous_find_at"] = find["timestamp_et"] - timedelta(minutes=47)
        text = compose_first_sighting(find, PROGRESS).text
        assert text.endswith("since the last 🌊\n- 0 sightings\n- 47 minutes")

    def test_ocean_from_the_first_import_has_no_known_debut(self):
        find = make_find(tlc_debut_on=date(2025, 12, 4))
        text = compose_first_sighting(find, PROGRESS).text
        assert "- entered the fleet > 1 year ago\n" in text

    def test_missing_details_are_left_out(self):
        find = make_find(
            borough=None,
            tlc_debut_on=None,
            ocean_points=None,
            rolling_first_sighting_rate=None,
            previous_find_at=None,
            sightings_since_previous_find=None,
            contributor_sighting_index=None,
        )
        assert compose_first_sighting(find, PROGRESS).text == (
            "🌊 New Ocean sighting!\n"
            "📈 95.1% ██▰▰▰▰▰▱▱▱▱▱ (97 of 2,000 left)\n\n"
            "T123456C\n"
            "- spotted by Andy"
        )

    def test_long_name_still_fits(self):
        post = compose_first_sighting(make_find(preferred_name="x" * 500), PROGRESS)
        assert len(post.text) <= MAX_POST_LENGTH


@pytest.mark.parametrize(
    ("n", "expected"),
    [
        (1, "1st"),
        (2, "2nd"),
        (3, "3rd"),
        (4, "4th"),
        (11, "11th"),
        (12, "12th"),
        (13, "13th"),
        (21, "21st"),
        (112, "112th"),
        (1412, "1,412th"),
    ],
)
def test_ordinal(n, expected):
    assert ordinal(n) == expected


@pytest.mark.parametrize(
    ("since", "on", "expected"),
    [
        (date(2026, 12, 23), date(2026, 12, 23), "today"),
        (date(2026, 12, 12), date(2026, 12, 23), "11 days ago"),
        (date(2026, 8, 12), date(2026, 12, 23), "4 months, 11 days ago"),
        (date(2026, 11, 23), date(2026, 12, 23), "1 month ago"),
        (date(2026, 1, 31), date(2026, 2, 28), "1 month ago"),  # month-end clamps
        (date(2026, 1, 31), date(2026, 2, 27), "27 days ago"),
        (date(2024, 9, 30), date(2026, 12, 23), "2 years, 2 months ago"),
    ],
)
def test_format_age(since, on, expected):
    assert format_age(since, on) == expected


class TestDailyRecap:
    def test_full_post(self):
        contributors = [
            make_contributor(1, 12, new=1, badges=["50_club"], bluesky_handle="@a.bsky.social"),
            make_contributor(2, 1, preferred_name=None),
        ]
        (post,) = compose_daily_recap(date(2026, 12, 23), contributors, PROGRESS)
        assert post.text == (
            "📅 Oceans of NYC - day 384\n"
            "13 sightings from 2 spotters, 1 new Ocean\n\n"
            "12 x @a.bsky.social, 🌊 1 new | 🎖️ 50 Club\n"
            "1 x Anonymous\n\n"
            "📈 95.1% ██▰▰▰▰▰▱▱▱▱▱ (97 of 2,000 left)"
        )
        assert post.card.url == "https://oceansofnyc.com/feed"

    def test_busy_day_continues_in_replies(self):
        contributors = [make_contributor(i, 50 - i) for i in range(1, 31)]
        contributors[-1]["badges"] = ["ocean_spotter"]
        root, *replies = compose_daily_recap(date(2026, 12, 2), contributors, PROGRESS)

        assert replies
        assert root.text.startswith("📅 Oceans of NYC - day")
        assert root.text.endswith("(97 of 2,000 left)")
        assert root.card and not any(r.card for r in replies)
        thread = [root, *replies]
        assert all(len(post.text) <= MAX_POST_LENGTH for post in thread)
        assert all(not r.text.startswith("\n") for r in replies)

        shown = [line for post in thread for line in post.text.splitlines() if " x Spotter" in line]
        assert shown[0] == "49 x Spotter Number 1"
        assert shown[-1] == "20 x Spotter Number 30, 🌊 Ocean Spotter"
        assert len(shown) == 30

    def test_line_with_too_many_badges_is_shortened(self):
        badges = [b.name for b in BADGE_DEFINITIONS]
        contributors = [make_contributor(1, 60, new=2, badges=badges), make_contributor(2, 1)]
        thread = compose_daily_recap(date(2026, 12, 2), contributors, PROGRESS)
        assert all(len(post.text) <= MAX_POST_LENGTH for post in thread)
        text = "\n".join(post.text for post in thread)
        assert "60 x Spotter Number 1, 🌊 2 new | 🌊 Ocean Spotter" in text
        assert " more badges" in text
        assert "1 x Spotter Number 2" in text


def test_project_day():
    assert project_day(date(2025, 12, 5)) == 1
    assert project_day(date(2026, 12, 23)) == 384


class TestTlcUpdate:
    def test_full_post(self):
        post = compose_tlc_update(
            [make_ocean(1)], [make_ocean(2, sighting_count=4), make_ocean(3)], PROGRESS
        )
        assert post.text == (
            "🚕 Today's TLC registry update\n\n"
            "🆕 1 Ocean added\nT000001C\n\n"
            "👋 2 Oceans retired\nT000002C (seen 4x), T000003C (never found)\n\n"
            "📈 95.1% ██▰▰▰▰▰▱▱▱▱▱ (97 of 2,000 left)"
        )
        assert post.card.url == "https://oceansofnyc.com/vehicles"

    def test_omits_empty_section(self):
        assert "retired" not in compose_tlc_update([make_ocean(1)], [], PROGRESS).text

    def test_long_lists_are_cut_short(self):
        oceans = [make_ocean(n) for n in range(40)]
        post = compose_tlc_update(oceans, oceans[:2], PROGRESS)
        assert len(post.text) <= MAX_POST_LENGTH
        assert "40 Oceans added" in post.text
        assert " more" in post.text
        assert "+ -" not in post.text
