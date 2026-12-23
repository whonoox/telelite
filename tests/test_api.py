import pytest
from unittest.mock import patch

from telelite import config, db
from telelite.telegram_client import TeleliteError
from .conftest import auth_header


# ---- login/request ----


def test_login_request_missing_phone_number(client):
    resp = client.post("/login/request", json={})
    assert resp.status_code == 400
    assert resp.get_json()["error"] == "invalid_request"


def test_login_request_success(client):
    with patch("telelite.api.send_code") as mock_send_code:
        mock_send_code.return_value = ("session-string", "phone-code-hash")
        resp = client.post("/login/request", json={"phone_number": "+10000000000"})
    assert resp.status_code == 200
    data = resp.get_json()
    assert "pending_id" in data
    assert db.get_pending_login(data["pending_id"]) is not None


def test_login_request_telegram_error(client):
    with patch("telelite.api.send_code") as mock_send_code:
        mock_send_code.side_effect = TeleliteError("Invalid phone number.", code="invalid_phone")
        resp = client.post("/login/request", json={"phone_number": "bad"})
    assert resp.status_code == 400
    data = resp.get_json()
    assert data["error"] == "invalid_phone"
    assert data["message"] == "Invalid phone number."


def test_login_request_flood_wait_returns_429(client):
    with patch("telelite.api.send_code") as mock_send_code:
        mock_send_code.side_effect = TeleliteError(
            "Rate limited by Telegram, please wait.", code="flood_wait", retry_after=30
        )
        resp = client.post("/login/request", json={"phone_number": "+10000000000"})
    assert resp.status_code == 429
    data = resp.get_json()
    assert data["error"] == "flood_wait"
    assert data["retry_after"] == 30


# ---- login/verify ----


def test_login_verify_missing_fields(client):
    resp = client.post("/login/verify", json={})
    assert resp.status_code == 400
    assert resp.get_json()["error"] == "invalid_request"


def test_login_verify_unknown_pending_id(client):
    resp = client.post("/login/verify", json={"pending_id": "nope", "code": "12345"})
    assert resp.status_code == 400
    assert resp.get_json()["error"] == "login_expired"


def test_login_verify_success_creates_session(client):
    with patch("telelite.api.send_code") as mock_send_code:
        mock_send_code.return_value = ("session-string", "phone-code-hash")
        resp = client.post("/login/request", json={"phone_number": "+10000000000"})
    pending_id = resp.get_json()["pending_id"]

    with patch("telelite.api.verify_code") as mock_verify:
        mock_verify.return_value = ("new-session-string", 12345)
        resp = client.post("/login/verify", json={"pending_id": pending_id, "code": "54321"})
    assert resp.status_code == 200
    token = resp.get_json()["token"]
    assert db.get_session(token) is not None
    assert db.get_pending_login(pending_id) is None  # consumed


def test_login_verify_needs_password(client):
    with patch("telelite.api.send_code") as mock_send_code:
        mock_send_code.return_value = ("session-string", "phone-code-hash")
        resp = client.post("/login/request", json={"phone_number": "+10000000000"})
    pending_id = resp.get_json()["pending_id"]

    with patch("telelite.api.verify_code") as mock_verify:
        mock_verify.side_effect = TeleliteError("2FA password required.", code="needs_password")
        resp = client.post("/login/verify", json={"pending_id": pending_id, "code": "54321"})
    assert resp.status_code == 400
    assert resp.get_json()["error"] == "needs_password"


# ---- auth guard ----


def test_chats_requires_auth(client):
    resp = client.get("/chats")
    assert resp.status_code == 401
    assert resp.get_json()["error"] == "not_authenticated"


def test_chats_rejects_unknown_token_as_not_authenticated(client):
    resp = client.get("/chats", headers=auth_header("not-a-real-token"))
    assert resp.status_code == 401
    assert resp.get_json()["error"] == "not_authenticated"


def _expire(token):
    from datetime import timedelta
    with db._connect() as conn:  # noqa: SLF001
        conn.execute(
            "UPDATE sessions SET expires_at = ? WHERE token = ?",
            (db._iso(db._now() - timedelta(hours=1)), token),
        )


