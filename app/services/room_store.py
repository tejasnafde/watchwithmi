"""
Saved room state, so rooms survive a deploy, crash or scale-to-zero.

One Firestore document per room, holding a JSON string. Uses the Google API
client that YouTube search already installs, not the Firestore SDK.
"""

import asyncio
import json
import re
from datetime import datetime, timedelta, timezone
from typing import Dict, Optional

from googleapiclient.discovery import build
from googleapiclient.errors import HttpError

COLLECTION = "watchwithmi_rooms"
SAVED_ROOM_TTL_SECONDS = 24 * 60 * 60

# Codes come from users and become part of a document path, so anything that
# could leave the collection (slashes, dots) never reaches the store.
_STORABLE_CODE = re.compile(r"[A-Z0-9_-]{1,32}")


def is_storable_code(code: str) -> bool:
    return bool(_STORABLE_CODE.fullmatch(code))


class RoomStore:
    def __init__(self, project: str):
        self._base = f"projects/{project}/databases/(default)/documents/{COLLECTION}"

    def _documents(self):
        # Built per call: httplib2 connections are not safe to share between
        # the worker threads these calls run in.
        return build("firestore", "v1", cache_discovery=False).projects().databases().documents()

    async def get(self, code: str) -> Optional[Dict]:
        def call():
            try:
                doc = self._documents().get(name=f"{self._base}/{code}").execute()
            except HttpError as e:
                if e.resp.status == 404:
                    return None
                raise
            return json.loads(doc["fields"]["data"]["stringValue"])

        return await asyncio.to_thread(call)

    async def put(self, code: str, data: Dict) -> None:
        # A Firestore TTL policy on `expires_at` deletes abandoned rooms.
        expires = datetime.now(timezone.utc) + timedelta(seconds=SAVED_ROOM_TTL_SECONDS)
        body = {"fields": {
            "data": {"stringValue": json.dumps(data)},
            "expires_at": {"timestampValue": expires.strftime("%Y-%m-%dT%H:%M:%SZ")},
        }}
        await asyncio.to_thread(
            lambda: self._documents().patch(name=f"{self._base}/{code}", body=body).execute()
        )
