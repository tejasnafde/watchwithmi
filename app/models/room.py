"""
Room models and data structures for WatchWithMi.
"""

import logging
import time
from datetime import datetime
from typing import Dict, Optional, List, Set
from dataclasses import dataclass, asdict, field, fields
import random
import string

logger = logging.getLogger("watchwithmi.models.room")

# Firestore caps a document at 1 MiB, so only recent chat is saved.
SAVED_CHAT_MESSAGES = 200
# A room saves at least once a minute while anyone is in it. If the last save is
# older than this, nobody was watching, so playback did not move on.
SAVED_PLAYBACK_MAX_GAP_SECONDS = 180


def _from_saved(cls, data: dict):
    """Build a dataclass from saved data, ignoring fields this version does not
    know, so a deploy or rollback can still read older and newer rooms."""
    known = {f.name for f in fields(cls)}
    return cls(**{k: v for k, v in data.items() if k in known})

@dataclass
class MediaState:
    """Represents the current media state in a room."""
    url: str = ""
    type: str = "youtube"  # youtube, video, audio
    state: str = "paused"  # playing, paused
    timestamp: float = 0.0
    last_update: str = ""
    title: str = ""
    is_playlist: bool = False
    playlist_id: str = ""
    playlist_title: str = ""
    playlist_items: List[dict] = field(default_factory=list)
    current_index: int = 0
    # Epoch seconds when `timestamp` was true. While playing, the live position
    # is `timestamp` plus the time elapsed since then.
    updated_at_ts: float = field(default_factory=time.time)

    def position(self, at: Optional[float] = None) -> float:
        """Where playback is now, or was at epoch time `at`."""
        if self.state != "playing":
            return self.timestamp
        return self.timestamp + max(0.0, (at or time.time()) - self.updated_at_ts)

    def to_dict(self) -> dict:
        """Serialize with `timestamp` as the live position, so someone who joins
        mid-video starts where the room is, not at the last play/pause/seek."""
        data = asdict(self)
        data["timestamp"] = self.position()
        del data["updated_at_ts"]
        return data

@dataclass
class ChatMessage:
    """Represents a chat message in a room."""
    user_id: str
    user_name: str
    message: str
    timestamp: str
    message_id: str = ""
    reactions: Dict[str, List[str]] = field(default_factory=dict)

    def to_dict(self) -> dict:
        return asdict(self)

    def add_reaction(self, emoji: str, user_id: str) -> bool:
        """Add a reaction. Returns False if user already reacted with this emoji."""
        if emoji not in self.reactions:
            self.reactions[emoji] = []
        if user_id in self.reactions[emoji]:
            return False
        self.reactions[emoji].append(user_id)
        return True

    def remove_reaction(self, emoji: str, user_id: str) -> bool:
        """Remove a reaction. Returns False if user hasn't reacted with this emoji."""
        if emoji not in self.reactions or user_id not in self.reactions[emoji]:
            return False
        self.reactions[emoji].remove(user_id)
        if not self.reactions[emoji]:
            del self.reactions[emoji]
        return True

@dataclass
class QueueItem:
    """Represents an item in the media queue."""
    id: str              # unique queue item ID
    url: str             # media URL
    title: str           # display title
    media_type: str      # youtube, video, audio, media
    added_by: str        # user_id who added it
    added_by_name: str   # user name
    added_at: float      # timestamp
    thumbnail: str = ""  # optional thumbnail URL

    def to_dict(self) -> dict:
        return asdict(self)


@dataclass
class User:
    """Represents a user in a room."""
    name: str
    joined_at: str
    is_host: bool = False
    can_control: bool = False  # Allows controlling media (DJ permissions)
    video_enabled: bool = False
    audio_enabled: bool = False
    joined_at_ts: float = field(default_factory=time.time)

    def to_dict(self) -> dict:
        return asdict(self)