def test_chats_timed_out_token_is_session_expired(client, session_token):
    token, _ = session_token
    _expire(token)
    resp = client.get("/chats", headers=auth_header(token))
    assert resp.status_code == 401
    assert resp.get_json()["error"] == "session_expired"
    # and it stays "expired" on later requests, after the row is gone
    resp = client.get("/chats", headers=auth_header(token))
    assert resp.get_json()["error"] == "session_expired"


def _guess(client, n, addr="203.0.113.7"):
    for i in range(n):
        resp = client.get(
            "/chats", headers=auth_header(f"guess-{addr}-{i}"),
            environ_base={"REMOTE_ADDR": addr},
        )
    return resp


def test_wrong_tokens_lock_that_address_out(client, session_token, monkeypatch):
    monkeypatch.setattr(config, "AUTH_FAIL_IP_LIMIT", 3)
    token, _ = session_token
    assert _guess(client, 3).status_code == 401
    resp = _guess(client, 1)
    assert resp.status_code == 429
    body = resp.get_json()
    assert body["error"] == "too_many_attempts"
    assert 0 < body["retry_after"] <= config.AUTH_FAIL_IP_WINDOW_MINUTES * 60
    assert resp.headers["Retry-After"] == str(body["retry_after"])
    # even a good token isn't checked from there: that would reveal the right guess
    locked = client.get(
        "/chats", headers=auth_header(token), environ_base={"REMOTE_ADDR": "203.0.113.7"}
    )
    assert locked.status_code == 429
    # another address is unaffected
    with patch("telelite.api.list_dialogs", return_value=[]):
        ok = client.get(
            "/chats", headers=auth_header(token), environ_base={"REMOTE_ADDR": "198.51.100.1"}
        )
    assert ok.status_code == 200


def test_wrong_tokens_from_many_addresses_lock_everyone(client, monkeypatch):
    monkeypatch.setattr(config, "AUTH_FAIL_GLOBAL_LIMIT", 4)
    for i in range(4):
        assert _guess(client, 1, addr=f"192.0.2.{i}").status_code == 401
    assert _guess(client, 1, addr="192.0.2.99").status_code == 429


def test_lockout_ends_when_failures_age_out(client, monkeypatch):
    from datetime import timedelta
    monkeypatch.setattr(config, "AUTH_FAIL_IP_LIMIT", 2)
    _guess(client, 2)
    assert _guess(client, 1).status_code == 429
    with db._connect() as conn:  # noqa: SLF001
        old = db._iso(db._now() - timedelta(minutes=config.AUTH_FAIL_IP_WINDOW_MINUTES + 1))
        conn.execute("UPDATE auth_failures SET failed_at = ?", (old,))
    assert _guess(client, 1).status_code == 401


def test_expired_and_missing_tokens_dont_count_as_guesses(client, session_token, monkeypatch):
    monkeypatch.setattr(config, "AUTH_FAIL_IP_LIMIT", 1)
    token, _ = session_token
    _expire(token)
    for _ in range(3):
        assert client.get("/chats", headers=auth_header(token)).get_json()["error"] == "session_expired"
        assert client.get("/chats").get_json()["error"] == "not_authenticated"
    assert _guess(client, 1, addr="127.0.0.1").status_code == 401


def test_web_lockout_says_how_long_to_wait(client, monkeypatch):
    monkeypatch.setattr(config, "AUTH_FAIL_IP_LIMIT", 1)
    _guess(client, 1, addr="127.0.0.1")
    client.set_cookie("telelite_token", "another-guess")
    resp = client.get("/web/chats", follow_redirects=True)
    assert b"Too many wrong logins" in resp.data


def test_auth_accepts_cookie_as_well_as_bearer(client, session_token):
    token, _ = session_token
    with patch("telelite.api.list_dialogs") as mock_dialogs:
        mock_dialogs.return_value = []
        client.set_cookie("telelite_token", token)
        resp = client.get("/chats")
    assert resp.status_code == 200


# ---- chats ----


def test_chats_success_passes_through_can_reply(client, session_token):
    token, _ = session_token
    with patch("telelite.api.list_dialogs") as mock_dialogs:
        mock_dialogs.return_value = [
            {
                "chat_id": 1,
                "name": "Regular Chat",
                "unread_count": 2,
                "last_message": "hi",
                "last_message_date": None,
                "can_reply": True,
            },
            {
                "chat_id": 2,
                "name": "Broadcast Channel",
                "unread_count": 0,
                "last_message": None,
                "last_message_date": None,
                "can_reply": False,
            },
        ]
        resp = client.get("/chats", headers=auth_header(token))
    assert resp.status_code == 200
    chats = resp.get_json()["chats"]
    assert chats[0]["can_reply"] is True
    assert chats[1]["can_reply"] is False


