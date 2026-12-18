from __future__ import annotations

import importlib.metadata
import json
import pickle
import threading
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import MagicMock, patch

import pytest
import requests
from errbot.backend_plugin_manager import BackendPluginManager
from errbot.backends.base import (
    AWAY,
    Message,
    Person,
    Room,
    RoomError,
    RoomNotJoinedError,
    RoomOccupant,
)
from errbot.bootstrap import CORE_BACKENDS
from errbot.core import ErrBot
from errbot.utils import entry_point_plugins, find_roots

from err_backend_campfire import CampfireBackend
from err_backend_campfire.campfire import (
    CampfireAuthenticationError,
    CampfireConnection,
    CampfireError,
    CampfireIdentifier,
    CampfireMessage,
    CampfirePerson,
    CampfireRoom,
    CampfireRoomData,
    CampfireRoomNotFoundError,
    CampfireRoomOccupant,
    CampfireStream,
    CampfireUser,
)


def make_config(
    tmp_path: Path,
    *,
    identity: dict[str, Any] | None = None,
    chatroom_presence: tuple[Any, ...] | None = ("General",),
) -> SimpleNamespace:
    data_dir = tmp_path / "data"
    data_dir.mkdir(exist_ok=True)
    return SimpleNamespace(
        BOT_DATA_DIR=str(data_dir),
        BOT_LOG_FILE=str(tmp_path / "errbot.log"),
        BOT_LOG_LEVEL=20,
        BOT_EXTRA_PLUGIN_DIR=None,
        BOT_EXTRA_BACKEND_DIR=None,
        BOT_ADMINS=("Guillaume Binet",),
        BOT_PREFIX="!",
        BOT_ALT_PREFIXES=(),
        BOT_ALT_PREFIX_SEPARATORS=(),
        BOT_ALT_PREFIX_CASEINSENSITIVE=True,
        BOT_PREFIX_OPTIONAL_ON_CHAT=False,
        BOT_ASYNC=False,
        BOT_IDENTITY=(
            identity
            if identity is not None
            else {
                "subdomain": "acme",
                "username": "errbot@example.com",
                "password": "secret",
            }
        ),
        CHATROOM_PRESENCE=chatroom_presence,
        CHATROOM_FN="Errbot",
        GROUPCHAT_NICK_PREFIXED=False,
        STORAGE="Memory",
        AUTOINSTALL_DEPS=False,
        CORE_PLUGINS=None,
        HIDE_RESTRICTED_COMMANDS=False,
        HIDE_RESTRICTED_ACCESS=False,
        DIVERT_TO_PRIVATE=(),
        DIVERT_TO_THREAD=(),
        MESSAGE_SIZE_LIMIT=10000,
        COMPACT_OUTPUT=True,
        SUPPRESS_CMD_NOT_FOUND=False,
        ACCESS_CONTROLS={},
        ACCESS_CONTROLS_DEFAULT={},
        TEXT_DEMO_MODE=False,
    )


def make_response(
    status_code: int = 200,
    json_data: Any = None,
    text: str | None = None,
    chunks: list[str | bytes] | None = None,
) -> MagicMock:
    resp = MagicMock(spec=requests.Response)
    resp.status_code = status_code
    if json_data is not None:
        raw = json.dumps(json_data)
        resp.content = raw.encode("utf-8")
        resp.text = raw
        resp.json.return_value = json_data
    elif text is not None:
        resp.content = text.encode("utf-8")
        resp.text = text
        resp.json.side_effect = ValueError("No JSON")
    else:
        resp.content = b""
        resp.text = ""
        resp.json.side_effect = ValueError("Empty body")

    if status_code >= 400:
        resp.raise_for_status.side_effect = requests.HTTPError(f"HTTP {status_code}", response=resp)
    else:
        resp.raise_for_status.return_value = None

    if chunks is not None:
        resp.iter_content.return_value = iter(chunks)
    return resp


def make_mock_session(route_responses: dict[tuple[str, str], MagicMock]) -> MagicMock:
    session = MagicMock(spec=requests.Session)

    def fake_request(method: str, url: str, **kwargs: Any) -> MagicMock:
        key = (method.upper(), url)
        if key not in route_responses:
            raise AssertionError(f"Unexpected request: {method} {url}")
        return route_responses[key]

    session.request.side_effect = fake_request
    return session


