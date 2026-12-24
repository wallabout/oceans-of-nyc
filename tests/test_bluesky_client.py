"""Tests for turning composed posts into Bluesky API calls."""

from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest
from atproto import models

from post.bluesky import BlueskyClient
from post.compose import LinkCard, Post, Segment

BLOB = models.blob_ref.BlobRef(mime_type="image/png", size=1, ref="bafkreiabc")
CARD = LinkCard("https://oceansofnyc.com/feed", "Title", "Description")


@pytest.fixture
def client():
    with patch("post.bluesky.Client") as atproto_client:
        atproto_client.return_value.upload_blob.return_value = SimpleNamespace(blob=BLOB)
        yield BlueskyClient("test.bsky.social", "password")


def published(client):
    call = client.client.send_post.call_args
    return call.args[0], call.kwargs["embed"]


def test_links_and_mentions_become_facets(client):
    client.client.get_profile.return_value = SimpleNamespace(did="did:plc:abc")
    client.publish(
        Post([Segment("🌊 "), Segment("T1", link="https://x.test"), Segment("@a.b", handle="a.b")])
    )
    text, embed = published(client)
    assert text.build_text() == "🌊 T1@a.b"
    link, mention = (f.features[0] for f in text.build_facets())
    assert link.uri == "https://x.test"
    assert mention.did == "did:plc:abc"
    assert embed is None


def test_unresolvable_mention_stays_plain_text(client):
    client.client.get_profile.side_effect = RuntimeError("not found")
    client.publish(Post([Segment("@a.b", handle="a.b")]))
    text, _ = published(client)
    assert text.build_text() == "@a.b"
    assert not text.build_facets()


def test_card_survives_thumbnail_failure(client):
    with patch("post.bluesky.requests.get", side_effect=RuntimeError("down")):
        client.publish(Post([Segment("hi")], CARD))
    _, embed = published(client)
    assert embed.external.uri == CARD.url
    assert embed.external.thumb is None


def test_card_has_thumbnail(client):
    with patch("post.bluesky.requests.get", return_value=MagicMock(content=b"png")):
        client.publish(Post([Segment("hi")], CARD))
    _, embed = published(client)
    assert embed.external.thumb == BLOB


def test_photo_replaces_card(client, temp_image):
    client.publish(Post([Segment("hi")], CARD), image_path=str(temp_image), image_alt="An Ocean")
    _, embed = published(client)
    assert embed.images[0].alt == "An Ocean"


def test_thread_replies_to_root_and_previous(client):
    responses = [SimpleNamespace(uri=f"at://p/{i}", cid=f"cid{i}") for i in range(3)]
    client.client.send_post.side_effect = responses
    published = client.publish_thread([Post([Segment(t)]) for t in "abc"])
    assert published == responses
    replies = [call.kwargs["reply_to"] for call in client.client.send_post.call_args_list]
    assert replies[0] is None
    assert (replies[1].root.uri, replies[1].parent.uri) == ("at://p/0", "at://p/0")
    assert (replies[2].root.uri, replies[2].parent.uri) == ("at://p/0", "at://p/1")
    assert replies[2].parent.cid == "cid1"


def test_failed_reply_keeps_what_was_posted(client):
    root = SimpleNamespace(uri="at://p/0", cid="cid0")
    client.client.send_post.side_effect = [root, RuntimeError("down")]
    published = client.publish_thread([Post([Segment(t)]) for t in "abc"])
    assert published == [root]
