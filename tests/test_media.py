import io
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import patch

from PIL import Image
from telethon.tl import types

from telelite import photos
from telelite.telegram_client import _media_label, _pick_photo_size, _sender_name

NOW = datetime(2026, 11, 5, tzinfo=timezone.utc)
PEER = types.PeerUser(1)


def _msg(media=None, message="", action=None):
    if action:
        return types.MessageService(id=1, peer_id=PEER, date=NOW, action=action)
    return types.Message(id=1, peer_id=PEER, date=NOW, message=message, media=media)


def _photo(*sizes):
    return types.Photo(id=1, access_hash=1, file_reference=b"", date=NOW, sizes=list(sizes), dc_id=1)


def _doc(*attributes, mime="application/octet-stream"):
    return types.MessageMediaDocument(document=types.Document(
        id=1, access_hash=1, file_reference=b"", date=NOW, mime_type=mime, size=1,
        dc_id=1, attributes=list(attributes)))


def _video(**kw):
    return types.DocumentAttributeVideo(duration=1, w=1, h=1, **kw)


def test_media_labels():
    assert _media_label(_msg(message="hi")) is None
    assert _media_label(_msg(types.MessageMediaPhoto(photo=_photo()))) == "photo"
    assert _media_label(_msg(_doc(types.DocumentAttributeSticker(alt="x", stickerset=types.InputStickerSetEmpty())))) == "sticker"
    assert _media_label(_msg(_doc(_video(), types.DocumentAttributeAnimated(), mime="video/mp4"))) == "gif"
    assert _media_label(_msg(_doc(_video(round_message=True), mime="video/mp4"))) == "video message"
    assert _media_label(_msg(_doc(_video(), mime="video/mp4"))) == "video"
    assert _media_label(_msg(_doc(types.DocumentAttributeAudio(duration=1, voice=True), mime="audio/ogg"))) == "voice"
    assert _media_label(_msg(_doc(types.DocumentAttributeAudio(duration=1), mime="audio/mpeg"))) == "audio"
    assert _media_label(_msg(_doc(types.DocumentAttributeFilename("a.pdf")))) == "file"
    assert _media_label(_msg(types.MessageMediaGeo(geo=types.GeoPointEmpty()))) == "location"
    assert _media_label(_msg(action=types.MessageActionPinMessage())) == "service message"


def test_link_preview_is_not_an_attachment():
    preview = types.MessageMediaWebPage(webpage=types.WebPageEmpty(id=1))
    assert _media_label(_msg(preview, message="see https://x.org")) is None


def test_pick_photo_size_prefers_smallest_big_enough():
    small = types.PhotoSize(type="s", w=90, h=60, size=1)
    medium = types.PhotoSize(type="m", w=320, h=213, size=1)
    large = types.PhotoSize(type="x", w=800, h=533, size=1)
    stripped = types.PhotoStrippedSize(type="i", bytes=b"")
    assert _pick_photo_size(_photo(stripped, large, small, medium)) is medium
    assert _pick_photo_size(_photo(small)) is small


def test_message_photo_is_shrunk_to_fit_a_bubble():
    raw = io.BytesIO()
    Image.new("RGB", (800, 600), "red").save(raw, format="JPEG")
    with patch("telelite.photos.download_message_photo", return_value=raw.getvalue()):
        jpeg = photos.message_photo_jpeg("s", 5, 9)
    assert Image.open(io.BytesIO(jpeg)).size == (160, 120)
    with patch("telelite.photos.download_message_photo", return_value=None):
        assert photos.message_photo_jpeg("s", 5, 9) is None


MESSAGES = [
    {"id": 1, "out": False, "text": "", "media": "photo"},
    {"id": 2, "out": True, "text": "look", "media": "photo"},
    {"id": 3, "out": False, "text": "", "media": "sticker"},
    {"id": 4, "out": False, "text": "cool clip", "media": "video"},
    {"id": 5, "out": False, "text": "plain", "media": None},
]


def test_conversation_shows_photos_and_labels_other_media(client, session_token):
    token, _ = session_token
    client.set_cookie("telelite_token", token)
    with patch("telelite.web.get_messages", return_value=MESSAGES):
        html = client.get("/web/chats/5?name=Abebe").get_data(as_text=True)
    assert '<div class="msg"><img src="/web/chats/5/photos/1.jpg" alt="[photo]"></div>' in html
    assert '<img src="/web/chats/5/photos/2.jpg" alt="[photo]"><br>look</div>' in html
    assert '<div class="msg"><span class="media">[sticker]</span></div>' in html
    assert '<span class="media">[video]</span> cool clip</div>' in html
    assert '<div class="msg">plain</div>' in html


