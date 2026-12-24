"""
Modal app for automated Bluesky posting of Fisker Ocean sightings.

This serverless app announces newly found Oceans on Bluesky as they come in, and
posts a daily recap and TLC registry update.
Images are stored in a Modal volume for persistent access.
"""

import contextlib
from datetime import UTC
from typing import Any, TypedDict

import modal

# Create Modal app
app = modal.App("oceans-of-nyc")

# Define the container image with all dependencies and source code
image = (
    modal.Image.debian_slim(python_version="3.12")
    .pip_install(
        "psycopg2-binary>=2.9.11",
        "pillow>=10.0.0",
        "requests>=2.31.0",
        "atproto>=0.0.55",
        "python-dotenv>=1.0.0",
        "staticmap>=0.5.7",
        "fastapi>=0.115.0",
        "twilio>=9.0.0",
        "boto3>=1.42.23",
        "python-multipart>=0.0.6",
        "resend>=2.0.0",
        "anthropic>=0.52.0",
    )
    .add_local_python_source("badges")
    .add_local_python_source("database")
    .add_local_python_source("validate")
    .add_local_python_source("geolocate")
    .add_local_python_source("post")
    .add_local_python_source("chat")
    .add_local_python_source("notify")
    .add_local_python_source("tags")
    .add_local_python_source("utils")
    .add_local_python_source("web")
)

# Define secrets
# To set these up, run:
# modal secret create bluesky-credentials BLUESKY_HANDLE=<handle> BLUESKY_PASSWORD=<password>
# modal secret create neon-db DATABASE_URL=<connection-string>
# modal secret create twilio-credentials TWILIO_ACCOUNT_SID=<sid> TWILIO_AUTH_TOKEN=<token> TWILIO_PHONE_NUMBER=<number>
# modal secret create cloudflare-r2 CLOUDFLARE_ACCOUNT_ID=<id> R2_ACCESS_KEY_ID=<key> R2_SECRET_ACCESS_KEY=<secret> R2_BUCKET_NAME=<bucket> R2_PUBLIC_URL_BASE=<url>
# modal secret create resend-email RESEND_API_KEY=<key> ADMIN_EMAIL=<email>
# modal secret create cloudflare-pages-deploy CLOUDFLARE_PAGES_DEPLOY_HOOK_URL=<hook-url>
secrets = [
    modal.Secret.from_name("bluesky-credentials"),
    modal.Secret.from_name("neon-db"),
    modal.Secret.from_name("twilio-credentials"),
    modal.Secret.from_name("cloudflare-r2"),
    modal.Secret.from_name("resend-email"),
    modal.Secret.from_name("cloudflare-pages-deploy"),
]

# Create a persistent volume for images and TLC data
volume = modal.Volume.from_name("oceans-of-nyc", create_if_missing=True)
VOLUME_PATH = "/data"
IMAGES_PATH = f"{VOLUME_PATH}/images"
TLC_PATH = f"{VOLUME_PATH}/tlc"


def refresh_website():
    """
    Regenerate the site's data and trigger a rebuild of its static pages.

    Failures are logged, never raised, so callers carry on without it.
    """
    import os

    from web.generate_data import generate_web_data as gen_web_data

    try:
        print("🔄 Triggering web data generation...")
        result = gen_web_data(upload_to_r2=True)
        oceans = result["oceans"]
        if oceans["status"] == "success":
            print(f"✓ Web data updated: {oceans['sighted']}/{oceans['total']} vehicles")
        else:
            print(f"⚠️ Web data generation failed: {result}")
    except Exception as e:
        print(f"⚠️ Failed to generate web data: {e}")

    # Trigger Cloudflare Pages rebuild so static vehicle pages pick up new data
    deploy_hook_url = os.getenv("CLOUDFLARE_PAGES_DEPLOY_HOOK_URL")
    if deploy_hook_url:
        try:
            import requests as _requests

            resp = _requests.post(deploy_hook_url, timeout=10)
            if resp.ok:
                print("✓ Cloudflare Pages rebuild triggered")
            else:
                print(f"⚠️ Deploy hook returned {resp.status_code}")
        except Exception as e:
            print(f"⚠️ Failed to trigger Pages rebuild: {e}")


def run_post_submission_hooks(
    plate: str,
    contributor_id: int,
    contributor_name: str,
    borough: str | None,
    image_filename: str | None,
    sighting_id: int | None = None,
    notify: bool = True,
):
    """
    Run all post-submission hooks after a sighting is saved.

    This is called by both SMS and web submission paths to ensure
    consistent behavior across all submission interfaces.

    Handles:
    - Web data regeneration (vehicles.json, badges.json)
    - Announcing first sightings on Bluesky
    - Admin email notifications (for non-admin contributors)

    Args:
        plate: The validated license plate
        contributor_id: The contributor's database ID
        contributor_name: Display name for the contributor
        borough: NYC borough (or None if unknown)
        image_filename: The filename of the saved image (or None)
        sighting_id: The sighting's database ID (optional, for fetching details)
        notify: Send the per-sighting admin email (bulk uploads send one
            summary email instead)
    """
    import os

    from database import SightingsDatabase
    from utils.sighting_confirmation import get_confirmation_data

    db = SightingsDatabase()

    # Get VIN for confirmation data
    vin = None
    if sighting_id:
        # Get VIN from the sighting record
        sighting = db.get_sighting_by_id(sighting_id)
        vin = sighting.get("vin") if sighting else None

    if not vin:
        # Fall back to looking up VIN from plate
        vehicle = db.get_tlc_vehicle_by_plate(plate)
        vin = vehicle.get("vin") if vehicle else None

    # 1. Regenerate web data and rebuild the site
    refresh_website()

    # 2. Announce the Ocean on Bluesky if this was its first sighting
    try:
        process_sightings_queue.spawn()
        print("✓ New Ocean check spawned")
    except Exception as e:
        print(f"⚠️ Failed to spawn new Ocean check: {e}")

    # 3. Send admin notification for non-admin contributors
    if notify and contributor_id != 1:
        try:
            from notify import send_submission_notification

            contributor = db.get_contributor(contributor_id=contributor_id)
            display_name = contributor.get("preferred_name") or contributor_name

            # Get confirmation data (stats and badges)
            confirmation_data = get_confirmation_data(db, plate, contributor_id, vin, sighting_id)

            # Construct image URL
            image_url = None
            if image_filename:
                base_uri = os.getenv(
                    "SIGHTING_IMAGE_BASE_URI", "https://cdn.oceansofnyc.com/sightings/"
                )
                image_url = f"{base_uri}{image_filename}"

            # Send detailed notification
            send_submission_notification(
                contributor_name=display_name,
                plate=plate,
                borough=borough,
                vehicle_sighting_num=confirmation_data["vehicle_sighting_num"],
                total_sightings=confirmation_data["total_sightings"],
                contributor_sighting_num=confirmation_data["contributor_sighting_num"],
                contributor_vehicle_sighting_num=confirmation_data.get(
                    "contributor_vehicle_sighting_num"
                ),
                image_url=image_url,
                new_badges=confirmation_data.get("new_badges", []),
            )
            print(f"✓ Admin notification sent for {display_name}")
        except Exception as e:
            print(f"⚠️ Failed to send admin notification: {e}")


@app.function(
    image=image,
    secrets=secrets,
    volumes={VOLUME_PATH: volume},
)
def process_sighting_background(
    image_filename: str,
    plate: str,
    contributor_id: int,
    from_number: str,
    sighting_id: int | None = None,
):
    """
    Handle post-sighting background work after the TwiML response is sent.

    This function is spawned asynchronously to avoid blocking the Twilio webhook response.
    It handles:
    - Uploading the web-optimized image to R2
    - Regenerating vehicles.json
    - Announcing the Ocean on Bluesky if it's a first sighting
    - Sending admin notification for non-admin contributors

    Args:
        image_filename: The filename of the saved image
        plate: The validated license plate
        contributor_id: The contributor's database ID
        from_number: The contributor's phone number (for display name lookup)
        sighting_id: The sighting's database ID (optional, for fetching details)
    """
    import os

    from database import SightingsDatabase
    from utils.image_processor import ImageProcessor

    print(f"🔄 Processing background work for {plate}...")

    # 1. Upload web version to R2 (with retries)
    import time

    processor = ImageProcessor(volume_path=VOLUME_PATH)
    r2_uploaded = False
    max_r2_attempts = 3

    for attempt in range(1, max_r2_attempts + 1):
        try:
            web_path = processor.get_web_path(image_filename)
            original_path = processor.get_original_path(image_filename)

            if not os.path.exists(web_path):
                print(f"⚠ Web file not found, creating from original: {original_path}")
                if os.path.exists(original_path):
                    web_bytes, _ = processor.create_web_version(original_path)
                    processor.save_web_version_local(web_bytes, image_filename)
                    volume.commit()
                    print(f"✓ Created web version: {web_path}")
                else:
                    print(f"⚠️ Original file not found either: {original_path}")
                    break

            r2_url = processor.upload_web_version(image_filename)
            if r2_url:
                print(f"✓ Uploaded to R2: {r2_url}")
                r2_uploaded = True
                break
            print(f"⚠️ Web version upload returned None (attempt {attempt}/{max_r2_attempts})")
        except Exception as e:
            print(f"⚠️ R2 upload attempt {attempt}/{max_r2_attempts} failed: {e}")

        if attempt < max_r2_attempts:
            time.sleep(2**attempt)

    if not r2_uploaded:
        print(f"❌ R2 upload failed after {max_r2_attempts} attempts for {image_filename}")

    # 2. Get borough from sighting record if sighting_id provided
    borough = None
    if sighting_id:
        db = SightingsDatabase()
        sighting = db.get_sighting_by_id(sighting_id)
        if sighting:
            borough = sighting.get("borough")

    # 3. Run post-submission hooks (web data, Bluesky, notification)
    run_post_submission_hooks(
        plate=plate,
        contributor_id=contributor_id,
        contributor_name=from_number,
        borough=borough,
        image_filename=image_filename,
        sighting_id=sighting_id,
    )

    # Commit volume changes
    volume.commit()
    print(f"✅ Background processing complete for {plate}")