def test_chats_default_limit_is_50(client, session_token):
    token, _ = session_token
    with patch("telelite.api.list_dialogs") as mock_dialogs:
        mock_dialogs.return_value = []
        client.get("/chats", headers=auth_header(token))
    assert mock_dialogs.call_args.kwargs["limit"] == 50


def test_chats_limit_is_passed_and_clamped(client, session_token):
    token, _ = session_token
    with patch("telelite.api.list_dialogs") as mock_dialogs:
        mock_dialogs.return_value = []
        client.get("/chats?limit=20", headers=auth_header(token))
        assert mock_dialogs.call_args.kwargs["limit"] == 20
        client.get("/chats?limit=999", headers=auth_header(token))
        assert mock_dialogs.call_args.kwargs["limit"] == 50
        client.get("/chats?limit=0", headers=auth_header(token))
        assert mock_dialogs.call_args.kwargs["limit"] == 1


def _sections():
    def chat(i, unread=0):
        return {
            "chat_id": i, "name": f"Chat {i}", "unread_count": unread, "can_reply": True,
            "has_photo": False, "kind": "contact", "unread": bool(unread), "muted": False,
            "archived": False, "date": None,
        }
    return [
        {"id": 0, "title": "All chats", "unread": 1, "total": 3,
         "chats": [chat(1, unread=2), chat(2), chat(3)]},
        {"id": 2, "title": "Work", "unread": 0, "total": 1, "chats": [chat(3)]},
    ]


def test_chats_folder_gives_tabs_and_that_folders_chats(client, session_token):
    token, _ = session_token
    with patch("telelite.api.load_chat_list") as mock_load:
        mock_load.return_value = _sections()
        resp = client.get("/chats?folder=2", headers=auth_header(token))
    assert resp.status_code == 200
    data = resp.get_json()
    assert data["folder"] == 2
    assert data["folders"] == [
        {"id": 0, "title": "All chats", "unread": 1},
        {"id": 2, "title": "Work", "unread": 0},
    ]
    assert [c["chat_id"] for c in data["chats"]] == [3]
    # only the fields a /chats reply always has, not the folder-rule extras
    assert set(data["chats"][0]) == {"chat_id", "name", "unread_count", "can_reply", "has_photo"}


def test_chats_folder_respects_limit(client, session_token):
    token, _ = session_token
    with patch("telelite.api.load_chat_list") as mock_load:
        mock_load.return_value = _sections()
        data = client.get("/chats?folder=0&limit=2", headers=auth_header(token)).get_json()
    assert [c["chat_id"] for c in data["chats"]] == [1, 2]


def test_chats_folder_pages_with_offset_and_says_if_more(client, session_token):
    token, _ = session_token
    with patch("telelite.api.load_chat_list") as mock_load:
        mock_load.return_value = _sections()
        first = client.get("/chats?folder=0&limit=2", headers=auth_header(token)).get_json()
        rest = client.get("/chats?folder=0&limit=2&offset=2", headers=auth_header(token)).get_json()
        past = client.get("/chats?folder=0&limit=2&offset=9", headers=auth_header(token)).get_json()
    assert [c["chat_id"] for c in first["chats"]] == [1, 2] and first["more"] is True
    assert [c["chat_id"] for c in rest["chats"]] == [3] and rest["more"] is False
    assert past["chats"] == [] and past["more"] is False
    assert rest["folders"] == first["folders"]  # the tabs come with every page


