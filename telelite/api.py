import secrets
import struct
from functools import wraps

from flask import Blueprint, Response, g, jsonify, request

from . import config, crypto, db
from .avatars import get_avatar_thumbnail, get_avatar_thumbnails
from .photos import message_photo_fitted
from .telegram_client import (
    TeleliteError,
    forward_message,
    get_messages,
    list_dialogs,
    load_chat_list,
    log_out,
    send_code,
    send_message,
    verify_code,
)
from .utils import client_ip, cookie_is_secure, parse_chat_id

bp = Blueprint("api", __name__)

COOKIE_NAME = config.COOKIE_NAME

# Matches the dialog cap in telegram_client._list_dialogs -- a batch can
# never need to cover more chats than a single /chats response can return.
MAX_BATCH_AVATAR_IDS = 50


def _get_token():
    header = request.headers.get("Authorization", "")
    if header.startswith("Bearer "):
        return header[len("Bearer "):]
    return request.cookies.get(COOKIE_NAME)


def require_auth(fn):
    @wraps(fn)
    def wrapper(*args, **kwargs):
        token = _get_token()
        if not token:
            return jsonify(error="not_authenticated"), 401
        # "session_expired" only for a token that really was a session once;
        # anything else (a typo, a phone token unlocked with the wrong PIN)
        # was never valid, and too many of those lock token checks for a while.
        session_row, problem, retry_after = db.lookup_session(token, client_ip())
        if problem == "too_many_attempts":
            resp = jsonify(error=problem, retry_after=retry_after)
            resp.headers["Retry-After"] = str(retry_after)
            return resp, 429
        if session_row is None:
            return jsonify(error=problem), 401
        g.token = token
        g.telegram_user_id = session_row["telegram_user_id"]
        g.session_string = crypto.decrypt(session_row["encrypted_session"])
        return fn(*args, **kwargs)

    return wrapper


def _error_response(e: TeleliteError):
    status = 429 if e.code == "flood_wait" else 404 if e.code == "not_found" else 400
    return jsonify(error=e.code, message=str(e), retry_after=e.retry_after), status


@bp.before_app_request
def _purge():
    # Cheap enough at this scale to run on every request; keeps the DB tidy
    # without needing a separate scheduled job.
    db.purge_expired()


@bp.route("/login/request", methods=["POST"])
def login_request():
    data = request.get_json(silent=True) or {}
    phone_number = data.get("phone_number")
    if not phone_number:
        return jsonify(error="invalid_request", message="phone_number is required"), 400
    try:
        session_string, phone_code_hash = send_code(phone_number)
    except TeleliteError as e:
        return _error_response(e)
    pending_id = secrets.token_urlsafe(16)
    db.create_pending_login(
        pending_id, phone_number, phone_code_hash, crypto.encrypt(session_string)
    )
    return jsonify(pending_id=pending_id)


@bp.route("/login/verify", methods=["POST"])
def login_verify():
    data = request.get_json(silent=True) or {}
    pending_id = data.get("pending_id")
    code = data.get("code")
    password = data.get("password")
    if not pending_id or not code:
        return jsonify(error="invalid_request", message="pending_id and code are required"), 400

    pending = db.get_pending_login(pending_id)
    if pending is None:
        return jsonify(
            error="login_expired", message="Login request expired, please start over."
        ), 400

    session_string = crypto.decrypt(pending["encrypted_session"])
    try:
        new_session_string, telegram_user_id = verify_code(
            session_string, pending["phone_number"], pending["phone_code_hash"], code, password
        )
    except TeleliteError as e:
        return _error_response(e)

    db.delete_pending_login(pending_id)
    token = secrets.token_urlsafe(32)
    db.create_session(
        token, telegram_user_id, pending["phone_number"], crypto.encrypt(new_session_string)
    )
    resp = jsonify(token=token)
    resp.set_cookie(
        COOKIE_NAME, token, httponly=True, samesite="Lax", secure=cookie_is_secure()
    )
    return resp