@app.function(
    image=image,
    secrets=[
        modal.Secret.from_name("neon-db"),
        modal.Secret.from_name("twilio-credentials"),
        modal.Secret.from_name("cloudflare-r2"),
        modal.Secret.from_name("anthropic-credentials"),
    ],
    volumes={VOLUME_PATH: volume},
)
def process_sms_message(
    from_number: str,
    body: str,
    num_media: int,
    media_urls: list[str],
    media_types: list[str],
    channel_type: str,
):
    """
    Process an incoming SMS/MMS message asynchronously.

    This function is spawned by the webhook to handle all processing
    in the background, allowing the webhook to return immediately.
    Responses are sent via Twilio API instead of webhook TwiML response.

    Args:
        from_number: Sender's phone number
        body: Text content of the message
        num_media: Number of media attachments
        media_urls: List of media URLs
        media_types: List of media content types
        channel_type: Channel type (sms, mms, etc.)
    """
    import os
    import re

    from notify.sms import send_sms

    print(f"🔄 Processing SMS from {from_number} asynchronously...")

    # Reload volume to see files committed by other containers (e.g., pending_ images
    # saved in a previous invocation that handled the same user's image upload).
    volume.reload()

    # Check if this number should use the LLM-based handler
    llm_phones = os.getenv("LLM_CHAT_PHONES", "").split(",")
    llm_phones = [p.strip() for p in llm_phones if p.strip()]

    if from_number in llm_phones:
        print(f"🤖 Using LLM handler for {from_number}")
        try:
            from chat.llm_handler import handle_incoming_sms_llm

            response_text = handle_incoming_sms_llm(
                from_number=from_number,
                body=body,
                num_media=num_media,
                media_urls=media_urls,
                media_types=media_types,
                volume_path=VOLUME_PATH,
                channel_type=channel_type,
            )
            if response_text:
                print(f"📤 Sending LLM response to {from_number}")
                send_sms(from_number, response_text)
            volume.commit()
            print(f"✅ LLM SMS processing complete for {from_number}")
            return
        except Exception as e:
            print(f"❌ LLM handler error: {e}")
            import traceback

            traceback.print_exc()
            with contextlib.suppress(Exception):
                send_sms(from_number, "Sorry, something went wrong. Please try again.")
            return

    try:
        from chat.webhook import handle_incoming_sms

        # Process the message using existing state machine logic
        twiml_response = handle_incoming_sms(
            from_number=from_number,
            body=body,
            num_media=num_media,
            media_urls=media_urls,
            media_types=media_types,
            volume_path=VOLUME_PATH,
            channel_type=channel_type,
        )

        # Extract message text from TwiML response
        # TwiML format: <Response><Message>text</Message></Response>
        match = re.search(r"<Message>(.*?)</Message>", twiml_response, re.DOTALL)
        if match:
            message_text = match.group(1)
            # Unescape XML entities
            message_text = (
                message_text.replace("&amp;", "&")
                .replace("&lt;", "<")
                .replace("&gt;", ">")
                .replace("&quot;", '"')
                .replace("&apos;", "'")
            )

            # Send response via Twilio API
            print(f"📤 Sending response via Twilio API to {from_number}")
            send_sms(from_number, message_text)
        else:
            print("⚠️ No message found in TwiML response")

        # Commit volume changes
        volume.commit()
        print(f"✅ Async SMS processing complete for {from_number}")

    except Exception as e:
        print(f"❌ Error processing SMS: {e}")
        import traceback

        traceback.print_exc()

        # Try to send error message to user
        with contextlib.suppress(Exception):
            send_sms(from_number, "Sorry, something went wrong. Please try again.")


@app.function(
    image=image,
    secrets=secrets,
    volumes={VOLUME_PATH: volume},
)
def process_sightings_queue(dry_run: bool = False):
    """
    Announce newly found Oceans on Bluesky, one post each, oldest first.

    Only a vehicle's first sighting gets a post; repeats are summed up in the
    daily recap. Spawned after every confirmed sighting, and by the scheduled
    posts as a backup for any announcement that failed.

    Args:
        dry_run: If True, only print the posts
    """
    import os
    import time
    from datetime import datetime

    from database import SightingsDatabase
    from post.bluesky import BlueskyClient
    from post.compose import compose_first_sighting
    from utils.image_processor import ImageProcessor

    print(f"🔍 Checking for new Oceans at {datetime.now()} (dry_run={dry_run})")

    db = SightingsDatabase()
    finds = db.get_unposted_first_sightings()
    if not finds:
        print("✓ No new Oceans to announce")
        return {"posted": 0, "message": "No new Oceans to announce"}

    volume.reload()  # Ensure we see the latest committed files from other containers
    processor = ImageProcessor(volume_path=VOLUME_PATH)
    client = None
    posted = 0

    for i, find in enumerate(finds):
        sighting_id = find["sighting_id"]
        # Leave out finds still to be announced, so each post counts down by one
        progress = db.get_ocean_progress()
        progress["found"] -= len(finds) - 1 - i
        post = compose_first_sighting(find, progress)
        print(f"\n{post.text}\n")
        if dry_run:
            continue

        # Overlapping workers can read the same find. The claim is atomic, so only
        # one of them posts it (see the posting_claimed_at migration).
        if not db.claim_sightings_for_posting([sighting_id]):
            print(f"🔒 Another worker already claimed sighting {sighting_id}; skipping")
            continue

        try:
            # The photo may not be committed to the volume yet; wait up to ~30 seconds.
            image_path = None
            if find["image_filename"]:
                image_path = processor.get_original_path(find["image_filename"])
                for _ in range(6):
                    if os.path.exists(image_path):
                        break
                    print(f"⏳ Waiting for image {find['image_filename']}")
                    time.sleep(5)
                    volume.reload()
                if not os.path.exists(image_path):
                    print(f"⚠️ Posting without missing image {find['image_filename']}")
                    image_path = None

            alt = f"Fisker Ocean with plate {find['license_plate']}"
            if find["preferred_name"]:
                alt += f" by {find['preferred_name']}"
            if find["borough"]:
                alt += f" in {find['borough']}"

            client = client or BlueskyClient()
            response = client.publish(post, image_path=image_path, image_alt=alt)
        except Exception as e:
            print(f"❌ Error announcing sighting {sighting_id}: {e}")
            import traceback

            traceback.print_exc()
            db.release_sighting_claims([sighting_id])
            return {"posted": posted, "error": str(e)}

        db.mark_as_posted(sighting_id, response.uri)
        posted += 1
        print(f"✓ Announced {find['license_plate']}: {response.uri}")

    return {"posted": posted, "message": f"Announced {posted} new Ocean(s)"}


# More registry changes than this in one day means a broken TLC export (e.g. a
# truncated download), not that many Oceans really coming or going.
MAX_DAILY_TLC_CHANGES = 100


@app.function(
    image=image,
    secrets=secrets,
    # One schedule for both posts, because Modal's Starter plan caps an account's
    # crons. The TLC import runs at 7 AM UTC, well before noon in New York.
    schedule=modal.Cron("0 9,12 * * *", timezone="America/New_York"),
)
def post_daily_update(kind: str | None = None, dry_run: bool = False):
    """
    Post the scheduled daily posts: yesterday's recap at 9 AM ET, and the TLC
    registry changes at noon ET. A day with nothing to report gets no post.

    Args:
        kind: "recap" or "tlc". Defaults to whichever the time of day calls for.
        dry_run: If True, only print the post
    """
    from datetime import datetime, timedelta
    from zoneinfo import ZoneInfo

    from database import SightingsDatabase
    from post.bluesky import BlueskyClient
    from post.compose import compose_daily_recap, compose_tlc_update

    now = datetime.now(ZoneInfo("America/New_York"))
    kind = kind or ("recap" if now.hour < 12 else "tlc")
    if kind not in ("recap", "tlc"):
        raise ValueError(f"Unknown daily post: {kind}")

    # Backup for any new Ocean whose announcement failed
    if not dry_run:
        process_sightings_queue.spawn()

    db = SightingsDatabase()
    if kind == "recap":
        post_date = now.date() - timedelta(days=1)
        contributors = db.get_daily_recap(post_date)
        if not contributors:
            print(f"✓ No sightings on {post_date}; nothing to recap")
            return {"posted": False, "message": "No sightings"}
        progress = db.get_ocean_progress(as_of=post_date)
        thread = compose_daily_recap(post_date, contributors, progress)
    else:
        post_date = now.date()
        changes = db.get_tlc_changes()
        if not changes or changes["snapshot_date"] != post_date:
            print(f"⚠️ No TLC snapshot for {post_date}; skipping")
            return {"posted": False, "message": "No TLC snapshot today"}
        added, retired = changes["added"], changes["retired"]
        if not added and not retired:
            print("✓ No Oceans added or retired today")
            return {"posted": False, "message": "No TLC changes"}
        if max(len(added), len(retired)) > MAX_DAILY_TLC_CHANGES:
            print(f"⚠️ {len(added)} added, {len(retired)} retired: bad TLC export? Skipping")
            return {"posted": False, "message": "Implausible TLC changes"}
        thread = [compose_tlc_update(added, retired, db.get_ocean_progress())]

    for post in thread:
        print(f"\n{post.text}\n")
    if dry_run:
        return {"posted": False, "message": "Dry run"}

    if not db.claim_daily_post(kind, post_date):
        print(f"🔒 The {kind} post for {post_date} already went out")
        return {"posted": False, "message": "Already posted"}

    try:
        published = BlueskyClient().publish_thread(thread)
    except Exception:
        db.finish_daily_post(kind, post_date, None)
        raise

    # Once the first post is out, the day counts as posted even if a reply failed
    uri = published[0].uri
    db.finish_daily_post(kind, post_date, uri)
    print(f"✓ Posted {kind} for {post_date} ({len(published)} of {len(thread)} posts): {uri}")
    return {"posted": True, "uri": uri, "posts": len(published)}


