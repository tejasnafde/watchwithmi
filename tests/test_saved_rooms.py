"""Rooms survive a restart: a second RoomManager on the same store stands in for
the new process."""

import json
import time
from unittest.mock import AsyncMock, patch

import pytest

from app.handlers.socket_events import SocketEventHandler
from app.services.room_manager import RoomManager
from app.services.room_store import StoreConflict, StoreUnavailable

HOST, DJ, GUEST = "h" * 32, "d" * 32, "g" * 32


class FakeStore:
    """Checks versions the way Firestore preconditions do."""

    def __init__(self):
        self.docs = {}
        self.versions = {}
        self.writes = 0

    async def get(self, code):
        if code not in self.docs:
            return None, None
        return json.loads(self.docs[code]), self.versions[code]

    async def put(self, code, data, version):
        if self.versions.get(code) != version:
            raise StoreConflict(code)
        body = json.dumps(data)
        self.writes += 1
        self.docs[code], self.versions[code] = body, str(self.writes)
        return self.versions[code]


@pytest.fixture
def store():
    return FakeStore()


def _room(store, state="playing", timestamp=100):
    rm = RoomManager(store)
    rm.create_room("Alice", "ABC123")
    rm.join_room("ABC123", "s1", "Alice", client_id=HOST)
    rm.join_room("ABC123", "s2", "Dee", client_id=DJ)
    rm.set_user_control("s1", "s2", True)
    rm.update_media("s1", url="https://youtu.be/abc", state=state, timestamp=timestamp)
    rm.send_message("s1", "hello")
    rm.add_to_queue("s1", "https://youtu.be/next", "Next", "youtube")
    return rm


@pytest.mark.asyncio
async def test_room_survives_restart(store):
    await _room(store).save_rooms()
    room = await RoomManager(store).load_room("abc123")
    assert room.media.url == "https://youtu.be/abc"
    assert room.media.position() == pytest.approx(100, abs=1)
    assert [m.message for m in room.chat] == ["hello"]
    assert [q.title for q in room.queue] == ["Next"]


@pytest.mark.asyncio
async def test_roles_return_to_their_owners(store):
    await _room(store).save_rooms()
    rm = RoomManager(store)
    room = await rm.load_room("ABC123")
    rm.join_room("ABC123", "n3", "Gus", client_id=GUEST)
    assert room.host_id == "n3"  # stands in until the host is back
    rm.join_room("ABC123", "n2", "Dee", client_id=DJ)
    assert room.users["n2"].can_control and not room.users["n2"].is_host
    rm.join_room("ABC123", "n1", "Alice", client_id=HOST)
    assert room.host_id == "n1"
    assert [sid for sid, u in room.users.items() if u.is_host] == ["n1"]


@pytest.mark.asyncio
async def test_host_is_remembered_across_two_restarts(store):
    await _room(store).save_rooms()
    rm = RoomManager(store)
    await rm.load_room("ABC123")
    rm.join_room("ABC123", "n3", "Gus", client_id=GUEST)
    await rm.save_rooms()
    rm = RoomManager(store)
    room = await rm.load_room("ABC123")
    rm.join_room("ABC123", "n1", "Alice", client_id=HOST)
    assert room.host_id == "n1"


@pytest.mark.asyncio
async def test_everyone_leaving_pauses_and_keeps_the_room(store):
    rm = _room(store)
    rm.leave_room("ABC123", "s2")
    rm.leave_room("ABC123", "s1")
    assert rm.get_room("ABC123") is None
    await rm.save_rooms()
    room = await RoomManager(store).load_room("ABC123")
    assert room.media.state == "paused"
    assert room.saved_host == HOST


@pytest.mark.asyncio
async def test_playback_does_not_run_on_after_a_long_outage(store):
    await _room(store).save_rooms()
    doc = json.loads(store.docs["ABC123"])
    doc["saved_at"] -= 3600
    doc["media"]["updated_at_ts"] -= 3600 + 20  # played 20 s before the last save
    store.docs["ABC123"] = json.dumps(doc)
    room = await RoomManager(store).load_room("ABC123")
    assert room.media.state == "paused"
    assert room.media.timestamp == pytest.approx(120, abs=1)