def test_chats_folder_max_bytes_leaves_chats_off_the_end(client, session_token):
    token, _ = session_token
    sections = _sections()
    sections[0]["chats"] = [dict(sections[0]["chats"][0], chat_id=i, name="አበበ " * 20) for i in range(1, 41)]
    with patch("telelite.api.load_chat_list") as mock_load:
        mock_load.return_value = sections
        whole = client.get("/chats?folder=0&limit=20", headers=auth_header(token))
        resp = client.get("/chats?folder=0&limit=20&max_bytes=3000", headers=auth_header(token))
        nxt = client.get("/chats?folder=0&limit=20&max_bytes=3000&offset=%d" % len(resp.get_json()["chats"]),
                         headers=auth_header(token))
    assert len(whole.get_data()) > 3000 and len(whole.get_json()["chats"]) == 20
    data = resp.get_json()
    assert len(resp.get_data()) <= 3000
    assert 1 < len(data["chats"]) < 20 and data["more"] is True
    ids = [c["chat_id"] for c in data["chats"]]
    assert ids == list(range(1, len(ids) + 1))  # from the start, in order
    assert nxt.get_json()["chats"][0]["chat_id"] == len(ids) + 1  # and the next page carries on


def test_chats_unknown_folder_falls_back_to_all_chats(client, session_token):
    token, _ = session_token
    with patch("telelite.api.load_chat_list") as mock_load:
        mock_load.return_value = _sections()
        data = client.get("/chats?folder=99", headers=auth_header(token)).get_json()
    assert data["folder"] == 0
    assert len(data["chats"]) == 3


def _msgs(n, text="hello there"):
    return [{"id": i, "out": i % 2 == 0, "text": f"{text} {i}", "media": None} for i in range(1, n + 1)]


def test_messages_max_bytes_keeps_newest_that_fit(client, session_token):
    token, _ = session_token
    with patch("telelite.api.get_messages") as mock_get:
        mock_get.return_value = _msgs(20)
        resp = client.get("/chats/1/messages?limit=20&max_bytes=400", headers=auth_header(token))
    assert len(resp.get_data()) <= 400
    ids = [m["id"] for m in resp.get_json()["messages"]]
    assert ids == list(range(ids[0], 21))  # a run ending with the newest
    assert 1 < len(ids) < 20
    assert resp.get_json()["older"] is True  # some were left out


def test_messages_max_bytes_says_whether_older_ones_exist(client, session_token):
    token, _ = session_token
    with patch("telelite.api.get_messages") as mock_get:
        mock_get.return_value = _msgs(5)
        few = client.get("/chats/1/messages?limit=20&max_bytes=7000", headers=auth_header(token)).get_json()
        mock_get.return_value = _msgs(20)
        full = client.get("/chats/1/messages?limit=20&max_bytes=7000", headers=auth_header(token)).get_json()
        mock_get.return_value = []
        none = client.get("/chats/1/messages?limit=20&max_bytes=7000&before_id=1", headers=auth_header(token)).get_json()
    assert few["older"] is False and len(few["messages"]) == 5  # fewer than asked for: the chat's start
    assert full["older"] is True and len(full["messages"]) == 20  # a full page: likely more before it
    assert none == {"messages": [], "older": False}


def test_messages_max_bytes_cuts_one_huge_message(client, session_token):
    token, _ = session_token
    with patch("telelite.api.get_messages") as mock_get:
        mock_get.return_value = _msgs(3, text="አበበ " * 400)  # Amharic: 6 bytes a letter as \u escapes
        resp = client.get("/chats/1/messages?max_bytes=1000", headers=auth_header(token))
    assert len(resp.get_data()) <= 1000
    (m,) = resp.get_json()["messages"]
    assert m["id"] == 3 and m["cut"] is True and m["text"].endswith("...")
    assert resp.get_json()["older"] is True
    assert len(resp.get_data()) > 900  # uses the room it has


def test_messages_without_max_bytes_unchanged(client, session_token):
    token, _ = session_token
    with patch("telelite.api.get_messages") as mock_get:
        mock_get.return_value = _msgs(20)
        data = client.get("/chats/1/messages", headers=auth_header(token)).get_json()
    assert len(data["messages"]) == 20 and not any("cut" in m for m in data["messages"])
    assert set(data) == {"messages"}  # nothing new for clients that don't ask


def test_post_message_reads_json_without_content_type(client, session_token):
    token, _ = session_token
    with patch("telelite.api.send_message") as mock_send:
        mock_send.return_value = {"id": 7, "date": None}
        resp = client.post(
            "/chats/-100123/messages", data='{"text": "selam"}', headers=auth_header(token)
        )
    assert resp.status_code == 200
    assert resp.get_json()["message"]["id"] == 7
    assert mock_send.call_args.args[1:] == (-100123, "selam")