@app.function(
    image=image,
    secrets=[
        modal.Secret.from_name("neon-db"),
        modal.Secret.from_name("cloudflare-r2"),
        modal.Secret.from_name("resend-email"),
        modal.Secret.from_name("anthropic-credentials"),
    ],
    volumes={VOLUME_PATH: volume},
)
@modal.asgi_app()
def web_submission_webhook():
    """
    Web submission endpoint for sighting submissions from the static website.

    Configure CORS to allow requests from oceansofnyc.com.

    POST /submit - Submit a new sighting
    - Form data: image (file), license_plate (str), borough (str), contributor_name (str),
      email (optional), defer_hooks (optional bool, used by bulk upload)
    - Returns JSON with success/error status

    POST /extract - Suggest a plate and borough for one photo (bulk upload)
    - Form data: image (downscaled JPEG), exif_head (first bytes of the original)
    - Stores nothing; returns plate suggestions, borough and capture time

    POST /submit-batch-complete - Run post-submission hooks once for a bulk upload
    - JSON body: {sighting_ids: [int], contributor_name: str}
    """
    from datetime import datetime

    from fastapi import FastAPI, Form, Request, UploadFile
    from fastapi.middleware.cors import CORSMiddleware
    from fastapi.responses import JSONResponse

    from chat.extractors import extract_plate_candidates
    from database import SightingsDatabase
    from tags.service import client_ip, hash_ip
    from utils.image_processor import ImageProcessor
    from utils.r2_storage import R2Storage
    from utils.web_upload import (
        EXIF_HEAD_BYTES,
        MAX_EXTRACT_IMAGE_BYTES,
        KnownPlatesCache,
        UsageLimiter,
        read_photo_metadata,
    )
    from validate.tlc import TLCDatabase, validate_plate_candidates

    web_app = FastAPI()

    known_plates = KnownPlatesCache(lambda: TLCDatabase().get_all_plates())
    extract_limiter = UsageLimiter(
        modal.Dict.from_name("oceans-of-nyc-extract-usage", create_if_missing=True)
    )
    # Upper bound on how many sightings one bulk upload can finalize at once
    max_batch_size = 200

    # Add CORS middleware to allow requests from the static site
    web_app.add_middleware(
        CORSMiddleware,
        allow_origins=[
            "https://oceansofnyc.com",
            "https://www.oceansofnyc.com",
            "http://localhost:4321",  # Astro dev server
            "http://localhost:8000",  # For local testing
        ],
        allow_credentials=True,
        allow_methods=["POST", "GET", "OPTIONS"],
        allow_headers=["*"],
    )

    @web_app.post("/submit")
    async def submit_sighting(
        image: UploadFile,
        license_plate: str = Form(...),
        borough: str = Form(...),
        contributor_name: str = Form(...),
        email: str = Form(None),
        defer_hooks: bool = Form(False),
    ):
        """Handle web submission of a new sighting.

        Bulk uploads pass defer_hooks=true for each photo, then call
        /submit-batch-complete once so web data, the Pages rebuild and the
        admin email happen once per batch rather than once per photo.
        """
        try:
            # Validate required fields
            if not contributor_name.strip():
                return JSONResponse(
                    status_code=400,
                    content={
                        "success": False,
                        "error": "validation_error",
                        "message": "Name is required",
                    },
                )

            # Validate the license plate. Shorthand like "123456" is expanded to
            # T123456C, but the TLC database is what decides validity, so plates
            # that don't follow that pattern are looked up as submitted.
            submitted_plate = license_plate.strip().upper()
            candidates = extract_plate_candidates(submitted_plate) or [submitted_plate]

            plate, vehicle_info = validate_plate_candidates(candidates)
            if not plate:
                return JSONResponse(
                    status_code=400,
                    content={
                        "success": False,
                        "error": "invalid_plate",
                        "message": (
                            f"License plate {candidates[0] or submitted_plate} "
                            "not found in TLC database"
                        ),
                    },
                )

            # Extract VIN from vehicle info
            vin = vehicle_info.get("vin") if vehicle_info else None

            # Validate borough
            valid_boroughs = [
                "Manhattan",
                "Brooklyn",
                "Queens",
                "Bronx",
                "Staten Island",
                "Outside NYC",
            ]
            if borough not in valid_boroughs:
                return JSONResponse(
                    status_code=400,
                    content={
                        "success": False,
                        "error": "validation_error",
                        "message": f"Invalid borough. Must be one of: {', '.join(valid_boroughs)}",
                    },
                )

            # Read image data
            image_bytes = await image.read()
            if len(image_bytes) == 0:
                return JSONResponse(
                    status_code=400,
                    content={
                        "success": False,
                        "error": "validation_error",
                        "message": "Image file is empty",
                    },
                )

            # Read capture time and location from EXIF
            metadata = read_photo_metadata(image_bytes)
            image_timestamp = metadata.image_timestamp

            # Initialize database
            db = SightingsDatabase()

            # The same photo of the same plate is a resubmission, not a new
            # sighting. Only EXIF timestamps identify a photo; the fallback
            # below is just the submission time.
            if image_timestamp is not None:
                existing_id = db.find_sighting_id(plate, image_timestamp)
                if existing_id is not None:
                    return JSONResponse(
                        status_code=409,
                        content={
                            "success": False,
                            "error": "duplicate",
                            "message": f"This photo of {plate} has already been submitted.",
                            "sighting_id": existing_id,
                        },
                    )
            else:
                image_timestamp = datetime.now()

            # Process image: save original, create web version, upload to R2
            processor = ImageProcessor(volume_path=VOLUME_PATH)

            # Generate unified filename using new convention: {plate}_{timestamp}.jpg
            image_filename = processor.generate_filename(plate, image_timestamp)

            # Save original image to volume
            original_path = processor.save_original(image_bytes, image_filename)
            print(f"💾 Saved original: {original_path}")

            # Create web-optimized version
            web_bytes, _ = processor.create_web_version_from_bytes(image_bytes)

            # Save web version locally
            processor.save_web_version_local(web_bytes, image_filename)

            # Upload web version to R2 (using same filename, no web_ prefix)
            r2_key = f"sightings/{image_filename}"
            r2 = R2Storage()
            web_url = r2.upload_bytes(web_bytes, r2_key, content_type="image/jpeg")
            print(f"🌐 Web URL: {web_url}")

            # Get or create contributor
            # Always compute unique_name from the display name
            web_identifier = contributor_name.strip().lower().replace(" ", "_")

            # Priority: email (if provided) > name-based identifier
            if email and email.strip():
                # Use email as primary identifier - provides stable identity across submissions
                contributor_id = db.get_or_create_contributor(
                    email=email.strip(), unique_name=web_identifier
                )
            else:
                # Fallback to name-based identifier for anonymous submissions
                contributor_id = db.get_or_create_contributor(unique_name=web_identifier)

            # Update the contributor's preferred name and unique_name if not yet set
            conn = db._get_connection()
            cursor = conn.cursor()
            cursor.execute(
                "UPDATE contributors SET preferred_name = %s WHERE id = %s AND preferred_name IS NULL",
                (contributor_name.strip(), contributor_id),
            )
            cursor.execute(
                "UPDATE contributors SET unique_name = %s WHERE id = %s AND unique_name IS NULL",
                (web_identifier, contributor_id),
            )
            conn.commit()
            conn.close()

            # Create sighting record
            result = db.add_sighting(
                license_plate=plate,
                timestamp=image_timestamp,
                latitude=metadata.latitude,
                longitude=metadata.longitude,
                contributor_id=contributor_id,
                image_filename=image_filename,
                borough=borough,
                image_timestamp=image_timestamp,
                vin=vin,
            )

            if result is None:
                return JSONResponse(
                    status_code=500,
                    content={
                        "success": False,
                        "error": "database_error",
                        "message": "Failed to save sighting",
                    },
                )

            sighting_id = result["id"]

            # Evaluate badges BEFORE running hooks, so web data generation
            # and Bluesky posts include the newly earned badges
            from utils.sighting_confirmation import get_confirmation_data

            conf = get_confirmation_data(db, plate, contributor_id, vin, sighting_id)

            # Run post-submission hooks (web data, Bluesky, notification)
            if not defer_hooks:
                run_post_submission_hooks(
                    plate=plate,
                    contributor_id=contributor_id,
                    contributor_name=contributor_name.strip(),
                    borough=borough,
                    image_filename=image_filename,
                    sighting_id=sighting_id,
                )

            # Commit volume changes
            volume.commit()

            if conf["ocean_points"] is not None:
                message = (
                    f"Ocean #{conf['global_unique_sighting_index']} discovered! "
                    f"Vehicle {plate} recorded. Earned {conf['ocean_points']:.1f} ◎p!"
                )
            else:
                message = f"Sighting submitted successfully! Vehicle {plate} recorded."

            return JSONResponse(
                content={
                    "success": True,
                    "message": message,
                    "sighting_id": sighting_id,
                    "contributor_id": contributor_id,
                    "stats": {
                        "vehicle_sighting_num": conf["vehicle_sighting_num"],
                        "total_sightings": conf["total_sightings"],
                        "contributor_sighting_num": conf["contributor_sighting_num"],
                        "contributor_vehicle_sighting_num": conf[
                            "contributor_vehicle_sighting_num"
                        ],
                    },
                    "new_badges": conf["new_badges"],
                    "ocean_points": conf["ocean_points"],
                    "global_unique_sighting_index": conf["global_unique_sighting_index"],
                }
            )

        except Exception as e:
            print(f"Error processing web submission: {e}")
            import traceback

            traceback.print_exc()
            return JSONResponse(
                status_code=500,
                content={
                    "success": False,
                    "error": "server_error",
                    "message": "An error occurred processing your submission. Please try again.",
                },
            )

    @web_app.post("/extract")
    def extract_photo_details(
        request: Request,
        image: UploadFile,
        exif_head: UploadFile | None = None,
    ):
        """Suggest a plate and borough for one bulk-upload photo. Stores nothing.

        A plain (sync) handler so FastAPI runs the slow Claude call in a
        worker thread instead of blocking the event loop.
        """
        from utils.plate_ocr import extract_plate_from_image

        client_key = hash_ip(
            client_ip(request.headers, request.client.host if request.client else None)
        )
        if not extract_limiter.allow(client_key or "unknown"):
            return JSONResponse(
                status_code=429,
                content={
                    "success": False,
                    "error": "rate_limited",
                    "message": "Too many photos for now. You can still enter plates by hand.",
                },
            )

        image_bytes = image.file.read(MAX_EXTRACT_IMAGE_BYTES + 1)
        if not image_bytes or len(image_bytes) > MAX_EXTRACT_IMAGE_BYTES:
            return JSONResponse(
                status_code=413,
                content={"success": False, "error": "bad_image", "message": "Image too large"},
            )
        head_bytes = exif_head.file.read(EXIF_HEAD_BYTES) if exif_head else image_bytes

        metadata = read_photo_metadata(head_bytes)

        try:
            reading = extract_plate_from_image(image_bytes, known_plates.get())
        except Exception as e:
            # The contributor can still type the plate; don't fail the photo.
            print(f"Plate extraction failed: {e}")
            reading = None

        print(
            f"🔎 Extract: raw={reading.raw if reading else None} "
            f"best={reading.best if reading else None} borough={metadata.borough}"
        )

        return JSONResponse(
            content={
                "success": True,
                "raw_reading": reading.raw if reading else None,
                "suggestions": [
                    {"plate": match.plate, "distance": match.distance}
                    for match in (reading.suggestions if reading else [])
                ],
                "borough": metadata.borough,
                "has_gps": metadata.latitude is not None,
                "image_timestamp": (
                    metadata.image_timestamp.isoformat() if metadata.image_timestamp else None
                ),
            }
        )

    @web_app.post("/submit-batch-complete")
    async def submit_batch_complete(request: Request):
        """Run post-submission hooks once for a bulk upload's sightings."""
        try:
            body = await request.json()
            sighting_ids = [int(i) for i in body.get("sighting_ids", [])]
            contributor_name = str(body.get("contributor_name", "")).strip()
        except Exception:
            return JSONResponse(
                status_code=400, content={"success": False, "error": "invalid_request"}
            )

        if not sighting_ids or len(sighting_ids) > max_batch_size:
            return JSONResponse(
                status_code=400, content={"success": False, "error": "invalid_request"}
            )

        try:
            db = SightingsDatabase()
            sightings = [db.get_sighting_by_id(sighting_id) for sighting_id in sighting_ids]
            contributor_ids = {s["contributor_id"] for s in sightings if s}
            if None in sightings or len(contributor_ids) != 1:
                return JSONResponse(
                    status_code=400, content={"success": False, "error": "invalid_sightings"}
                )
            contributor_id = contributor_ids.pop()

            last = sightings[-1]
            run_post_submission_hooks(
                plate=last["license_plate"],
                contributor_id=contributor_id,
                contributor_name=contributor_name,
                borough=last["borough"],
                image_filename=last["image_filename"],
                sighting_id=last["id"],
                notify=False,
            )

            if contributor_id != 1:
                import os

                from notify import send_batch_submission_notification

                base_uri = os.getenv(
                    "SIGHTING_IMAGE_BASE_URI", "https://cdn.oceansofnyc.com/sightings/"
                )
                contributor = db.get_contributor(contributor_id=contributor_id)
                send_batch_submission_notification(
                    contributor_name=(contributor or {}).get("preferred_name") or contributor_name,
                    sightings=[
                        {
                            "plate": s["license_plate"],
                            "borough": s["borough"],
                            "image_url": (
                                f"{base_uri}{s['image_filename']}" if s["image_filename"] else None
                            ),
                        }
                        for s in sightings
                    ],
                )

            return JSONResponse(content={"success": True, "count": len(sightings)})
        except Exception as e:
            print(f"Error completing bulk upload: {e}")
            import traceback

            traceback.print_exc()
            return JSONResponse(
                status_code=500, content={"success": False, "error": "server_error"}
            )

    @web_app.get("/")
    async def health_check():
        return {"status": "ok", "service": "oceans-of-nyc-web-submission"}

    return web_app


# ==================== Photo Tagging ====================