@pytest.mark.asyncio
async def test_unchanged_rooms_are_not_rewritten(store):
    rm = _room(store)
    assert await rm.save_rooms() == 1
    assert await rm.save_rooms() == 0


@pytest.mark.asyncio
async def test_failed_save_is_retried(store):
    rm = _room(store)
    with patch.object(store, "put", AsyncMock(side_effect=OSError("down"))):
        assert await rm.save_rooms() == 0
    assert await rm.save_rooms() == 1


@pytest.mark.asyncio
async def test_expired_room_is_not_restored(store):
    await _room(store).save_rooms()
    with patch("app.services.room_manager.time.time", return_value=time.time() + 25 * 3600):
        assert await RoomManager(store).load_room("ABC123") is None


@pytest.mark.asyncio
async def test_codes_that_could_leave_the_collection_never_reach_the_store(store):
    store.get = AsyncMock(return_value=(None, None))
    rm = RoomManager(store)
    for code in ("../USERS/1", "A/B", "..", "", "A" * 33):
        assert await rm.load_room(code) is None
    store.get.assert_not_called()
    rm.create_room("Mal", "../X/Y")
    rm.join_room("../X/Y", "s1", "Mal")
    assert await rm.save_rooms() == 0


@pytest.mark.asyncio
async def test_join_after_restart_does_not_leak_client_ids(store):
    await _room(store).save_rooms()
    sio = AsyncMock()
    sio.on = lambda *_: (lambda f: f)
    handler = SocketEventHandler(sio, RoomManager(store))
    await handler.handle_join_room("n1", {"room_code": "ABC123", "user_name": "Alice", "client_id": HOST})
    sent = str(sio.emit.call_args_list)
    assert "room_joined" in sent and "https://youtu.be/abc" in sent
    assert HOST not in sent and DJ not in sent


def _handler(rm):
    sio = AsyncMock()
    sio.on = lambda *_: (lambda f: f)
    return SocketEventHandler(sio, rm), sio


JOIN = {"room_code": "ABC123", "user_name": "Alice", "client_id": HOST}


@pytest.mark.asyncio
async def test_failed_read_never_replaces_the_saved_room(store):
    await _room(store).save_rooms()
    before = store.docs["ABC123"]
    rm = RoomManager(store)
    handler, sio = _handler(rm)
    with patch.object(store, "get", AsyncMock(side_effect=StoreUnavailable("down"))):
        await handler.handle_join_room("n1", JOIN)
        sio.emit.assert_called_once_with("error", {"message": "Room temporarily unavailable"}, room="n1")
        # The client gives up retrying and creates. It works, but in memory only.
        await handler.handle_create_room("n1", JOIN)
    assert rm.get_room("ABC123")
    await rm.save_rooms()
    rm.leave_room("ABC123", "n1")
    await rm.save_rooms()
    assert store.docs["ABC123"] == before


@pytest.mark.asyncio
async def test_create_joins_a_room_that_turns_out_to_be_saved(store):
    await _room(store).save_rooms()
    rm = RoomManager(store)
    handler, _ = _handler(rm)
    await handler.handle_create_room("n1", JOIN)
    assert rm.get_room("ABC123").media.url == "https://youtu.be/abc"
    assert rm.get_room("ABC123").host_id == "n1"


@pytest.mark.asyncio
async def test_old_process_cannot_overwrite_the_new_one(store):
    old = _room(store)
    await old.save_rooms()
    new = RoomManager(store)
    await new.load_room("ABC123")
    new.join_room("ABC123", "n1", "Alice", client_id=HOST)

    old.send_message("s2", "said on the old process")
    assert await old.save_rooms() == 0
    new.send_message("n1", "said on the new process")
    assert await new.save_rooms() == 1
    old.leave_room("ABC123", "s1")
    old.leave_room("ABC123", "s2")
    assert await old.save_rooms() == 0
    assert "said on the new process" in store.docs["ABC123"]


