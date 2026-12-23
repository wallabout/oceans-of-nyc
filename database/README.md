# Database Module

This module handles all database operations for the Oceans of NYC project using Neon PostgreSQL.

## Setup

This app uses [Neon](https://neon.tech) for PostgreSQL hosting:
1. Sign up for a free account at [neon.tech](https://neon.tech)
2. Create a new project
3. Copy the connection string to your `.env` file as `DATABASE_URL`

```bash
DATABASE_URL=postgresql://user:password@host/database
```

The database schema is automatically created on first run.

## Schema

### Tables

#### `sightings`
Stores Fisker Ocean sighting records:
- `id` - Auto-incrementing primary key
- `license_plate` - License plate number (required, non-nullable)
- `timestamp` - ISO timestamp when the vehicle was spotted
- `latitude` - GPS latitude (nullable)
- `longitude` - GPS longitude (nullable)
- `image_path` - Path to sighting image
- `created_at` - When the record was created
- `post_uri` - Bluesky post URI (null if not posted; repeat sightings aren't)
- `contributor_id` - Foreign key to contributors table

#### `contributors`
Stores contributor information:
- `id` - Auto-incrementing primary key
- `phone_number` - Phone number (for SMS submissions)
- `bluesky_handle` - Bluesky handle (for attribution)
- `preferred_name` - Display name for attribution

#### `sighting_tags`
Stores anonymous community tags nominated on a sighting's photo:
- `id` - Auto-incrementing primary key
- `sighting_id` - Foreign key to sightings (cascade delete)
- `tag_name` - Tag identifier, validated against `tags/definitions.py`
- `submitter_fingerprint` - Browser-generated id (or `ip-<hash>` fallback)
- `ip_hash` - Salted SHA-256 of the request IP (raw IPs are never stored)
- `user_agent` - Truncated User-Agent string
- `created_at` - When the nomination was recorded

A unique index on `(sighting_id, tag_name, submitter_fingerprint)` drops repeat
nominations from the same visitor. The `sighting_tags_export` view aggregates
counts per photo for `web/tags.json`.

#### `daily_posts`
One row per scheduled Bluesky post, so each goes out at most once a day:
- `kind`, `post_date` - Primary key; `kind` is `recap` or `tlc`
- `claimed_at` - When a worker last claimed it
- `post_uri` - Bluesky post URI (null while in flight)

#### `tlc_vehicles`
Stores NYC TLC vehicle data:
- `dmv_license_plate_number` - License plate (primary key)
- `vehicle_vin_number` - VIN
- `vehicle_year` - Year
- `name` - Owner name
- `base_name` - Base company name
- `base_type` - Base type (e.g., BLACK-CAR)

## Usage

### Initialize Database

```python
from database import SightingsDatabase

db = SightingsDatabase()
```

### Add a Sighting

```python
sighting_id = db.add_sighting(
    license_plate="T731580C",
    timestamp="2025-11-15T11:18:06",
    latitude=40.7224,
    longitude=-73.9804,
    image_path="/path/to/image.jpg",
    contributor_id=1
)
```

### Get Unposted Sightings

```python
# Only first sightings of a vehicle are posted
for find in db.get_unposted_first_sightings():
    print(f"Plate: {find['license_plate']}, Timestamp: {find['timestamp_et']}")
```

### Mark as Posted

```python
db.mark_as_posted(sighting_id, post_uri="at://did:plc:xyz/app.bsky.feed.post/abc123")
```

## Module Structure

- `models.py` - SightingsDatabase class with all database operations
- `__init__.py` - Public API exports