def test_post_message_non_object_body_is_rejected(client, session_token):
    token, _ = session_token
    resp = client.post("/chats/1/messages", data='["x"]', headers=auth_header(token))
    assert resp.status_code == 400


def test_chats_folder_error_is_reported(client, session_token):
    token, _ = session_token
    with patch("telelite.api.load_chat_list") as mock_load:
        mock_load.side_effect = TeleliteError("Rate limited", code="flood_wait", retry_after=5)
        resp = client.get("/chats?folder=0", headers=auth_header(token))
    assert resp.status_code == 429


def test_list_dialogs_passes_limit_to_telegram():
    import asyncio
    from unittest.mock import AsyncMock
    from telelite.telegram_client import _list_dialogs

    mock_client = AsyncMock()
    mock_client.get_dialogs.return_value = []
    asyncio.run(_list_dialogs(mock_client, 20))
    mock_client.get_dialogs.assert_awaited_once_with(limit=20)


def test_list_dialogs_can_reply_self_owned_channel():
    import pytest
    from unittest.mock import AsyncMock, MagicMock
    from telelite.telegram_client import _list_dialogs

    class DummyEntity:
        def __init__(self, title, broadcast=False, creator=False, admin_rights=None):
            self.title = title
            self.broadcast = broadcast
            self.creator = creator
            self.admin_rights = admin_rights

    class DummyDialog:
        def __init__(self, id, name, entity, unread_count=0):
            self.id = id
            self.name = name
            self.entity = entity
            self.unread_count = unread_count

    d1 = DummyDialog(1, "Regular Chat", DummyEntity("Regular Chat", broadcast=False))
    d2 = DummyDialog(2, "Other Channel", DummyEntity("Other Channel", broadcast=True, creator=False))
    d3 = DummyDialog(3, "Self Channel", DummyEntity("Self Channel", broadcast=True, creator=True))
    
    admin_rights = MagicMock()
    admin_rights.post_messages = True
    d4 = DummyDialog(4, "Admin Channel", DummyEntity("Admin Channel", broadcast=True, creator=False, admin_rights=admin_rights))

    mock_client = AsyncMock()
    mock_client.get_dialogs.return_value = [d1, d2, d3, d4]

    result = pytest.Stash() if False else None
    import asyncio
    res = asyncio.run(_list_dialogs(mock_client))
    assert res[0]["can_reply"] is True
    assert res[1]["can_reply"] is False
    assert res[2]["can_reply"] is True
    assert res[3]["can_reply"] is True


# ---- messages ----


def test_get_messages_rejects_non_integer_chat_id(client, session_token):
    token, _ = session_token
    resp = client.get("/chats/not-a-number/messages", headers=auth_header(token))
    assert resp.status_code == 400
    assert resp.get_json()["error"] == "invalid_request"


def test_get_messages_passes_pagination_params(client, session_token):
    token, _ = session_token
    with patch("telelite.api.get_messages") as mock_get_messages:
        mock_get_messages.return_value = []
        resp = client.get(
            "/chats/123/messages?limit=10&before_id=555", headers=auth_header(token)
        )
    assert resp.status_code == 200
    args, kwargs = mock_get_messages.call_args
    assert kwargs["before_id"] == 555
    assert kwargs["limit"] == 10


def test_get_messages_asks_for_senders_only_on_request(client, session_token):
    token, _ = session_token
    with patch("telelite.api.get_messages") as mock_get_messages:
        mock_get_messages.return_value = [
            {"id": 1, "out": False, "text": "hi", "media": None, "from": "Abebe Kebede"}
        ]
        plain = client.get("/chats/123/messages", headers=auth_header(token))
        assert mock_get_messages.call_args.kwargs["senders"] is False
        tagged = client.get("/chats/123/messages?senders=1&max_bytes=7000", headers=auth_header(token))
        assert mock_get_messages.call_args.kwargs["senders"] is True
    assert plain.status_code == 200
    assert tagged.get_json()["messages"][0]["from"] == "Abebe Kebede"


def test_get_messages_clamps_limit_to_50(client, session_token):
    token, _ = session_token
    with patch("telelite.api.get_messages") as mock_get_messages:
        mock_get_messages.return_value = []
        client.get("/chats/123/messages?limit=999", headers=auth_header(token))
    _, kwargs = mock_get_messages.call_args
    assert kwargs["limit"] == 50