def make_backend(tmp_path: Path, **config_kwargs: Any) -> CampfireBackend:
    config = make_config(tmp_path, **config_kwargs)
    backend = CampfireBackend(config)
    backend.plugin_manager = MagicMock()
    backend.plugin_manager.get_all_active_plugins.return_value = []
    backend.repo_manager = MagicMock()
    return backend


class TestPackagingAndDiscovery:
    def test_entry_point_registered(self):
        eps = importlib.metadata.entry_points(group="errbot.backend_plugins")
        names = [ep.name for ep in eps]
        assert "campfire" in names

        ep = next(ep for ep in eps if ep.name == "campfire")
        backend_cls = ep.load()
        assert backend_cls is CampfireBackend

    def test_entry_point_discovers_plug_file(self):
        paths = entry_point_plugins("errbot.backend_plugins")
        plug_files = [Path(p) / "campfire.plug" for p in paths if (Path(p) / "campfire.plug").exists()]
        assert plug_files, "Expected campfire.plug to be discoverable via errbot.backend_plugins entry point"

    def test_repo_root_discovers_plug_file(self):
        repo_root = Path(__file__).resolve().parent.parent
        roots = find_roots(str(repo_root))
        expected = str(repo_root / "src" / "err_backend_campfire")
        assert expected in roots

    def test_backend_plugin_manager_discovers_and_loads_via_entry_point_only(self, tmp_path: Path):
        config = make_config(tmp_path)
        bpm = BackendPluginManager(config, "errbot.backends", "Campfire", ErrBot, CORE_BACKENDS)
        assert bpm.plugin_info is not None
        assert bpm.plugin_info.name == "Campfire"

        backend = bpm.load_plugin()
        assert isinstance(backend, ErrBot)
        assert backend.mode == "campfire"
        assert backend.subdomain == "acme"
        assert backend.chatroom == "General"