@bp.route("/chats", methods=["GET"])
@require_auth
def chats():
    # ?limit=N asks for only the N most recent chats (1..50, default 50).
    # Clients with small reply buffers, like the NooxShell phone app, use it
    # to keep the reply well inside what they can hold.
    limit = max(1, min(request.args.get("limit", default=MAX_BATCH_AVATAR_IDS, type=int), MAX_BATCH_AVATAR_IDS))
    if "folder" in request.args:
        return _folder_chats(
            request.args.get("folder", type=int),
            limit,
            max(0, request.args.get("offset", default=0, type=int)),
            request.args.get("max_bytes", type=int),
        )
    try:
        dialogs = list_dialogs(g.session_string, limit=limit)
    except TeleliteError as e:
        return _error_response(e)
    return jsonify(chats=dialogs)


# The fields of a chat in a /chats reply; folder sections carry more
# (kind, muted, date, ...) that only the browser client's folder rules use.
_CHAT_FIELDS = ("chat_id", "name", "unread_count", "can_reply", "has_photo", "is_self")


# The smallest ?max_bytes honoured for a folder's chats: tabs and a chat or two.
MIN_CHATS_BYTES = 1000


def _folder_chats(folder_id, limit, offset=0, max_bytes=None):
    """?folder=<id>: one Telegram folder's chats plus the list of folders,
    so a client can draw folder tabs and the current tab from one reply.
    Folder 0 is "All chats"; an id that doesn't exist (any more) falls back
    to it, and "folder" in the reply says which one was used.

    A client that can't hold the whole folder pages through it: ?offset=N
    skips the first N chats, ?max_bytes=N keeps the reply body within N
    bytes by leaving chats off its end, and "more" says whether the folder
    has chats after the ones in this reply."""
    try:
        sections = load_chat_list(g.session_string)
    except TeleliteError as e:
        return _error_response(e)
    current = next((s for s in sections if s["id"] == folder_id), sections[0])
    chats = [{k: c[k] for k in _CHAT_FIELDS if k in c} for c in current["chats"][offset : offset + limit]]

    def reply(n):
        return jsonify(
            folder=current["id"],
            folders=[{"id": s["id"], "title": s["title"], "unread": s["unread"]} for s in sections],
            chats=chats[:n],
            more=offset + n < len(current["chats"]),
        )

    n = len(chats)
    if max_bytes:
        max_bytes = max(MIN_CHATS_BYTES, max_bytes)
        while n > 1 and len(reply(n).get_data()) > max_bytes:
            n -= 1
    return reply(n)


@bp.route("/chats/<chat_id>/avatar", methods=["GET"])
@require_auth
def get_chat_avatar(chat_id):
    parsed_chat_id = parse_chat_id(chat_id)
    if parsed_chat_id is None:
        return jsonify(error="invalid_request", message="chat_id must be an integer"), 400
    fmt = "png" if request.args.get("fmt") == "png" else "jpeg"
    try:
        thumbnail = get_avatar_thumbnail(
            g.session_string, g.telegram_user_id, parsed_chat_id, fmt=fmt
        )
    except TeleliteError as e:
        return _error_response(e)
    if thumbnail is None:
        return jsonify(error="not_found", message="No profile photo for this chat."), 404
    resp = Response(thumbnail, mimetype=f"image/{fmt}")
    resp.headers["Cache-Control"] = f"private, max-age={config.AVATAR_CACHE_TTL_HOURS * 3600}"
    return resp


