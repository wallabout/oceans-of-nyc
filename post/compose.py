"""Text for every Bluesky post: new Oceans, the daily recap, and TLC updates.

Everything here is pure (no network, no database), so posts can be previewed and
tested as plain text. BlueskyClient.publish turns a Post into a real one.
"""

from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import date, timedelta

from badges.definitions import BADGE_BY_NAME

SITE_URL = "https://oceansofnyc.com"

# Day 1 of the hunt: the date of the first sighting in the database.
PROJECT_START = date(2025, 12, 5)

# Bluesky's limit is 300 graphemes. len() counts code points, which is never
# fewer than the graphemes, so staying under it with len() is always safe.
MAX_POST_LENGTH = 300
MAX_NAME_LENGTH = 40


@dataclass(frozen=True)
class Segment:
    """A run of post text, optionally a link or a mention."""

    text: str
    link: str | None = None
    handle: str | None = None


@dataclass(frozen=True)
class LinkCard:
    """A website preview card, for posts that don't carry a photo."""

    url: str
    title: str
    description: str


@dataclass(frozen=True)
class Post:
    segments: list[Segment]
    card: LinkCard | None = None

    @property
    def text(self) -> str:
        return "".join(s.text for s in self.segments)


# ==================== Shared pieces ====================


def plural(count: int, noun: str) -> str:
    return f"{count:,} {noun}{'' if count == 1 else 's'}"


def ordinal(n: int) -> str:
    """1st, 2nd, 3rd, 4th, 11th, 12th, 13th, 21st, 1,412th."""
    suffix = "th" if n % 100 in (11, 12, 13) else {1: "st", 2: "nd", 3: "rd"}.get(n % 10, "th")
    return f"{n:,}{suffix}"