@app.function(
    image=image,
    secrets=[
        # TAG_IP_SALT (used to hash request IPs) is read from the environment and
        # falls back to a constant if unset. To use a real secret salt, add it to
        # the existing neon-db secret:
        #   modal secret create neon-db DATABASE_URL=<url> TAG_IP_SALT=<random> --force
        modal.Secret.from_name("neon-db"),
        modal.Secret.from_name("cloudflare-r2"),
    ],
)
@modal.asgi_app()
def web_tag_webhook():
    """
    Photo tagging endpoint for anonymous nominations from the static website.

    Visitors tag a sighting's photo with attributes ("rare color: coffee",
    "great photography", "report"). The browser fires and forgets — it never
    waits on this response — so the handler stays cheap and always answers with
    a JSON body rather than surfacing errors to the UI.

    POST /tag - Record one nomination
    - JSON body: {sighting_id: int, tag: str, fingerprint: str}
    - Returns 200 with {"success": true, "recorded": bool}; "recorded" is false
      when the nomination was a duplicate from the same visitor.
    """
    from fastapi import FastAPI, Request
    from fastapi.middleware.cors import CORSMiddleware
    from fastapi.responses import JSONResponse

    from database import SightingsDatabase
    from tags import process_tag_request

    web_app = FastAPI()

    web_app.add_middleware(
        CORSMiddleware,
        allow_origins=[
            "https://oceansofnyc.com",
            "https://www.oceansofnyc.com",
            "http://localhost:4321",  # Astro dev server
            "http://localhost:8000",  # For local testing
        ],
        allow_credentials=False,
        allow_methods=["POST", "GET", "OPTIONS"],
        allow_headers=["*"],
    )

    @web_app.post("/tag")
    async def record_tag(request: Request):
        """Record a single anonymous tag nomination on a sighting photo."""
        try:
            body = await request.json()
        except Exception:
            return JSONResponse(
                status_code=400,
                content={"success": False, "error": "invalid_json"},
            )

        try:
            status_code, payload = process_tag_request(
                db=SightingsDatabase(),
                body=body,
                headers=request.headers,
                client_host=request.client.host if request.client else None,
            )
        except Exception as e:
            print(f"Error recording tag: {e}")
            import traceback

            traceback.print_exc()
            return JSONResponse(
                status_code=500,
                content={"success": False, "error": "server_error"},
            )

        if payload.get("recorded"):
            print(f"🏷️  Tagged sighting {body.get('sighting_id')} as '{body.get('tag')}'")
            # Publish the updated counts without blocking the response. The
            # regeneration itself is guarded by an advisory lock, so a burst of
            # tags results in one refresh rather than one per click.
            refresh_tag_data.spawn()

        return JSONResponse(status_code=status_code, content=payload)

    @web_app.get("/")
    async def health_check():
        return {"status": "ok", "service": "oceans-of-nyc-web-tag"}

    return web_app


# Arbitrary, fixed key identifying the global "tags.json regeneration" lock.
TAG_REFRESH_LOCK_KEY = 918273646


@app.function(
    image=image,
    secrets=[
        modal.Secret.from_name("neon-db"),
        modal.Secret.from_name("cloudflare-r2"),
    ],
    schedule=modal.Period(minutes=15),
)
def refresh_tag_data(force: bool = False):
    """
    Regenerate tags.json and upload it to R2.

    Spawned by the tagging endpoint after each new nomination and run on a
    15-minute schedule as a backstop, so a nomination that lands while a refresh
    is already in flight still shows up shortly after.

    A Postgres advisory lock collapses concurrent spawns into a single refresh:
    whoever holds the lock is already about to publish the newest counts, so the
    others can return immediately instead of racing to upload the same file.
    """
    import os

    import psycopg2

    from web.generate_data import generate_web_tags_data

    conn = psycopg2.connect(os.environ["DATABASE_URL"])
    conn.autocommit = True
    cursor = conn.cursor()
    cursor.execute("SELECT pg_try_advisory_lock(%s)", (TAG_REFRESH_LOCK_KEY,))
    acquired = cursor.fetchone()[0]
    if not acquired and not force:
        conn.close()
        print("↩️  Tag refresh already in progress, skipping")
        return {"status": "skipped", "reason": "refresh_in_progress"}

    try:
        return generate_web_tags_data(upload_to_r2=True)
    finally:
        if acquired:
            cursor.execute("SELECT pg_advisory_unlock(%s)", (TAG_REFRESH_LOCK_KEY,))
        conn.close()


@app.function(
    image=image,
    volumes={VOLUME_PATH: volume},
)
def upload_image(filename: str, image_data: bytes):
    """
    Upload an image to the Modal volume.

    Args:
        filename: Name for the image file
        image_data: Raw image bytes
    """
    import os

    os.makedirs(IMAGES_PATH, exist_ok=True)

    file_path = f"{IMAGES_PATH}/{filename}"
    with open(file_path, "wb") as f:
        f.write(image_data)

    volume.commit()

    size = len(image_data) / 1024
    print(f"✓ Uploaded {filename} ({size:.1f} KB)")

    return {"filename": filename, "size_kb": size, "path": file_path}


@app.function(
    image=image,
    volumes={VOLUME_PATH: volume},
    secrets=[
        modal.Secret.from_name("cloudflare-r2"),
    ],
    timeout=300,
)
def process_uploaded_image(image_filename: str):
    """
    Process an image that has already been uploaded to the Modal volume.

    Creates the web-optimized version and uploads it to R2.
    Used by `just reprocess-image` after uploading the original via `modal volume put`.
    """
    import os

    from utils.image_processor import ImageProcessor

    processor = ImageProcessor(volume_path=VOLUME_PATH)
    original_path = processor.get_original_path(image_filename)

    if not os.path.exists(original_path):
        print(f"❌ Original not found: {original_path}")
        return {"success": False, "error": "Original not found in volume"}

    print(f"✓ Found original: {original_path} ({os.path.getsize(original_path)} bytes)")

    # Create web version
    web_bytes, _ = processor.create_web_version(original_path)
    processor.save_web_version_local(web_bytes, image_filename)
    print(f"✓ Created web version ({len(web_bytes)} bytes)")

    # Upload to R2
    r2_url = processor.upload_web_version(image_filename)
    if r2_url:
        print(f"✓ Uploaded to R2: {r2_url}")
    else:
        print("❌ R2 upload failed")

    volume.commit()
    print(f"✅ Processing complete for {image_filename}")
    return {"success": True, "filename": image_filename, "r2_url": r2_url}


# ==================== Twilio SMS/MMS Webhook ====================


@app.function(
    image=image,
    secrets=[
        modal.Secret.from_name("neon-db"),
        modal.Secret.from_name("twilio-credentials"),
        modal.Secret.from_name("cloudflare-r2"),
    ],
    volumes={VOLUME_PATH: volume},
)
@modal.asgi_app()
def chat_sms_webhook():
    """
    Twilio SMS/MMS webhook endpoint.

    Configure this URL in your Twilio phone number settings:
    https://wallabout--oceans-of-nyc-chat-sms-webhook.modal.run

    This webhook immediately returns an empty TwiML response and spawns
    async processing to avoid Twilio's 15-second timeout. Responses are
    sent via Twilio API instead of webhook response.

    Twilio sends POST requests with form-encoded data including:
    - From: Sender phone number
    - Body: Message text
    - NumMedia: Number of media attachments
    - MediaUrl0, MediaUrl1, etc.: URLs to media files
    - MediaContentType0, etc.: MIME types of media
    """
    from fastapi import FastAPI, Request
    from fastapi.responses import Response

    from chat.webhook import parse_twilio_request

    web_app = FastAPI()

    @web_app.post("/")
    async def handle_sms(request: Request):
        print("📨 Received webhook request")

        # Get the raw body from the request
        body = await request.body()

        data = parse_twilio_request(body)

        # Extract message details
        from_number = data.get("From", "unknown")
        message_body = data.get("Body", "")
        num_media = int(data.get("NumMedia", 0))

        # Determine channel type (SMS, MMS, RCS, etc.)
        channel_type = data.get("MessagingServiceChannelType", "sms").lower()

        # Collect media URLs and types
        media_urls = []
        media_types = []
        for i in range(num_media):
            url = data.get(f"MediaUrl{i}")
            mtype = data.get(f"MediaContentType{i}")
            if url:
                media_urls.append(url)
                media_types.append(mtype or "unknown")

        print(
            f"📱 Incoming from {from_number}: {message_body[:50] if message_body else '(no text)'}"
        )
        print(f"   Media: {num_media}, Channel: {channel_type}")

        # Spawn async processing - response will be sent via Twilio API
        process_sms_message.spawn(
            from_number=from_number,
            body=message_body,
            num_media=num_media,
            media_urls=media_urls,
            media_types=media_types,
            channel_type=channel_type,
        )

        print("✓ Spawned async processing, returning empty TwiML")

        # Return empty TwiML immediately to avoid timeout
        empty_twiml = '<?xml version="1.0" encoding="UTF-8"?><Response></Response>'
        return Response(
            content=empty_twiml,
            media_type="application/xml",
        )

    @web_app.get("/")
    async def health_check():
        return {"status": "ok", "service": "fisker-ocean-sms-webhook"}

    return web_app


# ==================== TLC Data Updates ====================


@app.function(
    image=image,
    secrets=secrets,
    volumes={VOLUME_PATH: volume},
    timeout=3600,
    schedule=modal.Cron("0 7 * * *"),  # Run daily at 3 AM ET (7 AM UTC)
)
def update_tlc_vehicles():
    """
    Download latest TLC vehicle data from NYC Open Data and update the database.
    Stores versioned CSVs in Modal volume and filters to Fisker vehicles only.

    Runs automatically every day at 3 AM ET.
    Can also be triggered manually via: modal run modal_app.py --command=update-tlc
    """
    import os
    from datetime import datetime

    from validate.tlc import TLCDatabase

    print(f"🚀 Starting TLC data update at {datetime.now()}")
    print(f"{'=' * 60}")

    # Ensure TLC directory exists
    os.makedirs(TLC_PATH, exist_ok=True)

    try:
        # Initialize TLC database
        tlc_db = TLCDatabase()

        # Download, import, and filter
        result = tlc_db.update_from_nyc_open_data(output_dir=TLC_PATH)

        # Commit volume changes to persist CSVs
        volume.commit()

        print(f"\n{'=' * 60}")
        print("✓ TLC data update complete!")
        print(f"  CSV: {result['csv_path']}")
        print(f"  Active Fisker vehicles: {result['active_count']:,}")
        print(f"  Cumulative unique Fisker vehicles: {result['global_count']:,}")
        print(f"  Timestamp: {result['timestamp']}")
        print(f"{'=' * 60}")

        # Gives newly added Oceans a page before the noon TLC post links to them
        refresh_website()

        return result

    except Exception as e:
        print(f"❌ Error updating TLC data: {e}")
        import traceback

        traceback.print_exc()
        return {"error": str(e), "timestamp": datetime.now().isoformat()}


@app.function(image=image, secrets=secrets)
def generate_web_data():
    """
    Generate all web data (oceans.json, daily_sightings.json, tags.json) and upload to R2.

    This function queries the database for all TLC vehicles, sightings, badges and
    photo tags, then generates JSON files and uploads them to R2 for the static
    website.

    Can be triggered manually via: modal run modal_app.py --command=generate-web-data
    """
    from web.generate_data import generate_web_data as gen_web_data

    print("🔄 Generating web data...")
    result = gen_web_data(upload_to_r2=True)

    oceans = result["oceans"]
    daily = result["daily_sightings"]
    tags = result["tags"]
    if all(part["status"] == "success" for part in (oceans, daily, tags)):
        print("✓ Web data generated and uploaded successfully")
        print(f"  Sightings: {oceans['sighted']}/{oceans['total']} vehicles")
        print(f"  Daily sightings: {daily['days']} days")
        print(f"  Tagged photos: {tags['tagged_sightings']}")
    else:
        print(f"❌ Failed to generate web data: {result}")

    return result


@app.function(
    image=image,
    secrets=[
        modal.Secret.from_name("neon-db"),
        modal.Secret.from_name("twilio-credentials"),
        modal.Secret.from_name("cloudflare-r2"),
    ],
    timeout=1800,
    schedule=modal.Cron("30 7 * * *"),  # Daily at 3:30 AM ET, after the UTC day closes
)
def sync_twilio_usage(backfill: bool = False):
    """
    Pull daily Twilio usage by category into twilio_daily_usage, then republish
    twilio_cost.json for the unlisted /admin-stats page (Twilio $ per submission).

    Runs daily over the last 35 days (Twilio revises recent days). Backfill
    everything since the Twilio account was created via:
        modal run modal_app.py::sync_twilio_usage --backfill
    """
    from utils.twilio_usage import sync_twilio_usage as sync_usage
    from web.generate_data import generate_web_twilio_cost_data

    print(f"🔄 Syncing Twilio usage ({'full backfill' if backfill else 'recent days'})...")
    usage = sync_usage(backfill=backfill)
    print(f"✓ Stored {usage['rows']} usage rows for {usage['start']}..{usage['end']}")

    published = generate_web_twilio_cost_data(upload_to_r2=True)
    return {"usage": usage, "published": published}