class TestCampfireConnection:
    def test_connect_with_username_and_password_fetches_api_token(self):
        session = make_mock_session(
            {
                ("GET", "https://acme.campfirenow.com/users/me.json"): make_response(
                    200,
                    {
                        "user": {
                            "id": 10,
                            "name": "Errbot",
                            "email_address": "errbot@example.com",
                            "admin": False,
                            "api_auth_token": "tok-123",
                        }
                    },
                )
            }
        )
        conn = CampfireConnection("acme", username="errbot@example.com", password="secret", session=session)
        assert conn.current_user.id == 10
        assert conn.current_user.name == "Errbot"
        assert conn.auth == ("tok-123", "x")
        session.request.assert_called_once()
        assert session.request.call_args.kwargs["auth"] == ("errbot@example.com", "secret")

    def test_connect_with_token_and_no_ssl(self):
        session = make_mock_session(
            {
                ("GET", "http://acme.campfirenow.com/users/me.json"): make_response(
                    200,
                    {"user": {"id": 11, "name": "Bot Token", "api_auth_token": "tok-xyz"}},
                )
            }
        )
        conn = CampfireConnection("acme", ssl=False, token="tok-xyz", session=session)
        assert conn.base_url == "http://acme.campfirenow.com"
        assert conn.stream_base_url == "http://streaming.campfirenow.com"
        assert conn.auth == ("tok-xyz", "x")
        assert session.request.call_args.kwargs["auth"] == ("tok-xyz", "x")

    def test_connect_missing_credentials_raises(self):
        with pytest.raises(ValueError, match="token"):
            CampfireConnection("acme")

    def test_connect_auth_errors_and_missing_token(self):
        session_401 = make_mock_session(
            {("GET", "https://acme.campfirenow.com/users/me.json"): make_response(401, text="Unauthorized")}
        )
        with pytest.raises(CampfireAuthenticationError):
            CampfireConnection("acme", username="u", password="p", session=session_401)

        session_no_tok = make_mock_session(
            {
                ("GET", "https://acme.campfirenow.com/users/me.json"): make_response(
                    200, {"user": {"id": 1, "name": "Bot"}}
                )
            }
        )
        with pytest.raises(CampfireAuthenticationError, match="api_auth_token"):
            CampfireConnection("acme", username="u", password="p", session=session_no_tok)

    def test_http_error_handling(self):
        session = MagicMock(spec=requests.Session)
        session.request.side_effect = [
            make_response(200, {"user": {"id": 1, "name": "Bot", "api_auth_token": "tok"}}),
            make_response(404, text="Not Found"),
            make_response(500, text="Server Error"),
            make_response(200, text="not-json"),
            requests.ConnectionError("boom"),
        ]
        conn = CampfireConnection("acme", token="tok", session=session)

        with pytest.raises(CampfireError, match="not found"):
            conn._request("GET", "room/999")
        with pytest.raises(CampfireError, match="HTTP 500"):
            conn._request("GET", "rooms")
        with pytest.raises(CampfireError, match="Invalid JSON"):
            conn._request("GET", "rooms")
        with pytest.raises(CampfireError, match="Error communicating"):
            conn._request("GET", "rooms")

    def test_rooms_users_speak_and_topic(self):
        session = make_mock_session(
            {
                ("GET", "https://acme.campfirenow.com/users/me.json"): make_response(
                    200, {"user": {"id": 1, "name": "Errbot", "api_auth_token": "tok"}}
                ),
                ("GET", "https://acme.campfirenow.com/users/42.json"): make_response(
                    200, {"user": {"id": 42, "name": "Alice", "email_address": "alice@example.com"}}
                ),
                ("GET", "https://acme.campfirenow.com/rooms.json"): make_response(
                    200,
                    {
                        "rooms": [
                            {"id": 200, "name": "Zeta"},
                            {"id": 100, "name": "General"},
                        ]
                    },
                ),
                ("GET", "https://acme.campfirenow.com/room/100.json"): make_response(
                    200,
                    {
                        "room": {
                            "id": 100,
                            "name": "General",
                            "topic": "Welcome",
                            "users": [{"id": 42, "name": "Alice", "email_address": "alice@example.com"}],
                        }
                    },
                ),
                ("POST", "https://acme.campfirenow.com/room/100/speak.json"): make_response(
                    201, {"message": {"id": 500, "body": "ok"}}
                ),
                ("PUT", "https://acme.campfirenow.com/room/100.json"): make_response(200),
            }
        )
        conn = CampfireConnection("acme", token="tok", session=session)

        assert conn.get_user().name == "Errbot"
        alice = conn.get_user(42)
        assert alice.name == "Alice"
        assert conn.get_user(42) is alice  # cached

        rooms = conn.get_rooms()
        assert [r["name"] for r in rooms] == ["General", "Zeta"]

        room = conn.get_room_by_name("#General")
        assert room.id == 100
        assert room.topic == "Welcome"

        with pytest.raises(CampfireRoomNotFoundError):
            conn.get_room_by_name("NonExistent")

        conn.speak(100, "hello world")
        assert session.request.call_args.kwargs["json"] == {"message": {"type": "TextMessage", "body": "hello world"}}

        conn.speak(100, "line 1\nline 2")
        assert session.request.call_args.kwargs["json"] == {
            "message": {"type": "PasteMessage", "body": "line 1\nline 2"}
        }

        room.set_topic("New topic")
        assert room.topic == "New topic"
        assert session.request.call_args.kwargs["json"] == {"room": {"topic": "New topic"}}

    def test_join_leave_and_close(self):
        session = make_mock_session(
            {
                ("GET", "https://acme.campfirenow.com/users/me.json"): make_response(
                    200, {"user": {"id": 1, "name": "Errbot", "api_auth_token": "tok"}}
                ),
                ("GET", "https://acme.campfirenow.com/rooms.json"): make_response(
                    200, {"rooms": [{"id": 100, "name": "General"}]}
                ),
                ("GET", "https://acme.campfirenow.com/room/100.json"): make_response(
                    200, {"room": {"id": 100, "name": "General", "topic": "", "users": []}}
                ),
                ("POST", "https://acme.campfirenow.com/room/100/join.json"): make_response(200),
                ("POST", "https://acme.campfirenow.com/room/100/leave.json"): make_response(200),
            }
        )
        conn = CampfireConnection("acme", token="tok", session=session)
        fake_stream = MagicMock(spec=CampfireStream)
        fake_stream.attach.return_value = fake_stream
        fake_stream.is_alive.return_value = False

        with patch.object(CampfireRoomData, "get_stream", return_value=fake_stream):
            room, stream = conn.join_room("General", MagicMock(), MagicMock())
            assert room.name == "General"
            assert stream is fake_stream
            fake_stream.start.assert_called_once()

            # Joining same room again returns existing tuple without re-joining
            assert conn.join_room("General", MagicMock(), MagicMock()) == (room, fake_stream)
            assert fake_stream.start.call_count == 1

            conn.leave_room("General")
            fake_stream.stop.assert_called_once()
            assert "General" not in conn.rooms

            # Re-join and verify close() stops stream and closes session
            conn.join_room("General", MagicMock(), MagicMock())
            conn.close()
            assert conn.rooms == {}
            session.close.assert_called_once()


