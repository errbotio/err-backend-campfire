import json
import logging
from threading import Condition, Event, Thread
from typing import Any, Callable

import requests
from errbot.backends.base import (
    ONLINE,
    Identifier,
    Message,
    Person,
    Room,
    RoomDoesNotExistError,
    RoomError,
    RoomNotJoinedError,
    RoomOccupant,
)
from errbot.core import ErrBot

log = logging.getLogger(__name__)

DEFAULT_TIMEOUT = 30.0
STREAM_READ_TIMEOUT = 90.0


class CampfireError(Exception):
    """Base exception for Campfire API errors."""


class CampfireAuthenticationError(CampfireError):
    """Raised when Campfire authentication fails."""


class CampfireRoomNotFoundError(RoomDoesNotExistError, CampfireError):
    """Raised when a Campfire room cannot be found."""


class CampfireUser:
    """Represents a user returned by the Campfire API."""

    def __init__(
        self,
        id: int,
        name: str,
        email_address: str = "",
        admin: bool = False,
        api_auth_token: str | None = None,
    ):
        self.id = id
        self.name = name
        self.email_address = email_address
        self.admin = admin
        self.api_auth_token = api_auth_token

    @classmethod
    def from_api(cls, data: dict[str, Any]) -> "CampfireUser":
        return cls(
            id=int(data["id"]),
            name=str(data.get("name", "")),
            email_address=str(data.get("email_address") or ""),
            admin=bool(data.get("admin", False)),
            api_auth_token=data.get("api_auth_token"),
        )

    def __repr__(self) -> str:
        return f"CampfireUser(id={self.id!r}, name={self.name!r})"

    def __eq__(self, other: object) -> bool:
        return (
            isinstance(other, CampfireUser)
            and self.id == other.id
            and self.name == other.name
            and self.email_address == other.email_address
            and self.admin == other.admin
        )


class CampfireMessage:
    """Represents an incoming Campfire room message."""

    TEXT_TYPES = frozenset({"TextMessage", "PasteMessage", "TweetMessage"})

    def __init__(
        self,
        id: int | None,
        type: str,
        body: str | None,
        room_id: int | None = None,
        user_id: int | None = None,
        created_at: str | None = None,
        user: CampfireUser | None = None,
        room: "CampfireRoomData | None" = None,
    ):
        self.id = id
        self.type = type
        self.body = body
        self.room_id = room_id
        self.user_id = user_id
        self.created_at = created_at
        self.user = user
        self.room = room

    def is_text(self) -> bool:
        return self.type in self.TEXT_TYPES and self.body is not None

    def __repr__(self) -> str:
        return f"CampfireMessage(id={self.id!r}, type={self.type!r}, room_id={self.room_id!r})"


class CampfireRoomData:
    """Represents a Campfire room returned by the REST API."""

    def __init__(
        self,
        id: int,
        name: str,
        topic: str = "",
        users: list[dict[str, Any]] | None = None,
        _connection: "CampfireConnection | None" = None,
    ):
        self.id = id
        self.name = name
        self.topic = topic
        self.users = list(users or [])
        self._connection = _connection

    @classmethod
    def from_api(
        cls,
        data: dict[str, Any],
        connection: "CampfireConnection | None" = None,
    ) -> "CampfireRoomData":
        return cls(
            id=int(data["id"]),
            name=str(data.get("name", "")),
            topic=str(data.get("topic") or ""),
            users=list(data.get("users") or []),
            _connection=connection,
        )

    def __repr__(self) -> str:
        return f"CampfireRoomData(id={self.id!r}, name={self.name!r})"

    def join(self) -> None:
        if self._connection is None:
            raise CampfireError("Room is not bound to a CampfireConnection.")
        self._connection.post_room_action(self.id, "join")

    def leave(self) -> None:
        if self._connection is None:
            raise CampfireError("Room is not bound to a CampfireConnection.")
        self._connection.post_room_action(self.id, "leave")

    def speak(self, message: str) -> dict[str, Any] | None:
        if self._connection is None:
            raise CampfireError("Room is not bound to a CampfireConnection.")
        return self._connection.speak(self.id, message)

    def set_topic(self, topic: str) -> None:
        if self._connection is None:
            raise CampfireError("Room is not bound to a CampfireConnection.")
        self._connection.set_topic(self.id, topic)
        self.topic = topic

    def get_stream(
        self,
        error_callback: Callable[[Exception, "CampfireRoomData"], None] | None = None,
    ) -> "CampfireStream":
        if self._connection is None:
            raise CampfireError("Room is not bound to a CampfireConnection.")
        return CampfireStream(self._connection, self, error_callback=error_callback)