class Room:
    """Represents a room with all its data and operations."""

    def __init__(self, room_code: str):
        self.room_code = room_code
        self.host_id: Optional[str] = None
        self.users: Dict[str, User] = {}
        # client_id -> sid. Private to each browser tab: whoever holds it can
        # resume that seat, so never put it in to_dict() or a broadcast.
        self.client_ids: Dict[str, str] = {}
        # Roles from a saved room, waiting for their owners to come back.
        self.saved_host: Optional[str] = None
        self.saved_control: Set[str] = set()
        # Whether the person standing in for saved_host has control of their own.
        self.stand_in_control = False
        self.media = MediaState()
        self.chat: List[ChatMessage] = []
        self.queue: List[QueueItem] = []
        self.created_at = datetime.now().isoformat()
        self.analytics_activated = False
        self.analytics_playback = False

        logger.info(f"Room {room_code} created")

    def add_user(self, user_id: str, user_name: str, is_host: bool = False) -> bool:
        """Add a user to the room.

        Host promotion is decided here atomically: a user becomes host if
        and only if the room currently has no host (``self.host_id is None``).
        Callers may pass ``is_host=True`` as a hint, but the model overrides
        it — this prevents two concurrent joiners from both being marked
        host when each saw an empty room before either committed (bug #3 in
        docs/polishing/01-critical-bugs.md).
        """
        try:
            # Atomic host check BEFORE any mutation: whoever gets here while
            # host_id is None wins the host role. Subsequent joiners stay
            # non-host regardless of the caller-supplied flag.
            becomes_host = self.host_id is None

            user = User(
                name=user_name,
                joined_at=datetime.now().isoformat(),
                is_host=becomes_host,
                can_control=becomes_host,  # Hosts ALWAYS have control
            )

            self.users[user_id] = user

            if becomes_host:
                self.host_id = user_id
                self.stand_in_control = False

            logger.info(
                f"User {user_name} ({user_id}) joined room {self.room_code} "
                f"(host: {self.users[user_id].is_host}, requested_host={is_host})"
            )
            return True
        except Exception as e:
            logger.error(f"Failed to add user {user_name} to room {self.room_code}: {e}")
            return False

    def snapshot(self) -> dict:
        """Everything needed to rebuild the room after a restart. Holds
        client_ids, so it goes to the room store and never to a browser."""
        by_sid = {sid: client for client, sid in self.client_ids.items()}
        control = {
            by_sid[sid] for sid, u in self.users.items() if sid in by_sid
            and (self.stand_in_control if self.saved_host and sid == self.host_id else u.can_control)
        }
        return {
            'media': asdict(self.media),
            'chat': [msg.to_dict() for msg in self.chat[-SAVED_CHAT_MESSAGES:]],
            'queue': [item.to_dict() for item in self.queue],
            'created_at': self.created_at,
            'analytics_activated': self.analytics_activated,
            'analytics_playback': self.analytics_playback,
            'host': self.saved_host or by_sid.get(self.host_id),
            'control': sorted(control | self.saved_control),
        }

    @classmethod
    def restore(cls, room_code: str, data: dict) -> "Room":
        """Rebuild a saved room. It starts empty; people rejoin into it."""
        room = cls(room_code)
        room.media = _from_saved(MediaState, data['media'])
        if room.media.state == 'playing' and time.time() - data['saved_at'] > SAVED_PLAYBACK_MAX_GAP_SECONDS:
            room.media.timestamp = room.media.position(data['saved_at'])
            room.media.state = 'paused'
        room.chat = [_from_saved(ChatMessage, msg) for msg in data.get('chat', [])]
        room.queue = [_from_saved(QueueItem, item) for item in data.get('queue', [])]
        room.created_at = data.get('created_at', room.created_at)
        room.analytics_activated = data.get('analytics_activated', False)
        room.analytics_playback = data.get('analytics_playback', False)
        room.saved_host = data.get('host')
        room.saved_control = set(data.get('control', []))
        return room

    def claim_saved_role(self, client_id: str, user_id: str) -> None:
        """Give someone back the role they had before a restart. Until the host
        returns, whoever came back first is standing in."""
        if client_id in self.saved_control:
            self.saved_control.discard(client_id)
            self.users[user_id].can_control = True
            if self.host_id == user_id:
                self.stand_in_control = True
        if client_id == self.saved_host:
            self.saved_host = None
            if self.host_id in self.users and self.host_id != user_id:
                stand_in = self.users[self.host_id]
                stand_in.is_host = False
                stand_in.can_control = self.stand_in_control
            self.host_id = user_id
            self.users[user_id].is_host = self.users[user_id].can_control = True

    def resume_user(self, client_id: str, new_id: str) -> Optional[str]:
        """Move a returning client's seat (host role, control) to its new
        socket. Returns the old sid, or None if the client has no seat here."""
        old_id = self.client_ids.get(client_id)
        if old_id not in self.users:
            return None
        if old_id != new_id:
            user = self.users.pop(old_id)
            # The new page starts with its camera and mic off.
            user.video_enabled = user.audio_enabled = False
            self.users[new_id] = user
            if self.host_id == old_id:
                self.host_id = new_id
            self.client_ids[client_id] = new_id
        return old_id

    def remove_user(self, user_id: str) -> Optional[str]:
        """Remove a user from the room. Returns new host ID if host changed."""
        if user_id not in self.users:
            return None

        user_name = self.users[user_id].name
        was_host = self.users[user_id].is_host
        del self.users[user_id]
        self.client_ids = {c: s for c, s in self.client_ids.items() if s != user_id}

        logger.info(f"User {user_name} ({user_id}) left room {self.room_code}")

        # Handle host change
        if was_host and self.users:
            # Transfer host status to the user who joined earliest
            new_host_id = min(self.users, key=lambda uid: self.users[uid].joined_at_ts)
            self.host_id = new_host_id
            self.stand_in_control = self.users[new_host_id].can_control
            self.users[new_host_id].is_host = True
            self.users[new_host_id].can_control = True  # New host gets control
            logger.info(f"New host in room {self.room_code}: {self.users[new_host_id].name}")
            return new_host_id
        elif not self.users:
            logger.info(f"Room {self.room_code} is now empty")
            self.host_id = None  # Clear host when empty

        return None

    def add_message(self, user_id: str, message: str) -> Optional[ChatMessage]:
        """Add a chat message to the room."""
        if user_id not in self.users:
            return None

        chat_message = ChatMessage(
            user_id=user_id,
            user_name=self.users[user_id].name,
            message=message,
            timestamp=datetime.now().isoformat(),
            message_id=f"{user_id}_{int(time.time() * 1000)}"
        )

        self.chat.append(chat_message)
        logger.debug(f"Message in room {self.room_code}: {self.users[user_id].name}: {message}")
        return chat_message

    def get_message(self, message_id: str) -> Optional[ChatMessage]:
        """Find a message by ID in the chat history."""
        for msg in self.chat:
            if msg.message_id == message_id:
                return msg
        return None

    def toggle_reaction(self, message_id: str, emoji: str, user_id: str) -> Optional[Dict]:
        """Toggle a reaction on a message. Returns updated reactions dict or None if message not found."""
        msg = self.get_message(message_id)
        if not msg:
            return None
        if not msg.remove_reaction(emoji, user_id):
            msg.add_reaction(emoji, user_id)
        return msg.reactions

    def grant_control(self, user_id: str, enabled: bool) -> bool:
        """Grant or revoke control (DJ) permissions."""
        if user_id not in self.users:
            return False

        # Optional: Prevent revoking from host
        if self.users[user_id].is_host and not enabled:
            return False

        self.users[user_id].can_control = enabled
        logger.info(f"Control {'granted to' if enabled else 'revoked from'} {self.users[user_id].name} in {self.room_code}")
        return True

    def add_to_queue(self, item: QueueItem) -> bool:
        """Append an item to the queue. Max 50 items."""
        if len(self.queue) >= 50:
            return False
        self.queue.append(item)
        logger.info(f"Queue item '{item.title}' added by {item.added_by_name} in room {self.room_code} (queue size: {len(self.queue)})")
        return True

    def remove_from_queue(self, item_id: str, requester_id: str) -> bool:
        """Remove an item from the queue. Only the adder, host, or users with can_control can remove."""
        for i, item in enumerate(self.queue):
            if item.id == item_id:
                # Check permissions: item adder, host, or DJ
                if (requester_id == item.added_by or
                        requester_id == self.host_id or
                        (requester_id in self.users and self.users[requester_id].can_control)):
                    self.queue.pop(i)
                    logger.info(f"Queue item '{item.title}' removed by {requester_id} in room {self.room_code}")
                    return True
                return False
        return False

    def reorder_queue(self, item_id: str, new_index: int, requester_id: str) -> bool:
        """Move a queue item to a new position. Only host/can_control users can reorder."""
        if requester_id not in self.users:
            return False
        if requester_id != self.host_id and not self.users[requester_id].can_control:
            return False

        for i, item in enumerate(self.queue):
            if item.id == item_id:
                self.queue.pop(i)
                new_index = max(0, min(new_index, len(self.queue)))
                self.queue.insert(new_index, item)
                logger.info(f"Queue item '{item.title}' moved to index {new_index} in room {self.room_code}")
                return True
        return False

    def pop_next_from_queue(self) -> Optional[QueueItem]:
        """Remove and return the first item from the queue."""
        if not self.queue:
            return None
        return self.queue.pop(0)

    def clear_queue(self, requester_id: str) -> bool:
        """Clear all items from the queue. Host only."""
        if requester_id != self.host_id:
            return False
        self.queue.clear()
        logger.info(f"Queue cleared by host in room {self.room_code}")
        return True

    def update_media(self, url: str = None, media_type: str = None,
                    state: str = None, timestamp: float = None,
                    title: str = None, is_playlist: bool = None,
                    playlist_id: str = None, playlist_title: str = None,
                    playlist_items: List[dict] = None, current_index: int = None) -> None:
        """Update media state."""
        # Bank the time played so far, so an update that carries no timestamp
        # (title, playlist) does not rewind the room.
        self.media.timestamp = self.media.position()
        self.media.updated_at_ts = time.time()

        if url is not None:
            self.media.url = url
            logger.info(f"Media changed in room {self.room_code}: {url}")

        if media_type is not None:
            self.media.type = media_type

        if state is not None:
            self.media.state = state
            logger.debug(f"Media state in room {self.room_code}: {state}")

        if timestamp is not None:
            self.media.timestamp = timestamp

        if title is not None:
            self.media.title = title

        if is_playlist is not None:
            self.media.is_playlist = is_playlist

        if playlist_id is not None:
            self.media.playlist_id = playlist_id

        if playlist_title is not None:
            self.media.playlist_title = playlist_title

        if playlist_items is not None:
            self.media.playlist_items = playlist_items

        if current_index is not None:
            self.media.current_index = current_index

        self.media.last_update = datetime.now().isoformat()

    def to_dict(self) -> dict:
        """Convert room to dictionary for JSON serialization."""
        return {
            'room_code': self.room_code,
            'host': self.host_id,
            'users': {uid: user.to_dict() for uid, user in self.users.items()},
            'media': self.media.to_dict(),
            'chat': [msg.to_dict() for msg in self.chat],
            'queue': [item.to_dict() for item in self.queue],
            'created_at': self.created_at
        }

    @property
    def user_count(self) -> int:
        """Get the number of users in the room."""
        return len(self.users)

    @property
    def is_empty(self) -> bool:
        """Check if the room is empty."""
        return len(self.users) == 0

def generate_room_code(length: int = 6) -> str:
    """Generate a unique room code."""
    return ''.join(random.choices(string.ascii_uppercase + string.digits, k=length))