class TestCampfireStream:
    def test_stream_parses_delimited_messages_and_ignores_keepalives(self):
        session = MagicMock(spec=requests.Session)
        session.request.side_effect = [
            make_response(200, {"user": {"id": 1, "name": "Errbot", "api_auth_token": "tok"}}),
            make_response(200, {"user": {"id": 2, "name": "Guillaume Binet"}}),
        ]
        msg1 = json.dumps({"id": 10, "type": "TextMessage", "body": "!help", "room_id": 100, "user_id": 2})
        msg2 = json.dumps({"id": 11, "type": "EnterMessage", "body": None, "room_id": 100, "user_id": 2})
        stream_resp = make_response(
            200,
            chunks=["   \r", msg1[:20], msg1[20:] + "\r", "bad-json\r", (msg2 + "\r").encode("utf-8")],
        )
        session.get.return_value = stream_resp

        conn = CampfireConnection("acme", token="tok", session=session)
        room = CampfireRoomData(id=100, name="General", _connection=conn)
        received: list[CampfireMessage] = []
        errors: list[Exception] = []

        stream = CampfireStream(conn, room, error_callback=lambda exc, r: errors.append(exc))
        stream.attach(received.append)
        stream.run()

        assert errors == []
        assert len(received) == 2
        assert received[0].is_text() is True
        assert received[0].body == "!help"
        assert received[0].user is not None
        assert received[0].user.name == "Guillaume Binet"
        assert received[1].is_text() is False
        assert stream.is_streaming() is False

    def test_stream_invokes_error_callback_on_failure(self):
        session = MagicMock(spec=requests.Session)
        session.request.return_value = make_response(
            200, {"user": {"id": 1, "name": "Errbot", "api_auth_token": "tok"}}
        )
        session.get.return_value = make_response(401, text="Unauthorized")

        conn = CampfireConnection("acme", token="tok", session=session)
        room = CampfireRoomData(id=100, name="General", _connection=conn)
        errors: list[tuple[Exception, CampfireRoomData]] = []

        stream = CampfireStream(conn, room, error_callback=lambda exc, r: errors.append((exc, r)))
        stream.run()

        assert len(errors) == 1
        assert isinstance(errors[0][0], CampfireAuthenticationError)
        assert errors[0][1] is room

    def test_stream_detach_and_stop_suppresses_error_callback(self):
        session = MagicMock(spec=requests.Session)
        session.request.return_value = make_response(
            200, {"user": {"id": 1, "name": "Errbot", "api_auth_token": "tok"}}
        )
        session.get.side_effect = requests.ConnectionError("closed")

        conn = CampfireConnection("acme", token="tok", session=session)
        room = CampfireRoomData(id=100, name="General", _connection=conn)
        errors: list[Exception] = []
        observer = MagicMock()

        stream = CampfireStream(conn, room, error_callback=lambda exc, r: errors.append(exc))
        stream.attach(observer).detach(observer).stop()
        stream.run()

        assert errors == []
        observer.assert_not_called()