def progress_bar(found: int, total: int, length: int = 10) -> str:
    """
    A bar for the fleet found so far. Rounds down: only a finished hunt is full.

    Below 90% it's a plain bar, each block worth 10%. From 90% it zooms in:
    "██" stands for the first 90%, then one ▰ (found) or ▱ (still to find)
    per percent, so single finds still move it.
    """
    permille = found * 1000 // total if total > 0 else 0
    if permille < 900:
        filled = permille * length // 1000
        return "█" * filled + "▒" * (length - filled)
    ones = min(10, (permille - 900) // 10)
    return "██" + "▰" * ones + "▱" * (10 - ones)


def progress_text(found: int, total: int) -> str:
    """One line, e.g. "📈 92.8% ██▰▰▱▱▱▱▱▱▱▱ (201 of 2,803 left)"."""
    left = max(0, total - found)
    permille = found * 1000 // total if total > 0 else 0
    bar = progress_bar(found, total)
    if left == 0:
        return f"🏁 100% {bar} Every Ocean found!"
    return f"📈 {permille // 10}.{permille % 10}% {bar} ({left:,} of {total:,} left)"


def format_duration(elapsed: timedelta) -> str:
    """Coarse elapsed time: "3 days, 4 hours", "5 hours" or "12 minutes"."""
    minutes = max(1, int(elapsed.total_seconds() // 60))
    days, remainder = divmod(minutes, 24 * 60)
    hours = remainder // 60
    if days:
        return plural(days, "day") + (f", {plural(hours, 'hour')}" if hours else "")
    if hours:
        return plural(hours, "hour")
    return plural(minutes, "minute")


def _add_months(day: date, months: int) -> date:
    month = day.month - 1 + months
    year, month = day.year + month // 12, month % 12 + 1
    last_day = (date(year + month // 12, month % 12 + 1, 1) - timedelta(days=1)).day
    return date(year, month, min(day.day, last_day))


def format_age(since: date, on: date) -> str:
    """How long ago in calendar terms: "4 months, 11 days ago", "1 year, 2 months ago"."""
    months = (on.year - since.year) * 12 + on.month - since.month
    if _add_months(since, months) > on:
        months -= 1
    days = (on - _add_months(since, max(0, months))).days
    years, months = divmod(max(0, months), 12)
    parts = [(years, "year"), (months, "month"), (days, "day")]
    shown = [plural(n, unit) for n, unit in parts if n][:2]
    return ", ".join(shown) + " ago" if shown else "today"


def ocean_url(vin: str) -> str:
    return f"{SITE_URL}/ocean/{vin}"


def contributor_segment(
    contributor_id: int, preferred_name: str | None, bluesky_handle: str | None
) -> Segment:
    """Mention contributors who have a handle; link the rest to their site page."""
    if bluesky_handle:
        handle = bluesky_handle.removeprefix("@")
        return Segment(f"@{handle}", handle=handle)

    name = preferred_name or "Anonymous"
    if len(name) > MAX_NAME_LENGTH:
        name = name[: MAX_NAME_LENGTH - 1] + "…"
    return Segment(name, link=f"{SITE_URL}/contributor/{contributor_id}")


def badge_labels(badge_names: Sequence[str]) -> list[str]:
    badges = [BADGE_BY_NAME[name] for name in badge_names if name in BADGE_BY_NAME]
    return [f"{b.emoji} {b.display_name}" for b in badges]


def _longest_fit(build: Callable[[int], Post], most: int) -> Post:
    """The post showing as many of `most` optional items as fit the length limit."""
    for shown in range(most, 0, -1):
        post = build(shown)
        if len(post.text) <= MAX_POST_LENGTH:
            return post
    return build(0)


# ==================== Posts ====================


def compose_first_sighting(sighting: dict, progress: dict) -> Post:
    """
    Announce a newly found Ocean. The sighting's photo is attached by the caller.

    Args:
        sighting: A row from SightingsDatabase.get_unposted_first_sightings()
        progress: SightingsDatabase.get_ocean_progress()
    """
    segments = [
        Segment(
            f"🌊 New Ocean sighting!\n{progress_text(progress['found'], progress['total'])}\n\n"
        ),
        Segment(sighting["license_plate"], link=ocean_url(sighting["vin"])),
        Segment("\n- spotted by "),
        contributor_segment(
            sighting["contributor_id"], sighting["preferred_name"], sighting["bluesky_handle"]
        ),
    ]
    borough = sighting["borough"]
    if borough:
        segments.append(Segment(f" in {'the Bronx' if borough == 'Bronx' else borough}"))
    if sighting["contributor_sighting_index"]:
        count = ordinal(sighting["contributor_sighting_index"])
        segments.append(Segment(f", their {count} sighting"))
    debut = sighting["tlc_debut_on"]
    if debut is not None and debut == sighting["tlc_tracking_began_on"]:
        # Already on the road at the first TLC import (Dec 4, 2025), so its real
        # debut is unknown, but it has been in the fleet for over a year.
        segments.append(Segment("\n- entered the fleet > 1 year ago"))
    elif debut is not None:
        age = format_age(debut, sighting["timestamp_et"].date())
        segments.append(Segment(f"\n- entered the fleet {age}"))

    points = sighting["ocean_points"]
    if points:
        line = f"\n\n{points:,.1f} ◎p earned"
        rate = sighting["rolling_first_sighting_rate"]
        if rate is not None:
            line += f" ({rate * 100:.1f}% 🌊 lately)"
        segments.append(Segment(line))

    if sighting["previous_find_at"] is not None:
        waited = format_duration(sighting["timestamp_et"] - sighting["previous_find_at"])
        repeats = sighting["sightings_since_previous_find"]
        segments.append(
            Segment(f"\n\nsince the last 🌊\n- {plural(repeats, 'sighting')}\n- {waited}")
        )

    return Post(segments)


def project_day(day: date) -> int:
    """Which day of the hunt this is: PROJECT_START is day 1."""
    return (day - PROJECT_START).days + 1


def compose_daily_recap(day: date, contributors: Sequence[dict], progress: dict) -> list[Post]:
    """
    Sum up a day: who contributed, how much, and the badges they earned.

    Returns a thread: the first post has the summary, the countdown and as many
    contributors as fit; the rest continue in replies, so nobody is left out.

    Args:
        day: The day being summed up
        contributors: SightingsDatabase.get_daily_recap(day), busiest first. Must
            not be empty; there's nothing to post about a day without sightings.
        progress: SightingsDatabase.get_ocean_progress()
    """
    sightings = sum(c["sighting_count"] for c in contributors)
    finds = sum(c["first_sighting_count"] for c in contributors)
    header = Segment(
        f"📅 Oceans of NYC - day {project_day(day):,}\n"
        f"{plural(sightings, 'sighting')} from {plural(len(contributors), 'spotter')}, "
        f"{plural(finds, 'new Ocean') if finds else 'no new Oceans'}\n"
    )
    footer = Segment(f"\n\n{progress_text(progress['found'], progress['total'])}")
    card = LinkCard(
        url=f"{SITE_URL}/feed",
        title="See every sighting | Oceans of NYC",
        description="Photos of all the Oceans spotted around the city, newest first.",
    )

    def line(c: dict, first: bool = False) -> list[Segment]:
        finds = [f"🌊 {c['first_sighting_count']} new"] if c["first_sighting_count"] else []
        badges = badge_labels(c["badges"])

        def build(shown: int) -> Post:
            hidden = len(badges) - shown
            extras = finds + badges[:shown]
            if hidden:
                extras.append(f"+ {plural(hidden, 'more badge')}")
            return Post(
                [
                    Segment(f"{'' if first else chr(10)}{c['sighting_count']:,} x "),
                    contributor_segment(
                        c["contributor_id"], c["preferred_name"], c["bluesky_handle"]
                    ),
                    *([Segment(", " + " | ".join(extras))] if extras else []),
                ]
            )

        # A big first day can earn more badges than fit in a whole post
        return _longest_fit(build, len(badges)).segments

    def length(segments: list[Segment]) -> int:
        return sum(len(s.text) for s in segments)

    remaining = list(contributors)
    lines: list[Segment] = [header]
    while remaining and length([*lines, *line(remaining[0]), footer]) <= MAX_POST_LENGTH:
        lines += line(remaining.pop(0))
    thread = [Post([*lines, footer], card)]

    while remaining:
        lines = line(remaining.pop(0), first=True)
        while remaining and length([*lines, *line(remaining[0])]) <= MAX_POST_LENGTH:
            lines += line(remaining.pop(0))
        thread.append(Post(lines))
    return thread


def compose_tlc_update(added: Sequence[dict], retired: Sequence[dict], progress: dict) -> Post:
    """
    List the Oceans that joined and left the TLC registry in the latest snapshot.

    Args:
        added, retired: From SightingsDatabase.get_tlc_changes(). At least one
            must be non-empty.
        progress: SightingsDatabase.get_ocean_progress()
    """
    card = LinkCard(
        url=f"{SITE_URL}/vehicles",
        title="Every Ocean in NYC | Oceans of NYC",
        description="Which ones have been found, and which are still out there?",
    )

    def section(title: str, oceans: Sequence[dict], shown: int, retiring: bool) -> list[Segment]:
        if not oceans:
            return []
        segments = [Segment(f"\n\n{title}")]
        for i, ocean in enumerate(oceans[:shown]):
            segments.append(Segment(", " if i else "\n"))
            segments.append(Segment(ocean["license_plate"], link=ocean_url(ocean["vin"])))
            if retiring:
                count = ocean["sighting_count"]
                segments.append(Segment(f" (seen {count:,}x)" if count else " (never found)"))
        hidden = len(oceans) - shown
        if shown and hidden > 0:
            segments.append(Segment(f" + {hidden} more"))
        return segments

    def build(shown: int) -> Post:
        return Post(
            [
                Segment("🚕 Today's TLC registry update"),
                *section(f"🆕 {plural(len(added), 'Ocean')} added", added, shown, False),
                *section(f"👋 {plural(len(retired), 'Ocean')} retired", retired, shown, True),
                Segment(f"\n\n{progress_text(progress['found'], progress['total'])}"),
            ],
            card,
        )

    return _longest_fit(build, max(len(added), len(retired)))