def test_post_message_requires_text(client, session_token):
    token, _ = session_token
    resp = client.post("/chats/123/messages", json={}, headers=auth_header(token))
    assert resp.status_code == 400
    assert resp.get_json()["error"] == "invalid_request"


def test_post_message_success(client, session_token):
    token, _ = session_token
    with patch("telelite.api.send_message") as mock_send:
        mock_send.return_value = {"id": 42, "date": "2026-01-01T00:00:00+00:00"}
        resp = client.post(
            "/chats/123/messages", json={"text": "hello"}, headers=auth_header(token)
        )
    assert resp.status_code == 200
    assert resp.get_json()["message"]["id"] == 42


def test_post_message_plain_has_no_reply_to(client, session_token):
    token, session_string = session_token
    with patch("telelite.api.send_message") as mock_send:
        mock_send.return_value = {"id": 42, "date": None}
        client.post("/chats/123/messages", json={"text": "hello"}, headers=auth_header(token))
    mock_send.assert_called_once_with(session_string, 123, "hello", reply_to=None)


def test_post_message_as_a_reply(client, session_token):
    token, session_string = session_token
    with patch("telelite.api.send_message") as mock_send:
        mock_send.return_value = {"id": 43, "date": None}
        resp = client.post(
            "/chats/-100123/messages", data='{"text":"yes","reply_to":777}', headers=auth_header(token)
        )
    assert resp.status_code == 200 and resp.get_json()["message"]["id"] == 43
    mock_send.assert_called_once_with(session_string, -100123, "yes", reply_to=777)


@pytest.mark.parametrize("bad", ["777", 0, -5, True, 1.5, [1]])
def test_post_message_rejects_a_bad_reply_to(client, session_token, bad):
    token, _ = session_token
    with patch("telelite.api.send_message") as mock_send:
        resp = client.post(
            "/chats/123/messages", json={"text": "yes", "reply_to": bad}, headers=auth_header(token)
        )
    assert resp.status_code == 400 and resp.get_json()["error"] == "invalid_request"
    mock_send.assert_not_called()


def test_forward_message(client, session_token):
    token, session_string = session_token
    with patch("telelite.api.forward_message") as mock_forward:
        mock_forward.return_value = {"id": 9, "date": "2026-01-01T00:00:00+00:00"}
        # as the phone sends it: no Content-Type, the id as a bare number
        resp = client.post(
            "/chats/-100123/messages/555/forward", data='{"to_chat_id":-100777}', headers=auth_header(token)
        )
    assert resp.status_code == 200 and resp.get_json()["message"]["id"] == 9
    mock_forward.assert_called_once_with(session_string, -100123, 555, -100777)


def test_forward_message_needs_auth_and_a_target(client, session_token):
    token, _ = session_token
    assert client.post("/chats/1/messages/5/forward", json={"to_chat_id": 2}).status_code == 401
    with patch("telelite.api.forward_message") as mock_forward:
        for body in ({}, {"to_chat_id": "abc"}, {"to_chat_id": None}, {"to_chat_id": True}, [5]):
            resp = client.post("/chats/1/messages/5/forward", json=body, headers=auth_header(token))
            assert resp.status_code == 400 and resp.get_json()["error"] == "invalid_request"
        resp = client.post("/chats/x/messages/5/forward", json={"to_chat_id": 2}, headers=auth_header(token))
        assert resp.status_code == 400
    mock_forward.assert_not_called()


def test_forward_message_reports_telegrams_refusal(client, session_token):
    from telelite.telegram_client import TeleliteError

    token, _ = session_token
    with patch("telelite.api.forward_message") as mock_forward:
        mock_forward.side_effect = TeleliteError("That chat does not allow forwarding.", code="forward_restricted")
        resp = client.post("/chats/1/messages/5/forward", json={"to_chat_id": 2}, headers=auth_header(token))
        assert resp.status_code == 400 and resp.get_json()["error"] == "forward_restricted"
        mock_forward.side_effect = TeleliteError("That message is no longer there.", code="not_found")
        resp = client.post("/chats/1/messages/5/forward", json={"to_chat_id": 2}, headers=auth_header(token))
        assert resp.status_code == 404 and resp.get_json()["error"] == "not_found"
        mock_forward.side_effect = TeleliteError("wait", code="flood_wait", retry_after=30)
        resp = client.post("/chats/1/messages/5/forward", json={"to_chat_id": 2}, headers=auth_header(token))
        assert resp.status_code == 429 and resp.get_json()["retry_after"] == 30