class TestIdentifiersAndRooms:
    def test_identifiers_contracts_roundtrip_and_pickling(self, tmp_path: Path):
        backend = make_backend(tmp_path)

        person = CampfirePerson("Alice", user_id=42, email="alice@example.com")
        assert CampfireIdentifier is CampfirePerson
        assert isinstance(person, Person)
        assert person.user == "Alice"
        assert person.person == "Alice"
        assert person.nick == "Alice"
        assert person.fullname == "Alice"
        assert person.aclattr == "Alice"
        assert person.client == ""
        assert person.email == "alice@example.com"
        assert str(person) == "Alice"
        assert backend.build_identifier(str(person)) == person
        assert pickle.loads(pickle.dumps(person)) == person

        room = CampfireRoom("General", room_id=100, bot=backend)
        assert isinstance(room, Room)
        assert str(room) == "#General"
        assert backend.build_identifier(str(room)) == room
        unpickled_room = pickle.loads(pickle.dumps(room))
        assert unpickled_room == room
        assert unpickled_room._bot is None

        occupant = CampfireRoomOccupant("Alice", room, user_id=42)
        assert isinstance(occupant, Person)
        assert isinstance(occupant, RoomOccupant)
        assert occupant.room == room
        assert str(occupant) == "Alice@#General"
        assert backend.build_identifier(str(occupant)) == occupant
        assert pickle.loads(pickle.dumps(occupant)) == occupant

        # Equality is symmetric between Person and RoomOccupant
        assert person != occupant
        assert occupant != person

    def test_room_operations_and_unsupported_actions(self, tmp_path: Path):
        backend = make_backend(tmp_path)
        conn = MagicMock(spec=CampfireConnection)
        room_data = CampfireRoomData(
            id=100,
            name="General",
            topic="Initial",
            users=[{"id": 42, "name": "Alice", "email_address": "alice@example.com"}],
            _connection=conn,
        )
        conn.rooms = {}
        conn.get_room_by_name.return_value = room_data
        conn.get_room.return_value = room_data
        backend.conn = conn

        room = backend.query_room("#General")
        assert room.exists is True
        assert room.joined is False

        with pytest.raises(RoomNotJoinedError):
            _ = room.topic
        with pytest.raises(RoomNotJoinedError):
            room.topic = "Blocked"
        with pytest.raises(RoomNotJoinedError):
            _ = room.occupants

        conn.rooms["General"] = (room_data, MagicMock())
        assert room.joined is True
        assert room.topic == "Initial"
        room.topic = "Updated"
        conn.set_topic.assert_called_once_with(100, "Updated")
        assert room.occupants == [CampfireRoomOccupant("Alice", room, user_id=42, email="alice@example.com")]

        with pytest.raises(RoomError):
            room.create()
        with pytest.raises(RoomError):
            room.destroy()
        with pytest.raises(RoomError):
            room.invite(CampfirePerson("Alice"))

        conn.get_room_by_name.side_effect = CampfireRoomNotFoundError("missing")
        missing_room = backend.query_room("Missing")
        assert missing_room.exists is False