class CleanupStats(TypedDict):
    """Statistics for R2 cleanup operation."""

    total_sightings: int
    already_in_r2: int
    missing_from_r2: int
    uploaded_successfully: int
    upload_failed: int
    web_file_missing: int
    errors: list[str]


class BadgeBackfillStats(TypedDict):
    """Statistics for badge backfill operation."""

    total_contributors: int
    contributors_with_new_badges: int
    total_badges_awarded: int
    errors: list[str]


class PlateOCREvalResult(TypedDict):
    """Results from a plate OCR accuracy evaluation run."""

    model: str
    sample_size: int
    evaluated: int
    raw_exact: int
    top1: int
    top3: int
    wrong: int
    no_suggestion: int
    skipped: int
    top1_rate: float
    top3_rate: float
    avg_input_tokens: float
    avg_output_tokens: float
    est_cost_per_image: float | None


@app.function(
    image=image,
    volumes={VOLUME_PATH: volume},
    secrets=[
        modal.Secret.from_name("neon-db"),
        modal.Secret.from_name("anthropic-credentials"),
    ],
    timeout=3600,
)
def eval_plate_ocr(
    sample_size: int = 50, seed: int | None = None, model: str | None = None
) -> PlateOCREvalResult:
    """
    Evaluate plate OCR against labeled sightings.

    Randomly samples sightings_export rows that have both image_filename and
    license_plate set, reads each original image from the Modal volume, runs
    extract_plate_from_image, and compares its suggestions to the known plate.

    The number that matters for a review UI is top-3: how often the right
    plate is among the suggestions a contributor can tap.

    Args:
        sample_size: Number of sightings to evaluate (default: 50)
        seed: Random seed for reproducibility (default: random)
        model: Vision model to use (default: utils.plate_ocr.DEFAULT_MODEL)

    Returns:
        PlateOCREvalResult with hit rates and token usage
    """
    import os
    import random

    import anthropic
    import psycopg2

    from utils.plate_ocr import DEFAULT_MODEL, extract_plate_from_image, normalize_reading
    from validate.tlc import TLCDatabase

    model = model or DEFAULT_MODEL
    # USD per million input/output tokens, for a rough cost estimate
    prices = {"claude-haiku-4-5": (1.00, 5.00), "claude-sonnet-5-5": (2.00, 10.00)}

    db_url = os.environ["DATABASE_URL"]
    known_plates = TLCDatabase(db_url).get_all_plates()

    conn = psycopg2.connect(db_url)
    cursor = conn.cursor()
    cursor.execute("""
        SELECT image_filename, license_plate
        FROM sightings_export
        WHERE image_filename IS NOT NULL
          AND license_plate  IS NOT NULL
    """)
    rows = cursor.fetchall()
    conn.close()

    rng = random.Random(seed)
    rng.shuffle(rows)
    sample = rows[:sample_size]
    actual_n = len(sample)

    print(
        f"Evaluating {actual_n} sightings with {model} "
        f"(seed={seed}, pool={len(rows)}, known plates={len(known_plates)})"
    )

    client = anthropic.Anthropic()
    raw_exact = top1 = top3 = wrong = no_suggestion = skipped = 0
    input_tokens = output_tokens = 0

    for i, (image_filename, known_plate) in enumerate(sample, 1):
        original_path = f"{VOLUME_PATH}/sightings/original/{image_filename}"
        try:
            with open(original_path, "rb") as f:
                image_bytes = f.read()
            reading = extract_plate_from_image(
                image_bytes, known_plates, client=client, model=model
            )
        except Exception as e:
            print(f"[{i}/{actual_n}] SKIP   {image_filename} ({e})")
            skipped += 1
            continue

        input_tokens += reading.input_tokens
        output_tokens += reading.output_tokens
        suggested = [match.plate for match in reading.suggestions]

        if normalize_reading(reading.raw) == known_plate:
            raw_exact += 1

        if reading.best == known_plate:
            top1 += 1
            status = "TOP1  "
        elif known_plate in suggested:
            status = "TOP3  "
        elif suggested:
            wrong += 1
            status = "WRONG "
        else:
            no_suggestion += 1
            status = "NONE  "

        if known_plate in suggested:
            top3 += 1

        print(
            f"[{i}/{actual_n}] {status} known={known_plate}  raw={reading.raw}  "
            f"suggested={suggested}  ({image_filename})"
        )

    evaluated = actual_n - skipped
    avg_in = round(input_tokens / evaluated, 1) if evaluated else 0.0
    avg_out = round(output_tokens / evaluated, 1) if evaluated else 0.0
    est_cost = None
    if model in prices:
        in_price, out_price = prices[model]
        est_cost = round((avg_in * in_price + avg_out * out_price) / 1_000_000, 5)

    return PlateOCREvalResult(
        model=model,
        sample_size=sample_size,
        evaluated=evaluated,
        raw_exact=raw_exact,
        top1=top1,
        top3=top3,
        wrong=wrong,
        no_suggestion=no_suggestion,
        skipped=skipped,
        top1_rate=round(top1 / evaluated * 100, 1) if evaluated else 0.0,
        top3_rate=round(top3 / evaluated * 100, 1) if evaluated else 0.0,
        avg_input_tokens=avg_in,
        avg_output_tokens=avg_out,
        est_cost_per_image=est_cost,
    )


@app.function(
    image=image,
    volumes={VOLUME_PATH: volume},
    secrets=[
        modal.Secret.from_name("neon-db"),
        modal.Secret.from_name("cloudflare-r2"),
    ],
    timeout=3600,  # 1 hour timeout for large cleanup jobs
    schedule=modal.Period(hours=1),
)
def cleanup_missing_r2_uploads(
    dry_run: bool = False,
    limit: int | None = None,
    since_hours: int = 24,
    recover_from_twilio: bool = True,
    recover_pending: bool = True,
    sweep_pending_hours: int = 7 * 24,
) -> CleanupStats:
    """
    Find and upload missing images to R2.

    Scans all sightings in the database and uploads any web versions that are
    missing from R2. If web version doesn't exist locally, attempts to create
    it from the original image.

    Args:
        dry_run: If True, only report what would be uploaded without uploading
        limit: Maximum number of images to process (None = all)
        since_hours: Only consider sightings created in the last N hours (default: 24)
        recover_from_twilio: If True, spawn recover_images_from_twilio for any images
                             missing from both R2 and the Modal volume
        recover_pending: If True, when the final-named original is missing, look for a
                         pending_YYYYMMDD_HHMMSS_*.jpg file with matching timestamp and
                         rename it to the final filename before processing
        sweep_pending_hours: Delete pending_ originals/web files older than this many
                             hours (they are copies left behind by saved sightings or
                             abandoned photos). 0 disables the sweep.

    Returns:
        Dictionary with cleanup statistics
    """
    import os
    from datetime import datetime, timedelta

    from database.models import SightingsDatabase
    from utils.r2_storage import R2Storage, R2UploadError

    print("=" * 80)
    print("R2 CLEANUP SCRIPT")
    print("=" * 80)
    if dry_run:
        print("🔍 DRY RUN MODE - No uploads will be performed")
    print(f"⏱ Considering sightings from the last {since_hours} hours")
    print()

    # Initialize database and R2
    db = SightingsDatabase()
    r2 = R2Storage()

    # Track statistics
    stats: CleanupStats = {
        "total_sightings": 0,
        "already_in_r2": 0,
        "missing_from_r2": 0,
        "uploaded_successfully": 0,
        "upload_failed": 0,
        "web_file_missing": 0,
        "errors": [],
    }

    # Get sightings created within the last since_hours
    since = datetime.now(UTC) - timedelta(hours=since_hours)
    conn = db._get_connection()
    cursor = conn.cursor()
    cursor.execute(
        """
        SELECT id, image_filename, license_plate
        FROM sightings
        WHERE image_filename IS NOT NULL
          AND created_at >= %s
        ORDER BY id
        """,
        (since.isoformat(),),
    )
    sightings = cursor.fetchall()
    conn.close()

    stats["total_sightings"] = len(sightings)
    print(f"📊 Found {stats['total_sightings']} sightings with images in the last {since_hours}h")
    print()

    processed = 0
    missing_both: list[str] = []  # filenames missing from both volume and R2
    for sighting_id, image_filename, license_plate in sightings:
        # Check if we've hit the limit
        if limit and processed >= limit:
            print(f"⏸ Reached processing limit of {limit} images")
            break

        # Check if file already exists in R2
        object_key = f"sightings/{image_filename}"
        if r2.file_exists(object_key):
            stats["already_in_r2"] += 1
            continue

        stats["missing_from_r2"] += 1
        processed += 1

        print(
            f"[{processed}] Processing: {image_filename} (ID: {sighting_id}, Plate: {license_plate})"
        )

        # Check if web version exists in Modal storage
        web_path = f"{VOLUME_PATH}/sightings/web/{image_filename}"
        if not os.path.exists(web_path):
            print(f"  ⚠ Web file not found: {web_path}")
            stats["web_file_missing"] += 1

            # Try to find original and create web version
            original_path = f"{VOLUME_PATH}/sightings/original/{image_filename}"
            if os.path.exists(original_path):
                print(f"  🔄 Creating web version from original: {original_path}")
                if not dry_run:
                    try:
                        from utils.image_processor import ImageProcessor

                        processor = ImageProcessor(volume_path=VOLUME_PATH)
                        web_bytes, _ = processor.create_web_version(original_path)
                        processor.save_web_version_local(web_bytes, image_filename)
                        print(f"  ✓ Created web version: {web_path}")
                    except Exception as e:
                        error_msg = f"Failed to create web version for {image_filename}: {e}"
                        print(f"  ✗ {error_msg}")
                        stats["errors"].append(error_msg)
                        stats["upload_failed"] += 1
                        continue
            else:
                # Try to find a pending_ file with a matching timestamp
                pending_found = False
                if recover_pending:
                    import glob
                    import re as _re

                    # Final filename format: PLATE_YYYYMMDD_HHMMSS_MMMM.jpg
                    # Pending filename format: pending_YYYYMMDD_HHMMSS_PPPP.jpg
                    ts_match = _re.search(r"_(\d{8}_\d{6})_", image_filename)
                    if ts_match:
                        ts_part = ts_match.group(1)
                        pattern = f"{VOLUME_PATH}/sightings/original/pending_{ts_part}_*.jpg"
                        candidates = glob.glob(pattern)
                        if candidates:
                            pending_path = candidates[0]
                            print(f"  🔍 Found pending file: {os.path.basename(pending_path)}")
                            if dry_run:
                                print(
                                    f"  [DRY RUN] Would rename: {os.path.basename(pending_path)} → {image_filename}"
                                )
                                pending_found = True
                            else:
                                import shutil

                                os.makedirs(os.path.dirname(original_path), exist_ok=True)
                                shutil.move(pending_path, original_path)
                                print(f"  ✓ Renamed pending → {image_filename}")
                                # Rename pending web version if it exists, otherwise create from original
                                pending_web = (
                                    f"{VOLUME_PATH}/sightings/web/{os.path.basename(pending_path)}"
                                )
                                final_web = f"{VOLUME_PATH}/sightings/web/{image_filename}"
                                if os.path.exists(pending_web):
                                    shutil.move(pending_web, final_web)
                                    print(f"  ✓ Renamed pending web version → {image_filename}")
                                    pending_found = True
                                else:
                                    try:
                                        from utils.image_processor import ImageProcessor

                                        _proc = ImageProcessor(volume_path=VOLUME_PATH)
                                        web_bytes, _ = _proc.create_web_version(original_path)
                                        _proc.save_web_version_local(web_bytes, image_filename)
                                        print("  ✓ Created web version from recovered original")
                                        pending_found = True
                                    except Exception as e:
                                        error_msg = f"Failed to create web version after pending recovery for {image_filename}: {e}"
                                        print(f"  ✗ {error_msg}")
                                        stats["errors"].append(error_msg)
                                        stats["upload_failed"] += 1
                        else:
                            print(f"  ✗ No pending file matching timestamp {ts_part}")

                if not pending_found:
                    print(f"  ✗ Original file also missing: {original_path}")
                    stats["errors"].append(f"Both web and original missing for {image_filename}")
                    stats["upload_failed"] += 1
                    missing_both.append(image_filename)
                    continue

        # Upload to R2
        object_key = f"sightings/{image_filename}"
        if dry_run:
            print(f"  [DRY RUN] Would upload: {web_path} → {object_key}")
            stats["uploaded_successfully"] += 1
        else:
            try:
                # Read web file
                with open(web_path, "rb") as f:
                    web_bytes = f.read()

                # Upload to R2 with retry logic
                print(f"  ⬆ Uploading to R2: {object_key}")
                r2_url = r2.upload_bytes(
                    web_bytes, object_key, content_type="image/jpeg", verify=True
                )
                print(f"  ✓ Uploaded successfully: {r2_url}")
                stats["uploaded_successfully"] += 1

            except R2UploadError as e:
                error_msg = f"R2 upload failed for {image_filename}: {e}"
                print(f"  ✗ {error_msg}")
                stats["errors"].append(error_msg)
                stats["upload_failed"] += 1
            except Exception as e:
                error_msg = f"Unexpected error for {image_filename}: {e}"
                print(f"  ✗ {error_msg}")
                stats["errors"].append(error_msg)
                stats["upload_failed"] += 1

        print()

    # Sweep stale pending_ files. Since sightings now *copy* the pending photo to
    # its final name (one photo can back several plates), every submission leaves a
    # pending file behind; anything older than the reuse window plus a generous
    # margin is garbage.
    swept = sweep_stale_pending_files(max_age_hours=sweep_pending_hours, dry_run=dry_run)
    print(f"🧹 Swept {swept} stale pending file(s) older than {sweep_pending_hours}h")

    # Commit volume changes if we created any web versions
    if not dry_run:
        volume.commit()
        print("💾 Volume changes committed")

    # Spawn Twilio recovery for images missing from both volume and R2
    if recover_from_twilio and missing_both:
        print(f"\n🔄 Spawning Twilio recovery for {len(missing_both)} image(s)...")
        recover_images_from_twilio.spawn(filenames=missing_both, dry_run=dry_run)

    # Print summary
    print()
    print("=" * 80)
    print("CLEANUP SUMMARY")
    print("=" * 80)
    print(f"Total sightings with images: {stats['total_sightings']}")
    print(f"Already in R2: {stats['already_in_r2']}")
    print(f"Missing from R2: {stats['missing_from_r2']}")
    print()
    print(f"✓ Successfully uploaded: {stats['uploaded_successfully']}")
    print(f"✗ Failed uploads: {stats['upload_failed']}")
    print(f"⚠ Web files missing (created from original): {stats['web_file_missing']}")
    print()

    if stats["errors"]:
        print("ERRORS:")
        for error in stats["errors"][:10]:  # Show first 10 errors
            print(f"  - {error}")
        if len(stats["errors"]) > 10:
            print(f"  ... and {len(stats['errors']) - 10} more errors")
    print("=" * 80)

    return stats