def test_forward_and_reply_reach_telegram_the_right_way():
    import asyncio
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from telelite.telegram_client import TeleliteError, _forward_message, _send_message

    sent = SimpleNamespace(id=77, date=None)
    tg = SimpleNamespace(
        get_input_entity=AsyncMock(side_effect=lambda chat_id: f"peer{chat_id}"),
        forward_messages=AsyncMock(return_value=sent),
        send_message=AsyncMock(return_value=sent),
    )
    assert asyncio.run(_forward_message(tg, 1, 555, 2)) == {"id": 77, "date": None}
    tg.forward_messages.assert_awaited_once_with("peer2", 555, "peer1")
    assert asyncio.run(_send_message(tg, 1, "yes", 555)) == {"id": 77, "date": None}
    tg.send_message.assert_awaited_once_with("peer1", "yes", reply_to=555)
    tg.forward_messages = AsyncMock(return_value=None)  # the message is gone
    with pytest.raises(TeleliteError) as e:
        asyncio.run(_forward_message(tg, 1, 555, 2))
    assert e.value.code == "not_found"


def test_forward_message_gives_short_reasons_for_telegrams_refusals():
    from telethon.errors import ChatForwardsRestrictedError, ChatWriteForbiddenError, MessageIdInvalidError

    from telelite.telegram_client import TeleliteError, forward_message

    for error, code in (
        (ChatForwardsRestrictedError(None), "forward_restricted"),
        (ChatWriteForbiddenError(None), "chat_write_forbidden"),
        (MessageIdInvalidError(None), "not_found"),
        (RuntimeError("boom"), "telegram_error"),
    ):
        with patch("telelite.telegram_client._run", side_effect=error), patch(
            "telelite.telegram_client._with_client", new=lambda *a: None
        ):
            with pytest.raises(TeleliteError) as e:
                forward_message("session", 1, 5, 2)
        assert e.value.code == code and len(str(e.value)) < 40


# ---- avatar ----


def test_avatar_requires_auth(client):
    resp = client.get("/chats/123/avatar")
    assert resp.status_code == 401


def test_avatar_rejects_non_integer_chat_id(client, session_token):
    token, _ = session_token
    resp = client.get("/chats/not-an-id/avatar", headers=auth_header(token))
    assert resp.status_code == 400


def test_avatar_404_when_no_photo(client, session_token):
    token, _ = session_token
    with patch("telelite.api.get_avatar_thumbnail") as mock_thumb:
        mock_thumb.return_value = None
        resp = client.get("/chats/123/avatar", headers=auth_header(token))
    assert resp.status_code == 404


def test_avatar_returns_jpeg_by_default(client, session_token):
    token, _ = session_token
    with patch("telelite.api.get_avatar_thumbnail") as mock_thumb:
        mock_thumb.return_value = b"fake-jpeg-bytes"
        resp = client.get("/chats/123/avatar", headers=auth_header(token))
    assert resp.status_code == 200
    assert resp.mimetype == "image/jpeg"
    assert resp.data == b"fake-jpeg-bytes"
    mock_thumb.assert_called_once_with("fake-telethon-session-string", 999999, 123, fmt="jpeg")


def test_avatar_supports_png_for_j2me(client, session_token):
    token, _ = session_token
    with patch("telelite.api.get_avatar_thumbnail") as mock_thumb:
        mock_thumb.return_value = b"fake-png-bytes"
        resp = client.get("/chats/123/avatar?fmt=png", headers=auth_header(token))
    assert resp.status_code == 200
    assert resp.mimetype == "image/png"
    mock_thumb.assert_called_once_with("fake-telethon-session-string", 999999, 123, fmt="png")


def test_avatar_flood_wait_returns_429(client, session_token):
    token, _ = session_token
    with patch("telelite.api.get_avatar_thumbnail") as mock_thumb:
        mock_thumb.side_effect = TeleliteError("Rate limited.", code="flood_wait", retry_after=5)
        resp = client.get("/chats/123/avatar", headers=auth_header(token))
    assert resp.status_code == 429