class CampfireStream(Thread):
    """Background thread that consumes a Campfire room's live JSON stream."""

    def __init__(
        self,
        connection: "CampfireConnection",
        room: CampfireRoomData,
        error_callback: Callable[[Exception, CampfireRoomData], None] | None = None,
    ):
        super().__init__(name=f"campfire-stream-{room.id}", daemon=True)
        self._connection = connection
        self._room = room
        self._error_callback = error_callback
        self._observers: list[Callable[[CampfireMessage], None]] = []
        self._stop_event = Event()
        self._streaming = False
        self._response: requests.Response | None = None

    def attach(self, observer: Callable[[CampfireMessage], None]) -> "CampfireStream":
        if observer not in self._observers:
            self._observers.append(observer)
        return self

    def detach(self, observer: Callable[[CampfireMessage], None]) -> "CampfireStream":
        try:
            self._observers.remove(observer)
        except ValueError:
            pass
        return self

    def is_streaming(self) -> bool:
        return self._streaming

    def stop(self) -> "CampfireStream":
        self._stop_event.set()
        if self._response is not None:
            try:
                self._response.close()
            except Exception:
                log.debug("Ignoring error while closing Campfire stream response.", exc_info=True)
        return self

    def _dispatch_payload(self, payload: str) -> None:
        cleaned = payload.strip()
        if not cleaned:
            return
        try:
            raw = json.loads(cleaned)
        except json.JSONDecodeError:
            log.debug("Ignoring non-JSON Campfire stream payload: %r", cleaned)
            return

        if not isinstance(raw, dict):
            return

        user_id = raw.get("user_id")
        user: CampfireUser | None = None
        if user_id is not None:
            try:
                user = self._connection.get_user(int(user_id))
            except CampfireError:
                log.warning("Failed to fetch Campfire user %s for incoming message.", user_id, exc_info=True)

        message = CampfireMessage(
            id=raw.get("id"),
            type=str(raw.get("type", "")),
            body=raw.get("body"),
            room_id=raw.get("room_id", self._room.id),
            user_id=int(user_id) if user_id is not None else None,
            created_at=raw.get("created_at"),
            user=user,
            room=self._room,
        )
        for observer in list(self._observers):
            observer(message)

    def run(self) -> None:
        stream_url = f"{self._connection.stream_base_url}/room/{self._room.id}/live.json"
        self._streaming = True
        buffer = ""
        try:
            response = self._connection.session.get(
                stream_url,
                auth=self._connection.auth,
                headers={"Accept": "application/json"},
                stream=True,
                timeout=(self._connection.timeout, STREAM_READ_TIMEOUT),
            )
            self._response = response
            if response.status_code in (401, 403):
                raise CampfireAuthenticationError(f"Authentication failed for stream {stream_url}")
            response.raise_for_status()

            for chunk in response.iter_content(chunk_size=1024, decode_unicode=True):
                if self._stop_event.is_set():
                    break
                if not chunk:
                    continue
                if isinstance(chunk, bytes):
                    chunk = chunk.decode("utf-8", errors="replace")
                buffer += chunk
                while "\r" in buffer:
                    frame, buffer = buffer.split("\r", 1)
                    self._dispatch_payload(frame)

            if buffer.strip() and not self._stop_event.is_set():
                self._dispatch_payload(buffer)
        except Exception as exc:
            if not self._stop_event.is_set():
                log.error("Campfire stream error in room %s: %s", self._room.name, exc)
                if self._error_callback is not None:
                    self._error_callback(exc, self._room)
        finally:
            self._streaming = False
            if self._response is not None:
                try:
                    self._response.close()
                except Exception:
                    pass
                self._response = None