def sweep_stale_pending_files(max_age_hours: int, dry_run: bool = False) -> int:
    """Remove pending_*.jpg originals and web versions older than max_age_hours."""
    import glob
    import os
    import time

    if not max_age_hours or max_age_hours <= 0:
        return 0
    cutoff = time.time() - max_age_hours * 3600
    removed = 0
    for folder in ("original", "web"):
        for path in glob.glob(f"{VOLUME_PATH}/sightings/{folder}/pending_*.jpg"):
            try:
                if os.path.getmtime(path) < cutoff:
                    if not dry_run:
                        os.remove(path)
                    removed += 1
            except OSError as e:
                print(f"  ⚠ Could not sweep {path}: {e}")
    return removed


class PhantomRepairStats(TypedDict):
    checked: int
    missing: int
    repaired_from_sibling: int
    repaired_from_pending: int
    uploaded_to_r2: int
    unresolved: list[str]
    errors: list[str]


@app.function(
    image=image,
    volumes={VOLUME_PATH: volume},
    secrets=[
        modal.Secret.from_name("neon-db"),
        modal.Secret.from_name("cloudflare-r2"),
    ],
    timeout=3600,
)
def repair_phantom_images(
    dry_run: bool = True, filenames: list[str] | None = None
) -> PhantomRepairStats:
    """
    Repair sightings whose image_filename points at a file that never existed.

    Root cause (fixed in chat/webhook.py): when a contributor texted a second plate
    for the same photo, the first save had already *moved* the pending file to its
    final name, so the second save recorded a filename with no file behind it.
    The two sightings share the exact image timestamp embedded in the filename,
    so the sibling's file is the missing photo.

    Strategy for each sighting whose original is missing from the volume:
      1. Sibling: another sighting whose filename has the same
         _YYYYMMDD_HHMMSS_MMMM.jpg suffix and whose original exists -> copy it.
      2. Orphaned pending file from the same phone (suffix) saved within the
         15 minutes before the sighting was created -> copy it (only if exactly
         one candidate matches).
      3. Otherwise report as unresolved (candidates for Twilio recovery).

    Web versions are created/copied and uploaded to R2 when R2 lacks them.
    Nothing is moved or deleted.

    Args:
        dry_run: Report what would be done without writing anything.
        filenames: Restrict to these image filenames (default: all sightings).
    """
    import os
    import re
    import shutil
    from datetime import datetime, timedelta

    from database.models import SightingsDatabase
    from utils.image_processor import ImageProcessor
    from utils.r2_storage import R2Storage

    volume.reload()
    processor = ImageProcessor(volume_path=VOLUME_PATH)
    r2 = R2Storage()
    db = SightingsDatabase()

    stats: PhantomRepairStats = {
        "checked": 0,
        "missing": 0,
        "repaired_from_sibling": 0,
        "repaired_from_pending": 0,
        "uploaded_to_r2": 0,
        "unresolved": [],
        "errors": [],
    }

    conn = db._get_connection()
    cursor = conn.cursor()
    cursor.execute(
        """
        SELECT s.id, s.image_filename, s.created_at::text,
               COALESCE(c.phone_number, c.unique_name, '')
        FROM sightings s
        LEFT JOIN contributors c ON c.id = s.contributor_id
        WHERE s.image_filename IS NOT NULL
        ORDER BY s.id
        """
    )
    rows = cursor.fetchall()
    conn.close()

    suffix_re = re.compile(r"_(\d{8}_\d{6}_\d{4})\.jpg$")
    pending_re = re.compile(r"^pending_(\d{8}_\d{6})(?:_\d{3})?_(\d{4})\.jpg$")

    # Index existing originals by timestamp suffix so siblings are O(1) to find
    originals_dir = processor.originals_path
    existing = set(os.listdir(originals_dir)) if os.path.isdir(originals_dir) else set()
    by_suffix: dict[str, list[str]] = {}
    pending_files: list[tuple[datetime, str, str]] = []  # (saved_at, phone_suffix, filename)
    for fn in existing:
        m = suffix_re.search(fn)
        if m and not fn.startswith("pending_"):
            by_suffix.setdefault(m.group(1), []).append(fn)
        pm = pending_re.match(fn)
        if pm:
            pending_files.append((datetime.strptime(pm.group(1), "%Y%m%d_%H%M%S"), pm.group(2), fn))

    print("=" * 80)
    print("PHANTOM IMAGE REPAIR" + ("  (DRY RUN)" if dry_run else ""))
    print("=" * 80)

    def parse_created(text: str) -> datetime:
        text = text.split("+")[0].replace("T", " ")
        return datetime.strptime(text[:19], "%Y-%m-%d %H:%M:%S")

    def ensure_web_and_r2(filename: str, source_web: str | None) -> None:
        """Make the web version exist locally and in R2."""
        web_path = processor.get_web_path(filename)
        if not os.path.exists(web_path):
            os.makedirs(processor.web_path, exist_ok=True)
            if source_web and os.path.exists(source_web):
                shutil.copyfile(source_web, web_path)
            else:
                web_bytes, _ = processor.create_web_version(processor.get_original_path(filename))
                processor.save_web_version_local(web_bytes, filename)
        key = f"sightings/{filename}"
        if not r2.file_exists(key):
            with open(web_path, "rb") as f:
                r2.upload_bytes(f.read(), key, content_type="image/jpeg", verify=True)
            stats["uploaded_to_r2"] += 1
            print(f"    ⬆ Uploaded to R2: {key}")

    targets = set(filenames) if filenames else None
    for sighting_id, filename, created_text, phone in rows:
        if targets and filename not in targets:
            continue
        stats["checked"] += 1
        if filename in existing:
            continue
        stats["missing"] += 1
        print(f"[{sighting_id}] {filename} missing from volume")

        m = suffix_re.search(filename)
        suffix = m.group(1) if m else None
        siblings = [f for f in by_suffix.get(suffix, []) if f != filename] if suffix else []
        source_original = None
        source_web = None
        how = None

        if siblings:
            sibling = sorted(siblings)[0]
            source_original = processor.get_original_path(sibling)
            source_web = processor.get_web_path(sibling)
            how = "sibling"
            print(f"    ↳ sibling with same photo timestamp: {sibling}")
        else:
            created = parse_created(created_text)
            phone_suffix = (phone or "")[-4:]
            candidates = [
                fn
                for saved_at, sfx, fn in pending_files
                if sfx == phone_suffix
                and timedelta(minutes=-1) <= (created - saved_at) <= timedelta(minutes=15)
            ]
            if len(candidates) == 1:
                source_original = processor.get_original_path(candidates[0])
                source_web = processor.get_web_path(candidates[0])
                how = "pending"
                print(f"    ↳ orphaned pending file from same phone: {candidates[0]}")
            elif len(candidates) > 1:
                print(f"    ✗ ambiguous pending candidates: {candidates}")

        if not source_original:
            in_r2 = r2.file_exists(f"sightings/{filename}")
            print(f"    ✗ no source found (in R2: {in_r2})")
            stats["unresolved"].append(filename)
            continue

        if dry_run:
            print(f"    [DRY RUN] would copy {os.path.basename(source_original)} → {filename}")
            stats["repaired_from_sibling" if how == "sibling" else "repaired_from_pending"] += 1
            continue

        try:
            os.makedirs(originals_dir, exist_ok=True)
            shutil.copyfile(source_original, processor.get_original_path(filename))
            ensure_web_and_r2(filename, source_web)
            stats["repaired_from_sibling" if how == "sibling" else "repaired_from_pending"] += 1
            print(f"    ✓ repaired from {how}")
        except Exception as e:
            msg = f"{filename}: {e}"
            print(f"    ✗ {msg}")
            stats["errors"].append(msg)

    if not dry_run:
        volume.commit()
        print("💾 Volume changes committed")

    print()
    print("=" * 80)
    print("REPAIR SUMMARY")
    print("=" * 80)
    print(f"Checked:                {stats['checked']}")
    print(f"Missing from volume:    {stats['missing']}")
    print(f"Repaired from sibling:  {stats['repaired_from_sibling']}")
    print(f"Repaired from pending:  {stats['repaired_from_pending']}")
    print(f"Uploaded to R2:         {stats['uploaded_to_r2']}")
    print(f"Unresolved:             {len(stats['unresolved'])}")
    for fn in stats["unresolved"]:
        print(f"  - {fn}")
    for err in stats["errors"]:
        print(f"  ! {err}")
    return stats