@bp.route("/chats/avatars", methods=["GET"])
@require_auth
def get_chat_avatars_batch():
    """One-request batch avatar fetch for clients where a per-chat round
    trip is too costly (J2ME over GPRS -- up to 50 chats would mean up to
    50 separate requests just to open the chat list). Response is a
    minimal binary framing, not JSON, since it's a batch of images: for
    each requested id in order, a flag byte (0 = no photo) optionally
    followed by a 4-byte big-endian length and that many image bytes."""
    fmt = "png" if request.args.get("fmt") == "png" else "jpeg"
    ids_param = request.args.get("ids", "")
    chat_ids = []
    for raw in ids_param.split(","):
        raw = raw.strip()
        if not raw:
            continue
        parsed = parse_chat_id(raw)
        if parsed is None:
            return jsonify(error="invalid_request", message="ids must be a comma-separated list of integers"), 400
        chat_ids.append(parsed)
    if not chat_ids:
        return jsonify(error="invalid_request", message="ids is required"), 400
    if len(chat_ids) > MAX_BATCH_AVATAR_IDS:
        return jsonify(
            error="invalid_request",
            message=f"too many ids (max {MAX_BATCH_AVATAR_IDS})",
        ), 400

    try:
        thumbnails = get_avatar_thumbnails(
            g.session_string, g.telegram_user_id, chat_ids, fmt=fmt
        )
    except TeleliteError:
        # A total batch failure shouldn't break the chat list -- no icon
        # for anyone this round (same graceful-degradation spirit as the
        # single-avatar path).
        thumbnails = {}
    chunks = []
    for chat_id in chat_ids:
        thumbnail = thumbnails.get(chat_id)
        if thumbnail is None:
            chunks.append(b"\x00")
        else:
            chunks.append(b"\x01" + struct.pack(">I", len(thumbnail)) + thumbnail)

    resp = Response(b"".join(chunks), mimetype="application/octet-stream")
    resp.headers["Cache-Control"] = f"private, max-age={config.AVATAR_CACHE_TTL_HOURS * 3600}"
    return resp


@bp.route("/chats/<chat_id>/messages", methods=["GET"])
@require_auth
def get_chat_messages(chat_id):
    parsed_chat_id = parse_chat_id(chat_id)
    if parsed_chat_id is None:
        return jsonify(error="invalid_request", message="chat_id must be an integer"), 400
    before_id = request.args.get("before_id", type=int)
    limit = max(1, min(request.args.get("limit", default=20, type=int), 50))
    # ?senders=1: in a group, each incoming message also says who it is
    # "from" (a display name), for clients that put name tags on bubbles.
    senders = bool(request.args.get("senders", default=0, type=int))
    try:
        msgs = get_messages(
            g.session_string, parsed_chat_id, before_id=before_id, limit=limit, senders=senders
        )
    except TeleliteError as e:
        return _error_response(e)
    # The phone apps only show "text", so a message without any gets a
    # label for what it is instead, e.g. "[photo]".
    msgs = [dict(m, text=m["text"] or f"[{m.get('media') or 'non-text message'}]") for m in msgs]
    max_bytes = request.args.get("max_bytes", type=int)
    if max_bytes:
        # A full page: the chat very likely has older messages still.
        return _within_bytes(msgs, max(MIN_MESSAGES_BYTES, max_bytes), older=len(msgs) >= limit)
    return jsonify(messages=msgs)


# The smallest ?max_bytes honoured: room for one message with a few words.
MIN_MESSAGES_BYTES = 200


def _within_bytes(msgs, max_bytes, older=False):
    """?max_bytes=N, for clients with a fixed-size reply buffer (the NooxShell
    phone app): the newest messages whose reply body fits in N bytes. Older
    ones are left out (the client can page back with before_id as usual);
    if even the newest message alone is too big, its text is shortened to
    fit and the message gets "cut": true. "older" in the reply says whether
    there are messages before these to page back to: some were left out
    here, or the caller knows of more (`older`)."""
    def size(ms):
        return len(jsonify(messages=ms, older=True).get_data())

    if len(msgs) > 1 and size(msgs) > max_bytes:
        older = True
    while len(msgs) > 1 and size(msgs) > max_bytes:
        msgs = msgs[1:]
    if msgs and size(msgs) > max_bytes:
        text = msgs[0]["text"]
        lo, hi = 0, len(text)  # longest prefix (in characters) that fits
        while lo < hi:
            mid = (lo + hi + 1) // 2
            if size([dict(msgs[0], text=text[:mid] + "...", cut=True)]) <= max_bytes:
                lo = mid
            else:
                hi = mid - 1
        msgs = [dict(msgs[0], text=text[:lo] + "...", cut=True)]
    return jsonify(messages=msgs, older=older)


# Box and byte budget limits for a message photo (see get_message_photo).
PHOTO_DEFAULT_PX = (160, 200)
PHOTO_MAX_PX = 640
MIN_PHOTO_BYTES = 1000