class CampfireConnection:
    """HTTP and streaming client for the Campfire REST API using requests."""

    def __init__(
        self,
        subdomain: str,
        username: str | None = None,
        password: str | None = None,
        ssl: bool = True,
        token: str | None = None,
        timeout: float = DEFAULT_TIMEOUT,
        session: requests.Session | None = None,
    ):
        scheme = "https" if ssl else "http"
        self.subdomain = subdomain
        self.ssl = ssl
        self.base_url = f"{scheme}://{subdomain}.campfirenow.com"
        self.stream_base_url = f"{scheme}://streaming.campfirenow.com"
        self.timeout = timeout
        self.session = session or requests.Session()
        self.rooms: dict[str, tuple[CampfireRoomData, CampfireStream]] = {}
        self._users: dict[int, CampfireUser] = {}
        self._rooms_by_id: dict[int, CampfireRoomData] = {}

        if token:
            initial_auth = (token, "x")
        elif username and password:
            initial_auth = (username, password)
        else:
            raise ValueError("CampfireConnection requires either 'token' or both 'username' and 'password'.")

        me_data = self._request("GET", "users/me", auth=initial_auth)
        user_payload = me_data.get("user") if isinstance(me_data, dict) else None
        if not isinstance(user_payload, dict):
            raise CampfireError("Unexpected response payload from /users/me.json.")

        self.current_user = CampfireUser.from_api(user_payload)
        self._users[self.current_user.id] = self.current_user
        api_token = token or self.current_user.api_auth_token
        if not api_token:
            raise CampfireAuthenticationError("Campfire /users/me.json did not return an api_auth_token.")
        self.auth: tuple[str, str] = (api_token, "x")

    def _request(
        self,
        method: str,
        path: str,
        *,
        json_body: dict[str, Any] | None = None,
        params: dict[str, Any] | None = None,
        auth: tuple[str, str] | None = None,
    ) -> Any:
        url = f"{self.base_url}/{path.lstrip('/')}.json"
        headers = {"Accept": "application/json"}
        if json_body is not None:
            headers["Content-Type"] = "application/json"

        try:
            response = self.session.request(
                method,
                url,
                auth=auth or self.auth,
                headers=headers,
                json=json_body,
                params=params,
                timeout=self.timeout,
            )
        except requests.RequestException as exc:
            raise CampfireError(f"Error communicating with Campfire at {url}: {exc}") from exc

        if response.status_code in (401, 403):
            raise CampfireAuthenticationError(f"Access denied while accessing {url} (HTTP {response.status_code}).")
        if response.status_code == 404:
            raise CampfireError(f"Campfire resource not found: {url}")
        if not 200 <= response.status_code < 300:
            raise CampfireError(f"Campfire API returned HTTP {response.status_code} for {url}.")

        if not response.content or not response.text.strip():
            return None
        try:
            return response.json()
        except ValueError as exc:
            raise CampfireError(f"Invalid JSON response from {url}: {exc}") from exc

    def get_user(self, user_id: int | None = None) -> CampfireUser:
        if user_id is None:
            return self.current_user
        if user_id not in self._users:
            data = self._request("GET", f"users/{user_id}")
            user_payload = data.get("user") if isinstance(data, dict) else None
            if not isinstance(user_payload, dict):
                raise CampfireError(f"Unexpected response payload for user {user_id}.")
            self._users[user_id] = CampfireUser.from_api(user_payload)
        return self._users[user_id]

    def get_rooms(self) -> list[dict[str, Any]]:
        data = self._request("GET", "rooms")
        rooms = data.get("rooms", []) if isinstance(data, dict) else []
        return sorted(rooms, key=lambda room: room.get("name", ""))

    def get_room(self, room_id: int, *, refresh: bool = False) -> CampfireRoomData:
        if refresh or room_id not in self._rooms_by_id:
            data = self._request("GET", f"room/{room_id}")
            room_payload = data.get("room") if isinstance(data, dict) else None
            if not isinstance(room_payload, dict):
                raise CampfireRoomNotFoundError(f"Room {room_id} not found.")
            self._rooms_by_id[room_id] = CampfireRoomData.from_api(room_payload, connection=self)
        return self._rooms_by_id[room_id]

    def get_room_by_name(self, name: str) -> CampfireRoomData:
        target = name.lstrip("#")
        for room_summary in self.get_rooms():
            if room_summary.get("name") == target:
                return self.get_room(int(room_summary["id"]), refresh=True)
        raise CampfireRoomNotFoundError(f"Room '{target}' not found.")

    def post_room_action(self, room_id: int, action: str) -> None:
        self._request("POST", f"room/{room_id}/{action}")

    def speak(self, room_id: int, body: str) -> dict[str, Any] | None:
        message_type = "PasteMessage" if "\n" in body else "TextMessage"
        data = self._request(
            "POST",
            f"room/{room_id}/speak",
            json_body={"message": {"type": message_type, "body": body}},
        )
        return data.get("message") if isinstance(data, dict) else None

    def set_topic(self, room_id: int, topic: str) -> None:
        self._request("PUT", f"room/{room_id}", json_body={"room": {"topic": topic or ""}})
        if room_id in self._rooms_by_id:
            self._rooms_by_id[room_id].topic = topic or ""

    def join_room(
        self,
        name: str,
        msg_callback: Callable[[CampfireMessage], None],
        error_callback: Callable[[Exception, CampfireRoomData], None],
    ) -> tuple[CampfireRoomData, CampfireStream]:
        room_name = name.lstrip("#")
        if room_name in self.rooms:
            return self.rooms[room_name]

        room = self.get_room_by_name(room_name)
        room.join()
        stream = room.get_stream(error_callback=error_callback)
        stream.attach(msg_callback).start()
        self.rooms[room.name] = (room, stream)
        return room, stream

    def leave_room(self, name: str) -> None:
        room_name = name.lstrip("#")
        entry = self.rooms.pop(room_name, None)
        if entry is None:
            return
        room, stream = entry
        stream.stop()
        if stream.is_alive():
            stream.join(timeout=5.0)
        room.leave()

    def close(self) -> None:
        for room_name in list(self.rooms.keys()):
            _, stream = self.rooms.pop(room_name)
            stream.stop()
            if stream.is_alive():
                stream.join(timeout=5.0)
        self.session.close()