# ---- avatar batch (J2ME) ----


def test_avatar_batch_requires_auth(client):
    resp = client.get("/chats/avatars?ids=1,2")
    assert resp.status_code == 401


def test_avatar_batch_requires_ids(client, session_token):
    token, _ = session_token
    resp = client.get("/chats/avatars", headers=auth_header(token))
    assert resp.status_code == 400


def test_avatar_batch_rejects_non_integer_id(client, session_token):
    token, _ = session_token
    resp = client.get("/chats/avatars?ids=1,not-a-number", headers=auth_header(token))
    assert resp.status_code == 400


def test_avatar_batch_rejects_too_many_ids(client, session_token):
    token, _ = session_token
    ids = ",".join(str(i) for i in range(51))
    resp = client.get(f"/chats/avatars?ids={ids}", headers=auth_header(token))
    assert resp.status_code == 400


def test_avatar_batch_frames_mixed_results(client, session_token):
    token, _ = session_token
    with patch("telelite.api.get_avatar_thumbnails") as mock_thumb:
        mock_thumb.return_value = {1: None, 2: b"abc", 3: None}
        resp = client.get("/chats/avatars?ids=1,2,3", headers=auth_header(token))
    assert resp.status_code == 200
    assert resp.mimetype == "application/octet-stream"
    # flag byte 0 (no photo), flag byte 1 + 4-byte length (3) + b"abc", flag byte 0
    assert resp.data == b"\x00" + b"\x01" + b"\x00\x00\x00\x03" + b"abc" + b"\x00"
    mock_thumb.assert_called_once_with("fake-telethon-session-string", 999999, [1, 2, 3], fmt="jpeg")


def test_avatar_batch_stops_early_on_flood_wait(client, session_token):
    token, _ = session_token
    with patch("telelite.api.get_avatar_thumbnails") as mock_thumb:
        # Partial dict: the batch function stopped at chat 1 (flood_wait),
        # so chats 2 and 3 were never fetched. The endpoint must render
        # them as no-photo and must not make any further Telegram calls.
        mock_thumb.return_value = {1: None}
        resp = client.get("/chats/avatars?ids=1,2,3", headers=auth_header(token))
    assert resp.status_code == 200
    assert resp.data == b"\x00\x00\x00"  # all three marked as no-photo
    mock_thumb.assert_called_once_with("fake-telethon-session-string", 999999, [1, 2, 3], fmt="jpeg")


def test_avatar_batch_default_and_png_format(client, session_token):
    token, _ = session_token
    with patch("telelite.api.get_avatar_thumbnails") as mock_thumb:
        mock_thumb.return_value = {1: b"x"}
        client.get("/chats/avatars?ids=1", headers=auth_header(token))
        mock_thumb.assert_called_with("fake-telethon-session-string", 999999, [1], fmt="jpeg")

        client.get("/chats/avatars?ids=1&fmt=png", headers=auth_header(token))
        mock_thumb.assert_called_with("fake-telethon-session-string", 999999, [1], fmt="png")


# ---- logout ----


def test_logout_deletes_session_and_clears_cookie(client, session_token):
    token, _ = session_token
    with patch("telelite.api.log_out") as mock_log_out:
        resp = client.post("/logout", headers=auth_header(token))
    assert resp.status_code == 200
    assert resp.get_json()["ok"] is True
    assert db.get_session(token) is None
    mock_log_out.assert_called_once()


def test_cors_open_for_api_but_not_web(client):
    origin = {"Origin": "https://evil.example"}
    assert "Access-Control-Allow-Origin" in client.get("/chats", headers=origin).headers
    assert "Access-Control-Allow-Credentials" not in client.get("/chats", headers=origin).headers
    assert "Access-Control-Allow-Origin" not in client.get("/web/login", headers=origin).headers


def test_saved_messages_summary_hides_own_name_and_photo():
    from types import SimpleNamespace
    from telelite.telegram_client import _dialog_summary

    me = SimpleNamespace(is_self=True, photo=object())
    d = SimpleNamespace(id=99, name="My Name", entity=me, unread_count=0)
    s = _dialog_summary(d)
    assert s["name"] == "Saved Messages" and s["has_photo"] is False and s["is_self"] is True