@bp.route("/chats/<chat_id>/messages/<int:message_id>/photo", methods=["GET"])
@require_auth
def get_message_photo(chat_id, message_id):
    """A message's photo as a baseline JPEG fitting ?w= x ?h= pixels (aspect
    kept, never enlarged; default 160x200, at most 640) and, with
    ?max_bytes=N, at most N bytes: the best quality that fits, then a
    smaller picture. For clients that decode JPEG themselves into a
    fixed-size buffer, like the NooxShell phone app. Messages with a photo
    say "media": "photo" in /messages."""
    parsed_chat_id = parse_chat_id(chat_id)
    if parsed_chat_id is None:
        return jsonify(error="invalid_request", message="chat_id must be an integer"), 400

    def side(name, default):
        value = request.args.get(name, default=default, type=int)
        return max(16, min(value, PHOTO_MAX_PX))

    max_w, max_h = side("w", PHOTO_DEFAULT_PX[0]), side("h", PHOTO_DEFAULT_PX[1])
    max_bytes = request.args.get("max_bytes", type=int)
    if max_bytes is not None:
        max_bytes = max(MIN_PHOTO_BYTES, max_bytes)
    try:
        photo = message_photo_fitted(
            g.session_string, parsed_chat_id, message_id, max_w, max_h, max_bytes
        )
    except TeleliteError as e:
        return _error_response(e)
    if photo is None:
        return jsonify(error="not_found", message="No photo in this message."), 404
    resp = Response(photo, mimetype="image/jpeg")
    # A message's photo never changes; only this account may see it.
    resp.headers["Cache-Control"] = "private, max-age=604800"
    return resp


@bp.route("/chats/<chat_id>/messages", methods=["POST"])
@require_auth
def post_chat_message(chat_id):
    parsed_chat_id = parse_chat_id(chat_id)
    if parsed_chat_id is None:
        return jsonify(error="invalid_request", message="chat_id must be an integer"), 400
    # force=True: read the body as JSON whatever Content-Type says, so small
    # clients (the NooxShell phone app) needn't send the header.
    data = request.get_json(force=True, silent=True) or {}
    if not isinstance(data, dict):
        data = {}
    text = (data.get("text") or "").strip()
    if not text:
        return jsonify(error="invalid_request", message="text is required"), 400
    # "reply_to": <message id> sends it as a reply to that message of the chat.
    reply_to = data.get("reply_to")
    if reply_to is not None and not _is_message_id(reply_to):
        return jsonify(error="invalid_request", message="reply_to must be a message id"), 400
    try:
        sent = send_message(g.session_string, parsed_chat_id, text, reply_to=reply_to)
    except TeleliteError as e:
        return _error_response(e)
    return jsonify(message=sent)


def _is_message_id(value):
    return isinstance(value, int) and not isinstance(value, bool) and value > 0


@bp.route("/chats/<chat_id>/messages/<int:message_id>/forward", methods=["POST"])
@require_auth
def forward_chat_message(chat_id, message_id):
    """Forward one message to another chat: {"to_chat_id": <chat id>} (the
    same chat is allowed). Replies like sending does, with the new
    message's id and date."""
    parsed_chat_id = parse_chat_id(chat_id)
    if parsed_chat_id is None:
        return jsonify(error="invalid_request", message="chat_id must be an integer"), 400
    data = request.get_json(force=True, silent=True) or {}
    if not isinstance(data, dict):
        data = {}
    to_chat_id = data.get("to_chat_id")
    if isinstance(to_chat_id, bool) or not isinstance(to_chat_id, (int, str)):
        to_chat_id = None
    to_chat_id = parse_chat_id(to_chat_id)
    if to_chat_id is None or message_id <= 0:
        return jsonify(error="invalid_request", message="to_chat_id is required"), 400
    try:
        sent = forward_message(g.session_string, parsed_chat_id, message_id, to_chat_id)
    except TeleliteError as e:
        return _error_response(e)
    return jsonify(message=sent)


@bp.route("/logout", methods=["POST"])
@require_auth
def logout():
    log_out(g.session_string)
    db.delete_session(g.token)
    resp = jsonify(ok=True)
    resp.delete_cookie(COOKIE_NAME, secure=cookie_is_secure())
    return resp