@app.function(
    image=image,
    volumes={VOLUME_PATH: volume},
    secrets=[
        modal.Secret.from_name("neon-db"),
        modal.Secret.from_name("twilio-credentials"),
        modal.Secret.from_name("cloudflare-r2"),
    ],
    timeout=3600,
)
def recover_images_from_twilio(filenames: list[str] | None = None, dry_run: bool = False) -> dict:
    """
    Recover sightings whose images are missing from both R2 and Modal volume.

    All targets must be SMS/MMS submissions. This function queries the Twilio API to find
    the original MMS message for each sighting, re-downloads the image, saves it
    to the Modal volume as both original and web versions, and uploads the web
    version to R2.

    Args:
        filenames: Image filenames to recover. Contributor phone number and created_at
                   are looked up from the database for each filename. If None or empty,
                   nothing is recovered.
        dry_run: If True, report what would be done without writing any files.

    Matching strategy: the filename encodes a processing timestamp (datetime.now()
    at the time the image was saved, since Twilio strips EXIF from stored media).
    For each sighting we parse that timestamp from the filename and find the Twilio
    message whose date_sent is closest to it (messages arrive seconds before the
    image is saved). When multiple sightings share the same phone number we track
    used message SIDs so each message is assigned to at most one sighting.

    Can be triggered manually via: modal run modal_app.py --command=recover-images --files=<csv>
    """
    import os
    from datetime import datetime, timedelta

    import psycopg2
    import requests
    from twilio.rest import Client as TwilioClient

    from utils.image_processor import ImageProcessor
    from utils.r2_storage import R2Storage, R2UploadError

    if not filenames:
        print("No filenames provided — nothing to recover.")
        return {
            "total": 0,
            "recovered": 0,
            "already_in_r2": 0,
            "not_found_in_twilio": 0,
            "failed": 0,
            "errors": [],
        }

    # Look up sighting data (sighting_id, phone_number) from the database.
    # unique_name on contributors stores the phone number for SMS submitters.
    db_url = os.environ["DATABASE_URL"]
    conn = psycopg2.connect(db_url)
    cursor = conn.cursor()
    cursor.execute(
        """
        SELECT s.id, s.image_filename, s.license_plate, c.unique_name, s.created_at::text
        FROM sightings s
        JOIN contributors c ON s.contributor_id = c.id
        WHERE s.image_filename = ANY(%s)
        ORDER BY s.id
        """,
        (filenames,),
    )
    rows = cursor.fetchall()
    conn.close()

    found_filenames = {row[1] for row in rows}
    for fn in filenames:
        if fn not in found_filenames:
            print(f"WARNING: {fn} not found in database — skipping")

    # Fields: (sighting_id, image_filename, license_plate, phone_number, created_at_iso)
    missing_sightings = list(rows)

    def parse_filename_timestamp(filename: str) -> datetime:
        """
        Parse the processing timestamp embedded in a sighting filename.

        Filename format: {plate}_{yyyymmdd_hhmmss}_{subsec}.jpg
        e.g. "T663358C_20260406_144455_9612.jpg" → datetime(2026, 4, 6, 14, 44, 55)

        The timestamp is UTC (Modal functions run in UTC) with second precision.
        """
        parts = filename.replace(".jpg", "").split("_")
        # parts: [plate_prefix, plate_suffix?, date, time, subsec]
        # Robustly find the date (8-digit) and time (6-digit) parts
        date_part = next(p for p in parts if len(p) == 8 and p.isdigit())
        time_part = next(p for p in parts if len(p) == 6 and p.isdigit())
        return datetime.strptime(f"{date_part}_{time_part}", "%Y%m%d_%H%M%S").replace(tzinfo=UTC)

    account_sid = os.environ["TWILIO_ACCOUNT_SID"]
    auth_token = os.environ["TWILIO_AUTH_TOKEN"]
    twilio_client = TwilioClient(account_sid, auth_token)

    r2 = R2Storage()
    processor = ImageProcessor(volume_path=VOLUME_PATH)

    stats: dict[str, Any] = {
        "total": len(missing_sightings),
        "recovered": 0,
        "already_in_r2": 0,
        "not_found_in_twilio": 0,
        "failed": 0,
        "errors": [],
    }

    print("=" * 80)
    print("TWILIO IMAGE RECOVERY")
    print("=" * 80)
    if dry_run:
        print("DRY RUN — no files will be written or uploaded")
    print()

    # Track which Twilio message SIDs have already been claimed so the same
    # MMS is not assigned to two sightings when a contributor sent multiple
    # photos in a short window.
    claimed_message_sids: set[str] = set()

    for sighting_id, target_filename, _plate, phone_number, _created_at_str in missing_sightings:
        print(f"[{sighting_id}] {target_filename}  ({phone_number})")

        # Skip if already in R2 (a previous partial recovery may have succeeded)
        r2_key = f"sightings/{target_filename}"
        if r2.file_exists(r2_key):
            print("  Already in R2 — skipping")
            stats["already_in_r2"] += 1
            continue

        # The timestamp embedded in the filename is when the image was saved during
        # processing (datetime.now()), since Twilio strips EXIF from stored media.
        # Twilio date_sent arrives a few seconds before this processing timestamp.
        filename_ts = parse_filename_timestamp(target_filename)
        window_start = filename_ts - timedelta(minutes=3)
        window_end = filename_ts + timedelta(seconds=30)

        print(f"  Filename timestamp: {filename_ts.strftime('%Y-%m-%d %H:%M:%S')} UTC")
        print(
            f"  Twilio search window: {window_start.strftime('%H:%M:%S')} – {window_end.strftime('%H:%M:%S')} UTC"
        )

        try:
            twilio_messages = twilio_client.messages.list(
                from_=phone_number,
                date_sent_after=window_start,
                date_sent_before=window_end,
            )
        except Exception as e:
            error = f"Twilio API error for sighting {sighting_id}: {e}"
            print(f"  ERROR: {error}")
            stats["errors"].append(error)
            stats["failed"] += 1
            continue

        # Filter to messages not already claimed and that have media
        candidate_messages = [
            msg
            for msg in twilio_messages
            if msg.sid not in claimed_message_sids and int(msg.num_media or 0) > 0
        ]
        print(
            f"  Twilio messages in window: {len(twilio_messages)} total, {len(candidate_messages)} unclaimed with media"
        )

        if not candidate_messages:
            print("  No unclaimed media messages found in window")
            stats["not_found_in_twilio"] += 1
            continue

        # Pick the message whose date_sent is closest to the filename timestamp.
        # date_sent is when Twilio received the MMS, which is a few seconds before
        # our processing timestamp.
        def seconds_from_filename_ts(msg, filename_ts=filename_ts) -> float:
            msg_dt = msg.date_sent
            if msg_dt.tzinfo is None:
                msg_dt = msg_dt.replace(tzinfo=UTC)
            else:
                msg_dt = msg_dt.astimezone(UTC)
            return abs((msg_dt - filename_ts).total_seconds())

        best_msg = min(candidate_messages, key=seconds_from_filename_ts)
        best_dt = best_msg.date_sent
        if best_dt.tzinfo is None:
            best_dt = best_dt.replace(tzinfo=UTC)
        delta_s = (filename_ts - best_dt.astimezone(UTC)).total_seconds()
        print(
            f"  Best match: {best_msg.sid}  date_sent={best_dt.strftime('%H:%M:%S')} UTC  (Δ {delta_s:+.0f}s vs filename_ts)"
        )

        # Warn if the match is suspiciously far away
        if abs(delta_s) > 120:
            print(f"  WARNING: best match is {abs(delta_s):.0f}s away — may be wrong image")

        # Download the media from the matched message
        try:
            media_list = twilio_client.messages(best_msg.sid).media.list()
        except Exception as e:
            error = f"Could not fetch media for message {best_msg.sid}: {e}"
            print(f"  ERROR: {error}")
            stats["errors"].append(error)
            stats["failed"] += 1
            continue

        if not media_list:
            print(f"  No media objects on message {best_msg.sid} — skipping")
            stats["not_found_in_twilio"] += 1
            continue

        media = media_list[0]
        media_url = f"https://api.twilio.com{media.uri.replace('.json', '')}"
        try:
            resp = requests.get(media_url, auth=(account_sid, auth_token), timeout=30)
            resp.raise_for_status()
            matched_image = resp.content
        except Exception as e:
            error = f"Could not download media {media.sid}: {e}"
            print(f"  ERROR: {error}")
            stats["errors"].append(error)
            stats["failed"] += 1
            continue

        claimed_message_sids.add(best_msg.sid)
        print(f"  Downloaded {len(matched_image):,} bytes from media {media.sid}")

        if dry_run:
            print(f"  [DRY RUN] Would save original + web version and upload to R2: {r2_key}")
            stats["recovered"] += 1
            print()
            continue

        try:
            # Save original to volume
            processor.save_original(matched_image, target_filename)
            print(f"  Saved original: {VOLUME_PATH}/sightings/original/{target_filename}")

            # Create and save web-optimized version
            web_bytes, _ = processor.create_web_version_from_bytes(matched_image)
            processor.save_web_version_local(web_bytes, target_filename)
            print(f"  Saved web version: {VOLUME_PATH}/sightings/web/{target_filename}")

            # Upload web version to R2
            r2_url = r2.upload_bytes(web_bytes, r2_key, content_type="image/jpeg", verify=True)
            print(f"  Uploaded to R2: {r2_url}")

            stats["recovered"] += 1
        except R2UploadError as e:
            error = f"R2 upload failed for sighting {sighting_id} ({target_filename}): {e}"
            print(f"  ERROR: {error}")
            stats["errors"].append(error)
            stats["failed"] += 1
        except Exception as e:
            error = f"Unexpected error for sighting {sighting_id} ({target_filename}): {e}"
            print(f"  ERROR: {error}")
            stats["errors"].append(error)
            stats["failed"] += 1

        print()

    if not dry_run and stats["recovered"] > 0:
        volume.commit()
        print("Volume committed")

    print()
    print("=" * 80)
    print("RECOVERY SUMMARY")
    print("=" * 80)
    print(f"Total targets:           {stats['total']}")
    print(f"Already in R2:           {stats['already_in_r2']}")
    print(f"Recovered:               {stats['recovered']}")
    print(f"Not found in Twilio:     {stats['not_found_in_twilio']}")
    print(f"Failed:                  {stats['failed']}")
    if stats["errors"]:
        print("Errors:")
        for err in stats["errors"]:
            print(f"  - {err}")
    print("=" * 80)

    return stats