class TestCampfireBackend:
    def test_init_validation(self, tmp_path: Path):
        with pytest.raises(ValueError, match="subdomain"):
            make_backend(tmp_path, identity={"username": "u", "password": "p"})

        with pytest.raises(ValueError, match="token"):
            make_backend(tmp_path, identity={"subdomain": "acme"})

        with pytest.raises(ValueError, match="CHATROOM_PRESENCE"):
            make_backend(tmp_path, chatroom_presence=())

        backend = make_backend(tmp_path, chatroom_presence=(("#Ops", "roompass"),))
        assert backend.chatroom == "Ops"

    def test_connect_send_message_and_reply(self, tmp_path: Path):
        backend = make_backend(tmp_path)
        fake_conn = MagicMock(spec=CampfireConnection)
        fake_conn.current_user = CampfireUser(id=1, name="Errbot", email_address="errbot@example.com")
        fake_conn.rooms = {}
        room_data = CampfireRoomData(id=100, name="General", _connection=fake_conn)
        fake_conn.get_room_by_name.return_value = room_data
        fake_conn.get_room.return_value = room_data

        with patch("err_backend_campfire.campfire.CampfireConnection", return_value=fake_conn) as mock_cls:
            conn = backend.connect()
            assert conn is fake_conn
            mock_cls.assert_called_once_with(
                subdomain="acme",
                username="errbot@example.com",
                password="secret",
                ssl=True,
                token=None,
                timeout=30.0,
            )

        assert backend.bot_identifier == CampfirePerson("Errbot", user_id=1)
        assert backend.room == CampfireRoom("General", room_id=100, bot=backend)

        incoming = Message(
            body="!ping",
            frm=CampfireRoomOccupant("Alice", backend.room, user_id=42),
            to=backend.room,
        )
        reply = backend.build_reply(incoming, text="pong", private=True)
        assert reply.body == "pong"
        assert reply.frm == backend.bot_identifier
        assert reply.to == backend.room
        assert reply.is_group is True
        assert reply.parent is incoming

        backend.send_message(reply)
        fake_conn.speak.assert_called_once_with(100, "pong")

        # Fallback to default room when msg.to is a plain person
        direct_msg = Message(body="fallback", to=CampfirePerson("Alice"))
        backend.send_message(direct_msg)
        assert fake_conn.speak.call_args_list[-1].args == (100, "fallback")

    def test_msg_callback_and_is_from_self(self, tmp_path: Path):
        backend = make_backend(tmp_path)
        backend.bot_identifier = CampfirePerson("Errbot", user_id=1)
        backend.room = CampfireRoom("General", room_id=100, bot=backend)
        backend.callback_message = MagicMock()

        # Non-text messages are ignored
        enter_msg = CampfireMessage(id=1, type="EnterMessage", body=None, room_id=100, user_id=2)
        backend.msg_callback(enter_msg)
        backend.callback_message.assert_not_called()

        # Text messages are converted into groupchat Errbot Messages
        room_data = CampfireRoomData(id=100, name="General")
        alice = CampfireUser(id=42, name="Alice", email_address="alice@example.com")
        text_msg = CampfireMessage(
            id=2,
            type="TextMessage",
            body="hello bot",
            room_id=100,
            user_id=42,
            user=alice,
            room=room_data,
        )
        backend.msg_callback(text_msg)

        backend.callback_message.assert_called_once()
        dispatched = backend.callback_message.call_args.args[0]
        assert isinstance(dispatched, Message)
        assert dispatched.body == "hello bot"
        assert dispatched.is_group is True
        assert dispatched.to == CampfireRoom("General")
        assert dispatched.frm == CampfireRoomOccupant("Alice", CampfireRoom("General"), user_id=42)
        assert backend.is_from_self(dispatched) is False

        self_msg = Message(
            body="echo",
            frm=CampfireRoomOccupant("Errbot", backend.room, user_id=1),
            to=backend.room,
        )
        assert backend.is_from_self(self_msg) is True

    def test_join_leave_rooms_presence_and_prefix(self, tmp_path: Path):
        backend = make_backend(tmp_path)
        fake_conn = MagicMock(spec=CampfireConnection)
        room_data = CampfireRoomData(id=100, name="General", _connection=fake_conn)
        fake_stream = MagicMock(spec=CampfireStream)
        fake_conn.rooms = {}

        def fake_join(name, msg_cb, err_cb):
            fake_conn.rooms[room_data.name] = (room_data, fake_stream)
            return room_data, fake_stream

        def fake_leave(name):
            fake_conn.rooms.pop(name, None)

        fake_conn.join_room.side_effect = fake_join
        fake_conn.leave_room.side_effect = fake_leave
        backend.conn = fake_conn
        backend.callback_room_joined = MagicMock()
        backend.callback_room_left = MagicMock()

        backend.join_room("#General")
        assert backend.rooms() == [CampfireRoom("General")]
        backend.callback_room_joined.assert_called_once_with(CampfireRoom("General"))

        backend.leave_room("#General")
        assert backend.rooms() == []
        backend.callback_room_left.assert_called_once_with(CampfireRoom("General"))

        # change_presence is a safe no-op
        backend.change_presence(status=AWAY, message="brb")

        msg = backend.build_message("hello")
        backend.prefix_groupchat_reply(msg, CampfirePerson("Alice"))
        assert msg.body == "@Alice hello"

        heading_msg = backend.build_message("# Title")
        backend.prefix_groupchat_reply(heading_msg, CampfirePerson("Alice"))
        assert heading_msg.body == "@Alice \n# Title"

    def test_serve_forever_unblocks_on_error_callback_and_shuts_down(self, tmp_path: Path):
        backend = make_backend(tmp_path)
        fake_conn = MagicMock(spec=CampfireConnection)
        backend.connect = MagicMock(side_effect=lambda: setattr(backend, "conn", fake_conn) or fake_conn)
        backend.connect_callback = MagicMock()
        backend.disconnect_callback = MagicMock()
        backend.close_storage = MagicMock()

        def trigger_error():
            backend.error_callback(RuntimeError("stream dropped"), "General")

        timer = threading.Timer(0.05, trigger_error)
        timer.start()
        try:
            backend.serve_forever()
        finally:
            timer.cancel()

        backend.connect.assert_called_once()
        backend.connect_callback.assert_called_once()
        backend.disconnect_callback.assert_called_once()
        fake_conn.close.assert_called_once()
        assert backend.conn is None
