"""
Room management service for WatchWithMi.
"""

import asyncio
import json
import logging
from typing import Dict, Optional, Set, Tuple
import time
import uuid
from ..models.room import Room, QueueItem, generate_room_code
from .room_store import (
    SAVED_ROOM_TTL_SECONDS,
    StoreConflict,
    StoreUnavailable,
    is_storable_code,
)
from ..config import MAX_USERS_PER_ROOM, ROOM_CODE_LENGTH

logger = logging.getLogger("watchwithmi.services.room_manager")

SAVE_HEARTBEAT_SECONDS = 60

class RoomManager:
    """Manages all room operations and state."""

    def __init__(self, store=None):
        self._rooms: Dict[str, Room] = {}
        # Optional RoomStore. Without one, rooms live only in memory.
        self._store = store
        self._last_saved: Dict[str, Tuple[str, float]] = {}  # code -> (json, when)
        self._closing: Dict[str, Dict] = {}  # emptied rooms not saved yet
        self._versions: Dict[str, Optional[str]] = {}  # stored version we last saw
        self._unsaved: Set[str] = set()  # rooms we must not write
        self._owner = uuid.uuid4().hex
        self._load_lock = asyncio.Lock()
        self._user_sessions: Dict[str, Dict] = {}
        logger.info("RoomManager initialized")

    def create_room(self, host_name: str, requested_code: Optional[str] = None) -> str:
        """Create a new room and return the room code."""
        if requested_code:
            requested_code = requested_code.upper()
            if requested_code not in self._rooms:
                room_code = requested_code
            else:
                room_code = self._generate_unique_room_code()
        else:
            room_code = self._generate_unique_room_code()

        room = Room(room_code)
        self._rooms[room_code] = room
        self._closing.pop(room_code, None)

        logger.info(f"Created room {room_code} for host {host_name}")
        return room_code

    def get_room(self, room_code: str) -> Optional[Room]:
        """Get a room by its code."""
        return self._rooms.get(room_code.upper())

    def join_room(self, room_code: str, user_id: str, user_name: str,
                  is_host: bool = False, client_id: Optional[str] = None) -> bool:
        """Add a user to a room, or give a returning client its seat back."""
        room_code = room_code.upper()
        room = self.get_room(room_code)

        if not room:
            logger.warning(f" Attempted to join non-existent room {room_code}")
            return False

        session = {'room_code': room_code, 'user_name': user_name}

        old_id = room.resume_user(client_id, user_id) if client_id else None
        if old_id:
            room.users[user_id].name = user_name
            if old_id != user_id:
                self._user_sessions.pop(old_id, None)
            self._user_sessions[user_id] = session
            logger.info(f"{user_name} resumed their seat in {room_code} ({old_id} -> {user_id})")
            return True

        if user_id not in room.users and room.user_count >= MAX_USERS_PER_ROOM:
            logger.warning(f" Room {room_code} is full ({MAX_USERS_PER_ROOM} users)")
            return False

        # Names are not identities: two people may share one, so a matching
        # name never evicts anyone. A dropped socket without a client_id is
        # removed by the disconnect grace period.
        success = room.add_user(user_id, user_name, is_host)
        if success:
            if client_id:
                room.client_ids[client_id] = user_id
                room.claim_saved_role(client_id, user_id)
            self._user_sessions[user_id] = session
            logger.debug(f"User session updated for {user_id} in {room_code}")

        return success

    def leave_room(self, room_code: str, user_id: str) -> Optional[str]:
        """Remove a user from a room. Returns new host ID if host changed."""
        room = self.get_room(room_code)
        if not room:
            return None

        if self._store and room_code.upper() not in self._unsaved and set(room.users) == {user_id}:
            # Last one out. Save now, while we still know who was host, and
            # stop playback where it was when they left, not after the grace period.
            left_at = (self.get_user_session(user_id) or {}).get('left_at')
            room.update_media(state='paused', timestamp=room.media.position(left_at))
            self._closing[room_code.upper()] = {**room.snapshot(), 'saved_at': time.time()}

        new_host_id = room.remove_user(user_id)

        # Remove user session
        if user_id in self._user_sessions:
            del self._user_sessions[user_id]

        # Clean up empty rooms
        if room.is_empty:
            if room_code in self._rooms:
                del self._rooms[room_code]
                logger.info(f" Cleaned up empty room {room_code}")

        return new_host_id

    async def load_room(self, room_code: str) -> Optional[Room]:
        """Get a room from memory, or bring it back from the store. Raises
        StoreUnavailable if a saved room might exist but cannot be read."""
        room_code = room_code.upper()
        if self.get_room(room_code) or not self._store or not is_storable_code(room_code):
            return self.get_room(room_code)

        # ponytail: one lock for all rooms, so a slow read delays other loads by
        # a few seconds. Lock per code if that is ever noticeable.
        async with self._load_lock:
            room = self.get_room(room_code)
            if room:
                return room
            data = self._closing.get(room_code)
            if not data:
                data = await self._claim(room_code)
            if self.get_room(room_code) or not data:
                return self.get_room(room_code)
            try:
                room = Room.restore(room_code, data)
            except Exception as e:
                logger.error(f"Saved room {room_code} is unreadable, starting fresh: {e}")
                return None
            self._rooms[room_code] = room
            self._closing.pop(room_code, None)
            logger.info(f"Restored saved room {room_code}")
            return room

    async def _claim(self, code: str) -> Optional[Dict]:
        """Read a saved room and take over saving it. During a deploy the old
        process may still hold it; our write makes its next save conflict."""
        for _ in range(3):
            data, version = await self._store.get(code)
            self._unsaved.discard(code)
            self._versions[code] = version
            if not data or time.time() - data.get('saved_at', 0) > SAVED_ROOM_TTL_SECONDS:
                return None
            try:
                self._versions[code] = await self._store.put(code, {**data, 'owner': self._owner}, version)
                return data
            except StoreConflict:
                continue
            except Exception as e:
                raise StoreUnavailable(str(e)) from e
        raise StoreUnavailable(f"{code} kept changing")

    def keep_unsaved(self, room_code: str) -> None:
        """Keep a room in memory only, so it cannot replace a saved one that we
        failed to read."""
        self._unsaved.add(room_code.upper())

    def discard_if_empty(self, room_code: str) -> None:
        """Drop a room that was restored for someone who then went away."""
        room = self.get_room(room_code)
        if room and room.is_empty:
            del self._rooms[room_code.upper()]

    async def save_rooms(self) -> int:
        """Save rooms that changed, plus a heartbeat for the rest. Returns how
        many were written. A failed write is retried on the next call."""
        if not self._store:
            return 0

        written = 0
        codes = [c for c, room in self._rooms.items() if not room.is_empty] + list(self._closing)
        for code in codes:
            if code in self._unsaved or not is_storable_code(code):
                self._closing.pop(code, None)
                continue
            try:
                written += await self._save(code)
            except Exception as e:  # one bad room must not stop the others
                logger.error(f"Could not save room {code}: {e}")
        return written

    async def _save(self, code: str) -> bool:
        room, closing = self.get_room(code), self._closing.get(code)
        if room and not room.is_empty:
            data = room.snapshot()
        elif closing:
            data = closing
        else:
            return False

        now = time.time()
        body = json.dumps(data, sort_keys=True)
        last_body, last_time = self._last_saved.get(code, ("", 0.0))
        if data is not closing and body == last_body and now - last_time < SAVE_HEARTBEAT_SECONDS:
            return False

        try:
            version = await self._store.put(
                code, {'saved_at': now, **data, 'owner': self._owner}, self._versions.get(code))
        except StoreConflict:
            # Either our own write landed but its reply was lost, or a newer
            # process has the room now and ours is the stale copy.
            saved, version = await self._store.get(code)
            if saved and saved.get('owner') == self._owner:
                self._versions[code] = version
            else:
                logger.warning(f"Room {code} is held by another process, no longer saving it")
                self._unsaved.add(code)
                self._closing.pop(code, None)
            return False

        self._versions[code] = version
        self._last_saved[code] = (body, now)
        if closing and self._closing.get(code) is closing:
            del self._closing[code]
            if not self.get_room(code):
                self._last_saved.pop(code, None)
                self._versions.pop(code, None)
        return True

    def mark_away(self, user_id: str) -> None:
        """Note when a socket dropped; the user is removed after a grace period."""
        session = self.get_user_session(user_id)
        if session:
            session['left_at'] = time.time()

    def get_user_session(self, user_id: str) -> Optional[Dict]:
        """Get user session data."""
        return self._user_sessions.get(user_id)

    def update_user_session(self, user_id: str, session_data: Dict) -> None:
        """Update user session data."""
        if user_id in self._user_sessions:
            self._user_sessions[user_id].update(session_data)
        else:
            self._user_sessions[user_id] = session_data

    def send_message(self, user_id: str, message: str) -> Optional[tuple]:
        """Send a chat message. Returns (room_code, chat_message) if successful."""
        session = self.get_user_session(user_id)
        if not session or not session.get('room_code'):
            return None

        room_code = session['room_code']
        room = self.get_room(room_code)
        if not room:
            return None

        chat_message = room.add_message(user_id, message)
        if chat_message:
            return room_code, chat_message

        return None

    def update_media(self, user_id: str, **media_updates) -> Optional[str]:
        """Update media state. Returns room_code if successful."""
        session = self.get_user_session(user_id)
        if not session or not session.get('room_code'):
            return None

        room_code = session['room_code']
        room = self.get_room(room_code)
        if not room:
            return None

        # Check if user has permission to control media
        if user_id not in room.users or not room.users[user_id].can_control:
            logger.warning(f"🚫 User {user_id} attempted media update without control permissions in room {room_code}")
            return None

        room.update_media(**media_updates)
        return room_code

    def set_user_control(self, requester_id: str, target_id: str, enabled: bool) -> bool:
        """Set control permissions for a target user. Only host can do this."""
        session = self.get_user_session(requester_id)
        if not session:
            return False

        room_code = session.get('room_code')
        room = self.get_room(room_code) if room_code else None

        if not room:
            return False

        # Only the actual room creator/host can grant/revoke control
        if room.host_id != requester_id:
            logger.warning(f"🚫 User {requester_id} (non-host) tried to manage controls in room {room_code}")
            return False

        return room.grant_control(target_id, enabled)

    def toggle_reaction(self, user_id: str, message_id: str, emoji: str) -> Optional[Tuple[str, str, Dict]]:
        """Toggle a reaction on a message. Returns (room_code, message_id, updated_reactions) or None."""
        session = self.get_user_session(user_id)
        if not session or not session.get('room_code'):
            return None

        room_code = session['room_code']
        room = self.get_room(room_code)
        if not room:
            return None

        updated_reactions = room.toggle_reaction(message_id, emoji, user_id)
        if updated_reactions is None:
            return None

        return room_code, message_id, updated_reactions

    def add_to_queue(self, user_id: str, url: str, title: str, media_type: str, thumbnail: str = "") -> Optional[Tuple[str, QueueItem]]:
        """Add an item to the room queue. Returns (room_code, queue_item) or None."""
        session = self.get_user_session(user_id)
        if not session or not session.get('room_code'):
            return None

        room_code = session['room_code']
        room = self.get_room(room_code)
        if not room or user_id not in room.users:
            return None

        item = QueueItem(
            id=str(uuid.uuid4()),
            url=url,
            title=title,
            media_type=media_type,
            added_by=user_id,
            added_by_name=room.users[user_id].name,
            added_at=time.time(),
            thumbnail=thumbnail,
        )

        if room.add_to_queue(item):
            return room_code, item
        return None

    def remove_from_queue(self, user_id: str, item_id: str) -> Optional[str]:
        """Remove an item from the room queue. Returns room_code or None."""
        session = self.get_user_session(user_id)
        if not session or not session.get('room_code'):
            return None

        room_code = session['room_code']
        room = self.get_room(room_code)
        if not room or user_id not in room.users:
            return None

        if room.remove_from_queue(item_id, user_id):
            return room_code
        return None

    def reorder_queue(self, user_id: str, item_id: str, new_index: int) -> Optional[str]:
        """Reorder a queue item. Returns room_code or None."""
        session = self.get_user_session(user_id)
        if not session or not session.get('room_code'):
            return None

        room_code = session['room_code']
        room = self.get_room(room_code)
        if not room or user_id not in room.users:
            return None

        if room.reorder_queue(item_id, new_index, user_id):
            return room_code
        return None

    def play_next_from_queue(self, user_id: str) -> Optional[Tuple[str, QueueItem]]:
        """Pop the next queue item. Only host/can_control. Returns (room_code, item) or None."""
        session = self.get_user_session(user_id)
        if not session or not session.get('room_code'):
            return None

        room_code = session['room_code']
        room = self.get_room(room_code)
        if not room or user_id not in room.users:
            return None

        # Permission check: host or DJ
        if user_id != room.host_id and not room.users[user_id].can_control:
            return None

        item = room.pop_next_from_queue()
        if item:
            return room_code, item
        return None

    def clear_queue(self, user_id: str) -> Optional[str]:
        """Clear the entire queue. Host only. Returns room_code or None."""
        session = self.get_user_session(user_id)
        if not session or not session.get('room_code'):
            return None

        room_code = session['room_code']
        room = self.get_room(room_code)
        if not room or user_id not in room.users:
            return None

        if room.clear_queue(user_id):
            return room_code
        return None

    def is_user_host(self, user_id: str) -> bool:
        """Check if a user is the host of their room."""
        session = self.get_user_session(user_id)
        if not session:
            return False

        room = self.get_room(session.get('room_code', ''))
        if not room or user_id not in room.users:
            return False

        return room.users[user_id].is_host

    def _generate_unique_room_code(self) -> str:
        """Generate a unique room code."""
        while True:
            code = generate_room_code(ROOM_CODE_LENGTH)
            if code not in self._rooms:
                return code

    def get_room_stats(self) -> Dict:
        """Get statistics about all rooms."""
        total_rooms = len(self._rooms)
        total_users = sum(room.user_count for room in self._rooms.values())

        return {
            'total_rooms': total_rooms,
            'total_users': total_users,
            'rooms': {code: room.user_count for code, room in self._rooms.items()}
        }

    def cleanup_empty_rooms(self) -> int:
        """Clean up empty rooms. Returns number of rooms cleaned."""
        empty_rooms = [code for code, room in self._rooms.items() if room.is_empty]

        for room_code in empty_rooms:
            del self._rooms[room_code]
            logger.info(f" Cleaned up empty room {room_code}")

        return len(empty_rooms)

    def cleanup_stale_sessions(self, active_sids) -> int:
        """Remove users whose ``sid`` isn't in the live Socket.IO session
        set. Returns the number of user entries dropped.

        Sockets that vanish without a clean disconnect (network drops,
        mobile backgrounding, tab close mid-handshake) can leave ghost
        entries in the room's users map. A periodic sweep that consults
        ``AsyncServer.manager.get_participants(...)`` and invokes this
        method keeps the view honest.

        Orphaned rooms (empty after cleanup) are deleted in the same
        pass, so the caller doesn't need to follow up with
        ``cleanup_empty_rooms``.

        See docs/polishing/06-deployment-scaling.md bug "No cleanup job
        for orphaned sessions".
        """
        active = set(active_sids) if not isinstance(active_sids, set) else active_sids
        removed = 0

        for room_code in list(self._rooms.keys()):
            room = self._rooms[room_code]
            stale = [sid for sid in list(room.users.keys()) if sid not in active]
            for sid in stale:
                # Use the existing leave_room path so host-transfer and
                # session-dict cleanup stay in one place.
                self.leave_room(room_code, sid)
                removed += 1

        return removed