@pytest.mark.asyncio
async def test_saving_continues_when_a_reply_was_lost(store):
    rm = _room(store)
    real = store.put

    async def lands_but_times_out(*args):
        await real(*args)
        raise TimeoutError

    with patch.object(store, "put", lands_but_times_out):
        await rm.save_rooms()
    await rm.save_rooms()  # conflicts with our own write and learns its version
    rm.send_message("s1", "still saved")
    assert await rm.save_rooms() == 1
    assert "still saved" in store.docs["ABC123"]


@pytest.mark.asyncio
async def test_one_unsaveable_room_does_not_stop_the_others(store):
    rm = RoomManager(store)
    for code in ("BAD", "GOOD"):
        rm.create_room("A", code)
        rm.join_room(code, f"sid_{code}", "A")
    rm.get_room("BAD").media.title = b"bytes"
    assert await rm.save_rooms() == 1
    assert "GOOD" in store.docs


@pytest.mark.asyncio
async def test_bad_title_and_timestamp_are_not_stored(store):
    rm = _room(store)
    handler, _ = _handler(rm)
    await handler.handle_media_control("s1", {"action": "change", "url": "https://youtu.be/x", "title": b"\x00"})
    for bad in ("12", None, float("nan"), True):
        await handler.handle_media_control("s1", {"action": "seek", "timestamp": bad})
    media = rm.get_room("ABC123").media
    assert media.title == "" and media.timestamp == 0


@pytest.mark.asyncio
async def test_time_after_the_last_person_left_is_not_counted(store):
    rm = _room(store)
    rm.leave_room("ABC123", "s2")
    rm.mark_away("s1")
    with patch("app.services.room_manager.time.time", return_value=time.time() + 900):
        rm.leave_room("ABC123", "s1")
    assert rm._closing["ABC123"]["media"]["timestamp"] == pytest.approx(100, abs=1)


@pytest.mark.asyncio
async def test_stand_in_host_gives_control_back(store):
    await _room(store).save_rooms()
    rm = RoomManager(store)
    room = await rm.load_room("ABC123")
    rm.join_room("ABC123", "n3", "Gus", client_id=GUEST)
    assert GUEST not in room.snapshot()["control"]
    rm.join_room("ABC123", "n1", "Alice", client_id=HOST)
    assert not room.users["n3"].can_control


@pytest.mark.asyncio
async def test_stand_in_who_already_had_control_keeps_it(store):
    await _room(store).save_rooms()
    rm = RoomManager(store)
    room = await rm.load_room("ABC123")
    rm.join_room("ABC123", "n2", "Dee", client_id=DJ)
    rm.join_room("ABC123", "n1", "Alice", client_id=HOST)
    assert room.users["n2"].can_control and not room.users["n2"].is_host


@pytest.mark.asyncio
async def test_rooms_from_another_version_still_load(store):
    await _room(store).save_rooms()
    doc = json.loads(store.docs["ABC123"])
    doc["media"]["from_the_future"] = 1
    del doc["queue"], doc["analytics_playback"]
    store.docs["ABC123"] = json.dumps(doc)
    room = await RoomManager(store).load_room("ABC123")
    assert room.media.url == "https://youtu.be/abc" and room.queue == []


@pytest.mark.asyncio
async def test_unreadable_room_does_not_lock_people_out(store):
    store.docs["ABC123"], store.versions["ABC123"] = json.dumps({"saved_at": time.time()}), "1"
    rm = RoomManager(store)
    handler, _ = _handler(rm)
    await handler.handle_create_room("n1", JOIN)
    assert rm.get_room("ABC123").host_id == "n1"
    assert await rm.save_rooms() == 1


@pytest.mark.asyncio
async def test_abandoned_create_does_not_hide_the_saved_room(store):
    await _room(store).save_rooms()
    rm = RoomManager(store)
    handler, sio = _handler(rm)
    sio.enter_room.side_effect = ValueError("sid is not connected")
    with patch.object(store, "get", AsyncMock(side_effect=StoreUnavailable("down"))):
        await handler.handle_create_room("gone", JOIN)
    sio.enter_room.side_effect = None
    await handler.handle_join_room("n1", JOIN)
    assert rm.get_room("ABC123").media.url == "https://youtu.be/abc"
    rm.send_message("n1", "saved again")
    assert await rm.save_rooms() == 1
