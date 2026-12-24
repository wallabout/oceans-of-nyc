"""Tests for the text of Bluesky posts."""

from datetime import date, datetime, timedelta

import pytest

from post.compose import (
    MAX_POST_LENGTH,
    compose_daily_recap,
    compose_first_sighting,
    compose_tlc_update,
    format_duration,
    progress_bar,
    progress_text,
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
        post = compose_first_sighting(make_find(), PROGRESS, ["50_club"])
        assert post.text == (
            "🌊 New Ocean found: T123456C\n"
            "Ocean #1,903, spotted by Andy in Queens\n\n"
            "⏳ 2 days, 4 hours and 36 sightings since the last new Ocean\n"
            "🎖️ 50 Club\n\n"
            "📈 95.1% ██▰▰▰▰▰▱▱▱▱▱ (97 of 2,000 left)\n\n"
            "See it on oceansofnyc.com"
        )
        links = [s.link for s in post.segments if s.link]
        assert "https://oceansofnyc.com/ocean/VCF1ABCD123456789" in links
        assert "https://oceansofnyc.com/contributor/7" in links

    def test_mentions_handle_with_or_without_at(self):
        for handle in ("@a.bsky.social", "a.bsky.social"):
            post = compose_first_sighting(make_find(bluesky_handle=handle), PROGRESS, [])
            assert "spotted by @a.bsky.social in" in post.text
            assert [s.handle for s in post.segments if s.handle] == ["a.bsky.social"]

    def test_the_bronx(self):
        text = compose_first_sighting(make_find(borough="Bronx"), PROGRESS, []).text
        assert "spotted by Andy in the Bronx" in text

    def test_back_to_back_finds(self):
        post = compose_first_sighting(make_find(sightings_since_previous_find=0), PROGRESS, [])
        assert "Back to back!" in post.text

    def test_very_first_find_has_no_gap(self):
        find = make_find(previous_find_at=None, sightings_since_previous_find=None)
        assert "⏳" not in compose_first_sighting(find, PROGRESS, []).text

    def test_drops_badges_that_do_not_fit(self):
        badges = ["50_club", "busy_week", "busy_month", "5_boro", "road_tripper", "t8_club"] * 3
        post = compose_first_sighting(make_find(preferred_name="x" * 100), PROGRESS, badges)
        assert len(post.text) <= MAX_POST_LENGTH
        assert "50 Club" in post.text
        assert post.text.endswith("oceansofnyc.com")


class TestDailyRecap:
    def test_full_post(self):
        contributors = [
            make_contributor(1, 12, new=1, badges=["50_club"], bluesky_handle="@a.bsky.social"),
            make_contributor(2, 1, preferred_name=None),
        ]
        post = compose_daily_recap(date(2026, 12, 2), contributors, PROGRESS)
        assert post.text == (
            "📅 Wednesday, Dec 2\n"
            "13 sightings from 2 spotters, 1 new Ocean\n\n"
            "@a.bsky.social 12 | 🌊 1 new | 🎖️ 50 Club\n"
            "Anonymous 1\n\n"
            "📈 95.1% ██▰▰▰▰▰▱▱▱▱▱ (97 of 2,000 left)"
        )
        assert post.card.url == "https://oceansofnyc.com/feed"

    def test_busy_day_keeps_badge_earners(self):
        contributors = [make_contributor(i, 50 - i) for i in range(1, 30)]
        contributors.append(make_contributor(30, 1, badges=["ocean_spotter"]))
        post = compose_daily_recap(date(2026, 12, 2), contributors, PROGRESS)
        assert len(post.text) <= MAX_POST_LENGTH
        assert "Spotter Number 1 49" in post.text
        assert "Spotter Number 30 1 | 🌊 Ocean Spotter" in post.text
        shown = post.text.count("Spotter Number")
        assert f"+ {30 - shown} more" in post.text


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
