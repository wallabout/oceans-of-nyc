"""Bluesky client for publishing posts."""

import io
import os

import requests
from atproto import Client, client_utils, models
from PIL import Image, ImageOps

from post.compose import SITE_URL, Post

CARD_THUMBNAIL_URL = f"{SITE_URL}/oceans_of_nyc_logo.png"


class BlueskyClient:
    def __init__(self, handle: str | None = None, password: str | None = None):
        """
        Initialize Bluesky client with credentials.

        Args:
            handle: Bluesky handle (e.g., user.bsky.social). If not provided, reads from BLUESKY_HANDLE env var.
            password: Bluesky app password. If not provided, reads from BLUESKY_PASSWORD env var.
        """
        self.handle = handle or os.getenv("BLUESKY_HANDLE")
        self.password = password or os.getenv("BLUESKY_PASSWORD")

        if not self.handle or not self.password:
            raise ValueError(
                "Bluesky credentials not provided. "
                "Set BLUESKY_HANDLE and BLUESKY_PASSWORD environment variables "
                "or pass them as arguments."
            )

        self.client = Client()
        self.login()

    def login(self):
        """Authenticate with Bluesky."""
        self.client.login(self.handle, self.password)

    def compress_image(self, image_path: str, max_size_kb: int = 1900) -> bytes:
        """
        Compress an image to fit within Bluesky's size limit.

        Args:
            image_path: Path to the image file
            max_size_kb: Maximum size in KB (default 1900KB, under the 2MB limit)

        Returns:
            Compressed image data as bytes
        """
        img = ImageOps.exif_transpose(Image.open(image_path))

        # Convert RGBA to RGB if necessary
        if img.mode == "RGBA":
            background = Image.new("RGB", img.size, (255, 255, 255))
            background.paste(img, mask=img.split()[3])
            img = background
        elif img.mode != "RGB":
            img = img.convert("RGB")

        # Start with quality 85 and reduce if needed
        quality = 85
        max_size_bytes = max_size_kb * 1024

        while quality > 20:
            buffer = io.BytesIO()
            img.save(buffer, format="JPEG", quality=quality, optimize=True)
            size = buffer.tell()

            if size <= max_size_bytes:
                buffer.seek(0)
                return buffer.read()

            quality -= 5

        # If still too large, resize the image
        scale = 0.9
        while quality <= 85:
            new_width = int(img.width * scale)
            new_height = int(img.height * scale)
            resized = img.resize((new_width, new_height), Image.Resampling.LANCZOS)

            buffer = io.BytesIO()
            resized.save(buffer, format="JPEG", quality=quality, optimize=True)
            size = buffer.tell()

            if size <= max_size_bytes:
                buffer.seek(0)
                return buffer.read()

            scale -= 0.1
            if scale < 0.3:
                quality += 5

        # Last resort: return whatever we have
        buffer.seek(0)
        return buffer.read()

    def upload_image(self, image_path: str, alt_text: str = "") -> models.AppBskyEmbedImages.Image:
        """
        Upload an image to Bluesky, compressing if necessary.

        Args:
            image_path: Path to the image file
            alt_text: Alternative text description for accessibility

        Returns:
            Image object that can be used in a post
        """
        image_data = self.compress_image(image_path)
        upload_response = self.client.upload_blob(image_data)
        return models.AppBskyEmbedImages.Image(alt=alt_text, image=upload_response.blob)

    def create_post(
        self, text: str, images: list[str] | None = None, image_alts: list[str] | None = None
    ) -> dict:
        """
        Create a post on Bluesky with optional images.

        Args:
            text: Post text content
            images: Optional list of image file paths (max 4)
            image_alts: Optional list of alt text for each image

        Returns:
            Post response from Bluesky API
        """
        embed = None

        if images:
            if len(images) > 4:
                raise ValueError("Bluesky supports a maximum of 4 images per post")

            # If no alt texts provided, use empty strings
            if image_alts is None:
                image_alts = [""] * len(images)

            # Ensure we have the same number of alt texts as images
            if len(image_alts) != len(images):
                raise ValueError("Number of alt texts must match number of images")

            uploaded_images = [
                self.upload_image(img, alt) for img, alt in zip(images, image_alts, strict=False)
            ]
            embed = models.AppBskyEmbedImages.Main(images=uploaded_images)

        response = self.client.send_post(text=text, embed=embed)
        return response

    def publish(
        self,
        post: Post,
        image_path: str | None = None,
        image_alt: str = "",
        reply_to: tuple | None = None,
    ) -> dict:
        """
        Publish a composed post, with a photo if given, else its website card.

        Bluesky allows only one embed per post, so a photo replaces the card.

        Args:
            reply_to: (root, parent) responses from earlier publish calls, to
                post this as a reply in that thread
        """
        embed = None
        if image_path:
            embed = models.AppBskyEmbedImages.Main(
                images=[self.upload_image(image_path, image_alt)]
            )
        elif post.card:
            embed = models.AppBskyEmbedExternal.Main(
                external=models.AppBskyEmbedExternal.External(
                    uri=post.card.url,
                    title=post.card.title,
                    description=post.card.description,
                    thumb=self._upload_card_thumbnail(),
                )
            )
        reply = None
        if reply_to:
            root, parent = reply_to
            reply = models.AppBskyFeedPost.ReplyRef(
                root=models.create_strong_ref(root), parent=models.create_strong_ref(parent)
            )
        return self.client.send_post(self._build_text(post), embed=embed, reply_to=reply)

    def publish_thread(self, posts: list[Post]) -> list:
        """
        Publish posts as a thread, each replying to the one before.

        A failed reply ends the thread there rather than raising, because the
        posts before it are already public.

        Returns:
            The responses of the posts that went out, the first post's first
        """
        root = self.publish(posts[0])
        published = [root]
        for post in posts[1:]:
            try:
                published.append(self.publish(post, reply_to=(root, published[-1])))
            except Exception as e:
                print(f"⚠️ Thread stopped after {len(published)} of {len(posts)} posts: {e}")
                break
        return published

    def _build_text(self, post: Post) -> client_utils.TextBuilder:
        """Turn segments into rich text. Mentions that don't resolve stay plain text."""
        builder = client_utils.TextBuilder()
        for segment in post.segments:
            if segment.link:
                builder.link(segment.text, segment.link)
            elif segment.handle:
                try:
                    did = self.client.get_profile(segment.handle).did
                except Exception as e:
                    print(f"Warning: Could not resolve handle {segment.handle}: {e}")
                    builder.text(segment.text)
                else:
                    builder.mention(segment.text, did)
            elif segment.text:
                builder.text(segment.text)
        return builder

    def _upload_card_thumbnail(self):
        """Upload the site's logo for a website card, or None: a card works without one."""
        try:
            response = requests.get(CARD_THUMBNAIL_URL, timeout=10)
            response.raise_for_status()
            return self.client.upload_blob(response.content).blob
        except Exception as e:
            print(f"Warning: Could not upload card thumbnail: {e}")
            return None