class CampfirePerson(Person):
    """Represents a Campfire user identifier."""

    def __init__(self, user: str, user_id: int | None = None, email: str = ""):
        self._user = user
        self._user_id = user_id
        self._email = email

    @property
    def user(self) -> str:
        return self._user

    @property
    def user_id(self) -> int | None:
        return self._user_id

    @property
    def person(self) -> str:
        return self._user

    @property
    def nick(self) -> str:
        return self._user

    @property
    def fullname(self) -> str:
        return self._user

    @property
    def aclattr(self) -> str:
        return self._user

    @property
    def client(self) -> str:
        return ""

    @property
    def email(self) -> str:
        return self._email

    def __str__(self) -> str:
        return self._user

    def __repr__(self) -> str:
        return f"CampfirePerson(user={self._user!r}, user_id={self._user_id!r})"

    def __eq__(self, other: object) -> bool:
        return type(other) is CampfirePerson and self._user == other._user

    def __hash__(self) -> int:
        return hash((self.__class__.__name__, self._user))


CampfireIdentifier = CampfirePerson


class CampfireRoom(Room):
    """Represents a Campfire chatroom."""

    def __init__(
        self,
        name: str,
        room_id: int | None = None,
        bot: "CampfireBackend | None" = None,
    ):
        self._name = name.lstrip("#")
        self._room_id = room_id
        self._bot = bot

    def __getstate__(self) -> dict[str, Any]:
        return {"_name": self._name, "_room_id": self._room_id}

    def __setstate__(self, state: dict[str, Any]) -> None:
        self._name = state["_name"]
        self._room_id = state.get("_room_id")
        self._bot = None

    @property
    def name(self) -> str:
        return self._name

    @property
    def id(self) -> int | None:
        return self._room_id

    def _require_connection(self) -> CampfireConnection:
        if self._bot is None or self._bot.conn is None:
            raise RoomError("Campfire backend is not connected.")
        return self._bot.conn

    def _resolve_room_data(self, *, refresh: bool = False) -> CampfireRoomData:
        conn = self._require_connection()
        if self._room_id is not None:
            return conn.get_room(self._room_id, refresh=refresh)
        room_data = conn.get_room_by_name(self._name)
        self._room_id = room_data.id
        return room_data

    def join(self, username: str | None = None, password: str | None = None) -> None:
        if self._bot is None:
            raise RoomError("Campfire room is not bound to a backend instance.")
        self._bot.join_room(self._name, username=username, password=password)
        if self._bot.conn is not None and self._name in self._bot.conn.rooms:
            self._room_id = self._bot.conn.rooms[self._name][0].id

    def leave(self, reason: str | None = None) -> None:
        if self._bot is None:
            raise RoomError("Campfire room is not bound to a backend instance.")
        self._bot.leave_room(self._name)

    def create(self) -> None:
        raise RoomError("Creating Campfire rooms via the API is not supported.")

    def destroy(self) -> None:
        raise RoomError("Destroying Campfire rooms via the API is not supported.")

    @property
    def exists(self) -> bool:
        conn = self._require_connection()
        try:
            room_data = conn.get_room_by_name(self._name)
        except CampfireRoomNotFoundError:
            return False
        self._room_id = room_data.id
        return True

    @property
    def joined(self) -> bool:
        if self._bot is None or self._bot.conn is None:
            return False
        return self._name in self._bot.conn.rooms

    @property
    def topic(self) -> str:
        if not self.joined:
            raise RoomNotJoinedError(f"Must join room '{self._name}' before reading its topic.")
        return self._resolve_room_data(refresh=True).topic

    @topic.setter
    def topic(self, topic: str) -> None:
        if not self.joined:
            raise RoomNotJoinedError(f"Must join room '{self._name}' before setting its topic.")
        room_data = self._resolve_room_data()
        room_data.set_topic(topic)

    @property
    def occupants(self) -> list["CampfireRoomOccupant"]:
        if not self.joined:
            raise RoomNotJoinedError(f"Must join room '{self._name}' before listing occupants.")
        room_data = self._resolve_room_data(refresh=True)
        return [
            CampfireRoomOccupant(
                user=str(user.get("name", "")),
                room=self,
                user_id=int(user["id"]) if user.get("id") is not None else None,
                email=str(user.get("email_address") or ""),
            )
            for user in room_data.users
        ]

    def invite(self, *args: Any) -> None:
        raise RoomError("Inviting users to Campfire rooms via the API is not supported.")

    def speak(self, text: str) -> dict[str, Any] | None:
        room_data = self._resolve_room_data()
        return room_data.speak(text)

    def __str__(self) -> str:
        return f"#{self._name}"

    def __repr__(self) -> str:
        return f"CampfireRoom(name={self._name!r}, room_id={self._room_id!r})"

    def __eq__(self, other: object) -> bool:
        return isinstance(other, CampfireRoom) and self._name == other._name

    def __hash__(self) -> int:
        return hash((self.__class__.__name__, self._name))