@app.function(
    image=image,
    secrets=[modal.Secret.from_name("neon-db")],
)
def backfill_badge_sighting_ids():
    """
    Backfill sighting_id on existing contributor_badges rows.

    For each badge row where sighting_id IS NULL, runs the badge's sighting_sql
    (if defined) to find the earning sighting and updates the record.

    Safe to re-run — only updates rows where sighting_id is still NULL.

    Can be triggered manually via: modal run modal_app.py --command=backfill-badge-sightings
    """
    from badges.definitions import BADGE_BY_NAME
    from database import SightingsDatabase

    db = SightingsDatabase()
    conn = db._get_connection()
    cursor = conn.cursor()

    try:
        cursor.execute(
            """
            SELECT contributor_id, badge_name
            FROM contributors_badges
            WHERE sighting_id IS NULL
            ORDER BY contributor_id, badge_name
            """
        )
        rows = cursor.fetchall()
        print(f"Found {len(rows)} badge row(s) with no sighting_id")

        updated = 0
        skipped = 0

        for contributor_id, badge_name in rows:
            badge = BADGE_BY_NAME.get(badge_name)

            if badge is None:
                print(f"  WARNING: unknown badge '{badge_name}' — skipping")
                skipped += 1
                continue

            if not badge.sighting_sql:
                skipped += 1
                continue

            sighting_sql = badge.sighting_sql.replace("$1", "%s")
            param_count = sighting_sql.count("%s")
            cursor.execute(sighting_sql, (contributor_id,) * param_count)
            result = cursor.fetchone()

            if result is None:
                print(
                    f"  WARNING: no earning sighting found for contributor {contributor_id}, badge '{badge_name}'"
                )
                skipped += 1
                continue

            sighting_id = result[0]
            cursor.execute(
                """
                UPDATE contributors_badges
                SET sighting_id = %s
                WHERE contributor_id = %s AND badge_name = %s
                """,
                (sighting_id, contributor_id, badge_name),
            )
            updated += 1

        conn.commit()
        print(f"Done. Updated: {updated}, skipped: {skipped}")
        return {"updated": updated, "skipped": skipped}

    except Exception as e:
        conn.rollback()
        print(f"Error during backfill: {e}")
        raise
    finally:
        conn.close()


@app.function(
    image=image,
    secrets=[modal.Secret.from_name("neon-db")],
    timeout=3600,
)
def backfill_missing_badges(dry_run: bool = False) -> BadgeBackfillStats:
    """
    Find and award any badges that contributors have earned but not yet received.

    Evaluates all badge criteria for every contributor and awards any that are
    missing. Safe to re-run — existing badges are skipped via ON CONFLICT DO NOTHING.

    Args:
        dry_run: If True, only report what would be awarded without saving

    Returns:
        Dictionary with backfill statistics
    """
    from badges.definitions import BADGE_BY_NAME
    from badges.evaluator import evaluate_all_badges_for_contributor
    from database import SightingsDatabase

    print("=" * 80)
    print("BADGE BACKFILL")
    print("=" * 80)
    if dry_run:
        print("DRY RUN MODE - No badges will be saved")
    print()

    db = SightingsDatabase()
    contributors = db.get_all_contributors()

    stats: BadgeBackfillStats = {
        "total_contributors": len(contributors),
        "contributors_with_new_badges": 0,
        "total_badges_awarded": 0,
        "errors": [],
    }

    print(f"Evaluating badges for {len(contributors)} contributor(s)...")
    print()

    for contributor in contributors:
        contributor_id = contributor["id"]
        display_name = (
            contributor.get("preferred_name")
            or contributor.get("bluesky_handle")
            or f"Contributor #{contributor_id}"
        )

        try:
            existing_badges = set(db.get_contributor_badge_names(contributor_id))
            qualified = evaluate_all_badges_for_contributor(db, contributor_id)
            new_badges = [(name, sid) for name, sid in qualified if name not in existing_badges]

            if not new_badges:
                continue

            stats["contributors_with_new_badges"] += 1

            if dry_run:
                print(f"  {display_name}: would earn {len(new_badges)} badge(s)")
                for badge_name, _ in new_badges:
                    badge_def = BADGE_BY_NAME.get(badge_name)
                    if badge_def:
                        print(f"    - {badge_def.emoji} {badge_def.display_name}")
                stats["total_badges_awarded"] += len(new_badges)
            else:
                saved = db.save_badges(contributor_id, new_badges)
                stats["total_badges_awarded"] += saved
                print(f"  {display_name}: awarded {saved} badge(s)")
                for badge_name, _ in new_badges:
                    badge_def = BADGE_BY_NAME.get(badge_name)
                    if badge_def:
                        print(f"    - {badge_def.emoji} {badge_def.display_name}")

        except Exception as e:
            error_msg = f"Error processing contributor {contributor_id}: {e}"
            print(f"  ERROR: {error_msg}")
            stats["errors"].append(error_msg)

    print()
    print("=" * 80)
    print("SUMMARY")
    print("=" * 80)
    print(f"Total contributors: {stats['total_contributors']}")
    if dry_run:
        print(f"Would award badges to: {stats['contributors_with_new_badges']} contributor(s)")
        print(f"Total badges to award: {stats['total_badges_awarded']}")
    else:
        print(f"Contributors with new badges: {stats['contributors_with_new_badges']}")
        print(f"Total badges awarded: {stats['total_badges_awarded']}")
    if stats["errors"]:
        print(f"Errors: {len(stats['errors'])}")
        for error in stats["errors"]:
            print(f"  - {error}")
    print("=" * 80)

    return stats


@app.local_entrypoint()
def main(
    command: str = "stats",
    limit: int = 5,
    dry_run: bool = False,
    file: str = None,
    files: str = None,
    seed: int = None,
    recover_pending: bool = False,
    since_hours: int = 24,
    model: str = None,
):
    """
    Local CLI for testing Modal functions.

    Usage:
        modal run modal_app.py --command=test
        modal run modal_app.py --command=stats
        modal run modal_app.py --command=post --dry-run=true  # announce new Oceans
        modal run modal_app.py --command=post-recap --dry-run=true  # yesterday's recap
        modal run modal_app.py --command=post-tlc --dry-run=true  # today's TLC changes
        modal run modal_app.py --command=upload --file=path/to/image.jpg
        modal run modal_app.py --command=sync-images
        modal run modal_app.py --command=update-tlc
        modal run modal_app.py --command=generate-web-data
        modal run modal_app.py --command=cleanup-r2 --dry-run=true
        modal run modal_app.py --command=cleanup-r2 --limit=10
        modal run modal_app.py --command=cleanup-r2 --files=1  # also spawn Twilio recovery for any both-missing
        modal run modal_app.py --command=cleanup-r2 --recover-pending=true --since-hours=720  # rename pending_ files to final names (last 30 days)
        modal run modal_app.py --command=backfill-badge-sightings
        modal run modal_app.py --command=backfill-badges --dry-run=true
        modal run modal_app.py --command=backfill-badges
        modal run modal_app.py --command=repair-phantoms --dry-run=true   # sightings whose file never existed
        modal run modal_app.py --command=repair-phantoms
        modal run modal_app.py --command=recover-images --files="T146420C_20260421_015725_8135.jpg,..."
        modal run modal_app.py --command=recover-images --dry-run=true --files="..."
        modal run modal_app.py --command=eval-plate-ocr --limit=50
        modal run modal_app.py --command=eval-plate-ocr --limit=100 --seed=42
        modal run modal_app.py --command=eval-plate-ocr --seed=42 --model=claude-sonnet-5-5
    """
    import os
    from pathlib import Path

    if command == "post":
        process_sightings_queue.remote(dry_run=dry_run)
    elif command in ("post-recap", "post-tlc"):
        post_daily_update.remote(kind=command.removeprefix("post-"), dry_run=dry_run)
    elif command == "upload":
        if not file:
            print("✗ Error: --file is required for upload command")
            return
        if not os.path.exists(file):
            print(f"✗ Error: File not found: {file}")
            return

        with open(file, "rb") as f:
            image_data = f.read()
        filename = Path(file).name
        upload_image.remote(filename, image_data)
    elif command == "sync-images":
        # Sync all images from local sightings directory
        local_images_dir = Path("sightings")
        if not local_images_dir.exists():
            print("✗ Error: Local sightings directory not found")
            return

        image_files = (
            list(local_images_dir.glob("*.jpg"))
            + list(local_images_dir.glob("*.jpeg"))
            + list(local_images_dir.glob("*.png"))
        )
        print(f"Found {len(image_files)} images to sync")

        for img_path in image_files:
            print(f"Uploading {img_path.name}...")
            with open(img_path, "rb") as f:
                image_data = f.read()
            upload_image.remote(img_path.name, image_data)

        print(f"\n✓ Synced {len(image_files)} images to Modal volume")
    elif command == "update-tlc":
        print("🔄 Updating TLC vehicle data...")
        update_tlc_vehicles.remote()
    elif command == "generate-web-data":
        print("🔄 Generating web data...")
        result = generate_web_data.remote()
        print(f"\n✓ Result: {result}")
    elif command == "cleanup-r2":
        print("🔄 Cleaning up missing R2 uploads...")
        result = cleanup_missing_r2_uploads.remote(
            dry_run=dry_run,
            limit=limit if limit != 5 else None,
            since_hours=since_hours,
            recover_from_twilio=bool(files),
            recover_pending=recover_pending,
        )
        print(f"\n✓ Cleanup result: {result}")
    elif command == "backfill-badge-sightings":
        print("🔄 Backfilling sighting_id on contributor_badges...")
        result = backfill_badge_sighting_ids.remote()
        print(f"\n✓ Result: {result}")
    elif command == "backfill-badges":
        print("🔄 Backfilling missing badges..." + (" (dry run)" if dry_run else ""))
        result = backfill_missing_badges.remote(dry_run=dry_run)
        print(f"\n✓ Result: {result}")
    elif command == "repair-phantoms":
        target_filenames = [f.strip() for f in files.split(",") if f.strip()] if files else None
        print("🔄 Repairing phantom sighting images..." + (" (dry run)" if dry_run else ""))
        result = repair_phantom_images.remote(dry_run=dry_run, filenames=target_filenames)
        print(f"\n✓ Result: {result}")
    elif command == "recover-images":
        target_filenames = [f.strip() for f in files.split(",") if f.strip()] if files else []
        if not target_filenames:
            print("✗ --files is required (comma-separated image filenames)")
            return
        print(
            f"🔄 Recovering {len(target_filenames)} image(s) from Twilio..."
            + (" (dry run)" if dry_run else "")
        )
        result = recover_images_from_twilio.remote(filenames=target_filenames, dry_run=dry_run)
        print(f"\n✓ Result: {result}")
    elif command == "eval-plate-ocr":
        sample = limit if limit != 5 else 50
        print(
            f"🔄 Evaluating plate OCR on {sample} sightings"
            + (f" (seed={seed})" if seed else "")
            + "..."
        )
        result = eval_plate_ocr.remote(sample_size=sample, seed=seed, model=model)
        n = result["evaluated"]
        print(f"\n{'─' * 40}")
        print(f"Model         : {result['model']}")
        print(f"Evaluated     : {n}")
        print(f"Raw exact     : {result['raw_exact']}  (model read the plate perfectly)")
        print(f"Top-1 correct : {result['top1']}  ({result['top1_rate']}%)")
        print(f"In top 3      : {result['top3']}  ({result['top3_rate']}%)")
        print(f"Wrong         : {result['wrong']}  (suggestions, none right)")
        print(f"No suggestion : {result['no_suggestion']}  (contributor types it)")
        if result["skipped"]:
            print(f"Skipped       : {result['skipped']} (missing or unreadable)")
        print(
            f"Avg tokens    : {result['avg_input_tokens']} in / {result['avg_output_tokens']} out"
        )
        if result["est_cost_per_image"] is not None:
            print(f"Est. cost     : ${result['est_cost_per_image']:.4f} per image")
    else:
        print(f"Unknown command: {command}")
        print(
            "Available commands: post, post-recap, post-tlc, upload, sync-images, update-tlc, generate-web-data, "
            "cleanup-r2, backfill-badge-sightings, backfill-badges, repair-phantoms, recover-images, eval-plate-ocr"
        )
