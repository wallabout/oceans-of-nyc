# Post Module

What gets posted to Bluesky, and how.

| Post | When | Links to |
| --- | --- | --- |
| **New Ocean** | As soon as a vehicle's first sighting is confirmed | The Ocean's page, plus the contributor's if they have no Bluesky handle |
| **Daily recap** | 9 AM ET, for the previous day | `/feed` card, contributor pages |
| **TLC update** | Noon ET, if Oceans were added or retired since the last snapshot | `/vehicles` card, each Ocean's page |

Repeat sightings don't get their own post; they count toward the recap. A day
with nothing to report gets no recap or TLC update.

## Examples

```
🌊 New Ocean found: T123456C
Ocean #1,903, spotted by Andy in Queens

⏳ 2 days, 4 hours and 36 sightings since the last new Ocean
🎖️ 50 Club

📈 95.1% ██▰▰▰▰▰▱▱▱▱▱ (97 of 2,000 left)

See it on oceansofnyc.com
```

```
📅 Wednesday, Dec 2
13 sightings from 2 spotters, 1 new Ocean

@spotter.bsky.social 12 | 🌊 1 new | 🎖️ 50 Club
Andy 1

📈 95.1% ██▰▰▰▰▰▱▱▱▱▱ (97 of 2,000 left)
```

```
🚕 Today's TLC registry update

🆕 1 Ocean added
T000001C

👋 2 Oceans retired
T000002C (seen 4x), T000003C (never found)

📈 95.1% ██▰▰▰▰▰▱▱▱▱▱ (97 of 2,000 left)
```

Below 90% found the bar is a plain one, a block per 10%. From 90% it zooms in:
`██` stands for the first 90%, then one `▰` (found) or `▱` (to find) per percent.
Retired Oceans that nobody found leave the total; see the `ocean_findability` view.

## Previewing

```bash
# Print each kind of post from current data (only needs DATABASE_URL)
uv run python main.py preview-posts

# Dry-run the deployed functions
uv run modal run modal_app.py --command=post --dry-run
uv run modal run modal_app.py --command=post-recap --dry-run
uv run modal run modal_app.py --command=post-tlc --dry-run
```

## Module Structure

- `compose.py` - Builds each post's text, links and card. Pure, so it's easy to test.
- `bluesky.py` - `BlueskyClient`: login, image compression, publishing a composed post.

Scheduling lives in `modal_app.py` (`process_sightings_queue`, `post_daily_update`).

## Setup

Create an app password in [Bluesky's settings](https://bsky.app/settings/app-passwords)
(not your account password) and add it to `.env`:

```bash
BLUESKY_HANDLE=your-handle.bsky.social
BLUESKY_PASSWORD=your-app-password
```