class CampfireRoomOccupant(CampfirePerson, RoomOccupant):
    """Represents a Campfire user inside a specific room."""

    def __init__(
        self,
        user: str,
        room: CampfireRoom,
        user_id: int | None = None,
        email: str = "",
    ):
        super().__init__(user=user, user_id=user_id, email=email)
        self._room = room

    @property
    def room(self) -> CampfireRoom:
        return self._room

    def __str__(self) -> str:
        return f"{self._user}@{self._room}"

    def __repr__(self) -> str:
        return f"CampfireRoomOccupant(user={self._user!r}, room={self._room!r})"

    def __eq__(self, other: object) -> bool:
        return isinstance(other, CampfireRoomOccupant) and self._user == other._user and self._room == other._room

    def __hash__(self) -> int:
        return hash((self.__class__.__name__, self._user, self._room))


class CampfireBackend(ErrBot):
    """Errbot backend for Campfire."""

    def __init__(self, config: Any):
        super().__init__(config)
        identity = getattr(config, "BOT_IDENTITY", None) or {}
        if "subdomain" not in identity:
            raise ValueError("BOT_IDENTITY must define 'subdomain'.")
        self.subdomain: str = identity["subdomain"]
        self.username: str | None = identity.get("username")
        self.password: str | None = identity.get("password")
        self.token: str | None = identity.get("token")
        if not self.token and not (self.username and self.password):
            raise ValueError("BOT_IDENTITY must define either 'token' or both 'username' and 'password'.")

        chatrooms = getattr(config, "CHATROOM_PRESENCE", None)
        if not chatrooms or len(chatrooms) < 1:
            raise ValueError(
                "Your bot needs to join at least one room, please set "
                "CHATROOM_PRESENCE with at least one room in your config."
            )
        first_room = chatrooms[0][0] if isinstance(chatrooms[0], (tuple, list)) else chatrooms[0]
        self.chatroom: str = str(first_room).lstrip("#")
        self.ssl: bool = bool(identity.get("ssl", True))
        self.timeout: float = float(identity.get("timeout", DEFAULT_TIMEOUT))

        self.exit_lock = Condition()
        self.conn: CampfireConnection | None = None
        self.room: CampfireRoom | None = None
        self.bot_identifier: CampfirePerson | None = None

    def _resolve_target_room(self, target: Identifier | None) -> CampfireRoom:
        if isinstance(target, CampfireRoom):
            room = target
        elif isinstance(target, CampfireRoomOccupant):
            room = target.room
        elif self.room is not None:
            room = self.room
        else:
            raise CampfireError("No target Campfire room is available.")

        if room._bot is None:
            room = CampfireRoom(room.name, room_id=room.id, bot=self)
        return room

    def send_message(self, msg: Message) -> None:
        super().send_message(msg)
        if self.conn is None:
            raise CampfireError("Cannot send message before connecting to Campfire.")
        target_room = self._resolve_target_room(msg.to)
        room_data = target_room._resolve_room_data()
        self.conn.speak(room_data.id, msg.body)

    def serve_forever(self) -> None:
        with self.exit_lock:
            self.connect()
            self.connect_callback()
            try:
                log.info("Campfire connected.")
                self.exit_lock.wait()
            except KeyboardInterrupt:
                log.info("Interrupt received, shutting down Campfire backend.")
            finally:
                self.disconnect_callback()
                self.shutdown()

    def connect(self) -> CampfireConnection:
        if self.conn is None:
            self.conn = CampfireConnection(
                subdomain=self.subdomain,
                username=self.username,
                password=self.password,
                ssl=self.ssl,
                token=self.token,
                timeout=self.timeout,
            )
            current_user = self.conn.current_user
            self.bot_identifier = CampfirePerson(
                user=current_user.name or (self.username or ""),
                user_id=current_user.id,
                email=current_user.email_address,
            )
            room_data = self.conn.get_room_by_name(self.chatroom)
            self.room = CampfireRoom(room_data.name, room_id=room_data.id, bot=self)
        return self.conn

    def build_message(self, text: str) -> Message:
        return Message(body=text)

    def build_reply(
        self,
        msg: Message,
        text: str | None = None,
        private: bool = False,
        threaded: bool = False,
    ) -> Message:
        if private:
            log.debug("Campfire does not support direct messages; replying in room instead.")
        target_room: Identifier | None
        if isinstance(msg.to, Room):
            target_room = msg.to
        elif isinstance(msg.frm, RoomOccupant):
            target_room = msg.frm.room
        else:
            target_room = self.room

        response = self.build_message(text or "")
        response.frm = self.bot_identifier
        response.to = target_room
        response.parent = msg
        return response

    def shutdown(self) -> None:
        if self.conn is not None:
            self.conn.close()
            self.conn = None
        super().shutdown()

    def is_from_self(self, msg: Message) -> bool:
        if self.bot_identifier is None or msg.frm is None:
            return False
        if (
            isinstance(msg.frm, CampfirePerson)
            and self.bot_identifier.user_id is not None
            and msg.frm.user_id is not None
        ):
            return msg.frm.user_id == self.bot_identifier.user_id
        return msg.frm.person == self.bot_identifier.person

    def msg_callback(self, message: CampfireMessage) -> None:
        log.debug("Incoming message [%s]", message)
        if not message.is_text():
            return

        user_name = message.user.name if message.user else ""
        user_id = message.user.id if message.user else message.user_id
        user_email = message.user.email_address if message.user else ""

        if message.room is not None:
            room = CampfireRoom(message.room.name, room_id=message.room.id, bot=self)
        elif self.room is not None:
            room = self.room
        else:
            room = CampfireRoom(self.chatroom, room_id=message.room_id, bot=self)

        msg = Message(
            body=message.body or "",
            frm=CampfireRoomOccupant(user=user_name, room=room, user_id=user_id, email=user_email),
            to=room,
        )
        self.callback_message(msg)

    def error_callback(self, error: Exception, room: Any) -> None:
        log.error("Stream STOPPED due to ERROR: %s in room %s", error, room)
        with self.exit_lock:
            self.exit_lock.notify()

    def join_room(self, room: str, username: str | None = None, password: str | None = None) -> None:
        if self.conn is None:
            raise CampfireError("Cannot join room before connecting to Campfire.")
        room_data, _ = self.conn.join_room(room, self.msg_callback, self.error_callback)
        campfire_room = CampfireRoom(room_data.name, room_id=room_data.id, bot=self)
        if self.room is None or self.room.name == campfire_room.name:
            self.room = campfire_room
        self.callback_room_joined(campfire_room)

    def leave_room(self, room: str) -> None:
        if self.conn is None:
            raise CampfireError("Cannot leave room before connecting to Campfire.")
        room_name = room.lstrip("#")
        room_id = self.conn.rooms[room_name][0].id if room_name in self.conn.rooms else None
        self.conn.leave_room(room_name)
        self.callback_room_left(CampfireRoom(room_name, room_id=room_id, bot=self))

    def query_room(self, room: str) -> CampfireRoom:
        room_name = room.lstrip("#")
        room_id: int | None = None
        if self.conn is not None:
            if room_name in self.conn.rooms:
                room_id = self.conn.rooms[room_name][0].id
            else:
                try:
                    room_id = self.conn.get_room_by_name(room_name).id
                except CampfireRoomNotFoundError:
                    room_id = None
        return CampfireRoom(room_name, room_id=room_id, bot=self)

    def rooms(self) -> list[CampfireRoom]:
        if self.conn is None:
            return []
        return [
            CampfireRoom(room_data.name, room_id=room_data.id, bot=self) for room_data, _ in self.conn.rooms.values()
        ]

    def build_identifier(self, txtrep: str) -> Identifier:
        if "@#" in txtrep:
            user_name, room_name = txtrep.split("@#", 1)
            return CampfireRoomOccupant(user=user_name, room=CampfireRoom(room_name, bot=self))
        if txtrep.startswith("#"):
            return CampfireRoom(txtrep[1:], bot=self)
        return CampfirePerson(txtrep)

    def change_presence(self, status: str = ONLINE, message: str = "") -> None:
        log.debug("Campfire does not support custom presence (requested status=%s, message=%r).", status, message)

    @property
    def mode(self) -> str:
        return "campfire"

    def prefix_groupchat_reply(self, message: Message, identifier: Identifier) -> None:
        super().prefix_groupchat_reply(message, identifier)
        message.body = f"@{identifier.nick} {message.body}"