def test_photo_route(client, session_token):
    token, session_string = session_token
    with patch("telelite.web.message_photo_jpeg", return_value=b"jpegbytes") as mock_photo:
        assert client.get("/web/chats/5/photos/9.jpg").status_code == 302  # login first
        client.set_cookie("telelite_token", token)
        resp = client.get("/web/chats/5/photos/9.jpg")
    mock_photo.assert_called_once_with(session_string, 5, 9)
    assert resp.data == b"jpegbytes" and resp.mimetype == "image/jpeg"
    assert resp.headers["Cache-Control"].startswith("private")
    with patch("telelite.web.message_photo_jpeg", return_value=None):
        assert client.get("/web/chats/5/photos/9.jpg").status_code == 404


def test_api_messages_label_media_in_text(client, session_token):
    token, _ = session_token
    with patch("telelite.api.get_messages", return_value=MESSAGES):
        data = client.get("/chats/5/messages", headers={"Authorization": f"Bearer {token}"}).get_json()
    assert [m["text"] for m in data["messages"]] == ["[photo]", "look", "[sticker]", "cool clip", "plain"]


def _busy_jpeg(size=(800, 600)):
    """A photo-like image (noise over a gradient) that doesn't compress to
    nothing, so byte budgets actually bite."""
    import random
    rnd = random.Random(1)
    img = Image.new("RGB", size)
    img.putdata([
        ((x * 255 // size[0] + rnd.randint(0, 60)) % 256, (y * 255 // size[1]) % 256, rnd.randint(0, 255))
        for y in range(size[1]) for x in range(size[0])
    ])
    raw = io.BytesIO()
    img.save(raw, format="JPEG", quality=90)
    return raw.getvalue()


def test_fit_jpeg_keeps_aspect_and_never_enlarges():
    raw = _busy_jpeg()
    assert Image.open(io.BytesIO(photos.fit_jpeg(raw, 240, 300))).size == (240, 180)
    small = io.BytesIO()
    Image.new("RGB", (50, 40), "blue").save(small, format="JPEG")
    assert Image.open(io.BytesIO(photos.fit_jpeg(small.getvalue(), 240, 300))).size == (50, 40)


def test_fit_jpeg_meets_the_byte_budget_as_baseline():
    raw = _busy_jpeg()
    roomy = photos.fit_jpeg(raw, 240, 300, max_bytes=60000)
    assert Image.open(io.BytesIO(roomy)).size == (240, 180)
    tight = photos.fit_jpeg(raw, 240, 300, max_bytes=1400)
    assert len(tight) <= 1400
    img = Image.open(io.BytesIO(tight))
    assert img.size[0] < 240  # had to shrink, not just drop quality
    assert not img.info.get("progressive") and not img.info.get("progression")
    assert "exif" not in img.info and "icc_profile" not in img.info


def test_api_photo_route(client, session_token):
    token, session_string = session_token
    headers = {"Authorization": f"Bearer {token}"}
    with patch("telelite.api.message_photo_fitted", return_value=b"jpegbytes") as mock_photo:
        resp = client.get("/chats/5/messages/9/photo?w=240&h=9999&max_bytes=10", headers=headers)
        assert resp.data == b"jpegbytes" and resp.mimetype == "image/jpeg"
        assert resp.headers["Cache-Control"].startswith("private")
        # sides capped at 640, the budget raised to the 1000-byte floor
        mock_photo.assert_called_once_with(session_string, 5, 9, 240, 640, 1000)
        client.get("/chats/5/messages/9/photo", headers=headers)
        assert mock_photo.call_args.args[3:] == (160, 200, None)
    with patch("telelite.api.message_photo_fitted", return_value=None):
        resp = client.get("/chats/5/messages/9/photo", headers=headers)
    assert resp.status_code == 404 and resp.get_json()["error"] == "not_found"
    assert client.get("/chats/5/messages/9/photo").status_code == 401


def test_api_photo_fetches_the_smallest_size_covering_the_box():
    with patch("telelite.photos.download_message_photo", return_value=_busy_jpeg()) as dl:
        photos.message_photo_fitted("s", 5, 9, 240, 300, 7000)
    dl.assert_called_once_with("s", 5, 9, min_px=300)


def _from(out=False, is_group=True, sender=None):
    return SimpleNamespace(out=out, is_group=is_group, sender=sender)


def test_sender_name_only_for_others_in_groups():
    abebe = types.User(id=7, first_name="Abebe", last_name="Kebede")
    assert _sender_name(_from(sender=abebe)) == "Abebe Kebede"
    assert _sender_name(_from(sender=types.User(id=8, first_name="ሃና"))) == "ሃና"
    assert _sender_name(_from(out=True, sender=abebe)) is None  # the owner's own
    assert _sender_name(_from(is_group=False, sender=abebe)) is None  # private chat, channel
    assert _sender_name(_from(sender=None)) is None
    assert _sender_name(_from(sender=types.User(id=9, deleted=True))) is None  # no name left
    # an anonymous admin posts as the group itself
    group = types.Channel(id=5, title="Study group", photo=None, date=NOW, megagroup=True)
    assert _sender_name(_from(sender=group)) == "Study group"
    long = types.User(id=10, first_name="A" * 40, last_name="B")
    assert _sender_name(_from(sender=long)) == "A" * 32
