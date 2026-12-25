"""
Saved room state, so rooms survive a deploy, crash or scale-to-zero.

One Firestore document per room, holding a JSON string. Uses the Google API
client that YouTube search already installs, not the Firestore SDK.
"""

import asyncio
import json
import re
from datetime import datetime, timedelta, timezone
from typing import Dict, Optional, Tuple

import google.auth
import httplib2
from google_auth_httplib2 import AuthorizedHttp
from googleapiclient.discovery import build
from googleapiclient.errors import HttpError

COLLECTION = "watchwithmi_rooms"
SAVED_ROOM_TTL_SECONDS = 24 * 60 * 60
TIMEOUT_SECONDS = 5

# Codes come from users and become part of a document path, so anything that
# could leave the collection (slashes, dots) never reaches the store.
_STORABLE_CODE = re.compile(r"[A-Z0-9_-]{1,32}")


def is_storable_code(code: str) -> bool:
    return bool(_STORABLE_CODE.fullmatch(code))


class StoreUnavailable(Exception):
    """The store could not answer. The room may exist, so do not replace it."""


class StoreConflict(Exception):
    """The document changed since we last read or wrote it."""


class RoomStore:
    """Reads and writes return the document's version (its update time). A write
    names the version it replaces, so two processes cannot overwrite each other."""

    def __init__(self, project: str):
        self._base = f"projects/{project}/databases/(default)/documents/{COLLECTION}"
        self._credentials = None

    def _documents(self):
        # Built per call: httplib2 connections are not safe to share between
        # the worker threads these calls run in.
        if not self._credentials:
            self._credentials, _ = google.auth.default(
                scopes=["https://www.googleapis.com/auth/datastore"])
        http = AuthorizedHttp(self._credentials, http=httplib2.Http(timeout=TIMEOUT_SECONDS))
        return build("firestore", "v1", http=http, cache_discovery=False).projects().databases().documents()

    async def get(self, code: str) -> Tuple[Optional[Dict], Optional[str]]:
        def call():
            try:
                doc = self._documents().get(name=f"{self._base}/{code}").execute(num_retries=1)
                return json.loads(doc["fields"]["data"]["stringValue"]), doc["updateTime"]
            except HttpError as e:
                if e.resp.status == 404:
                    return None, None
                raise StoreUnavailable(str(e)) from e
            except Exception as e:
                raise StoreUnavailable(str(e)) from e

        return await asyncio.to_thread(call)

    async def put(self, code: str, data: Dict, version: Optional[str]) -> str:
        """Write over `version`, or create the document if it is None."""
        # A Firestore TTL policy on `expires_at` deletes abandoned rooms.
        expires = datetime.now(timezone.utc) + timedelta(seconds=SAVED_ROOM_TTL_SECONDS)
        body = {"fields": {
            "data": {"stringValue": json.dumps(data)},
            "expires_at": {"timestampValue": expires.strftime("%Y-%m-%dT%H:%M:%SZ")},
        }}
        guard = {"currentDocument_updateTime": version} if version else {"currentDocument_exists": False}

        def call():
            try:
                return self._documents().patch(name=f"{self._base}/{code}", body=body, **guard).execute()
            except HttpError as e:
                if e.resp.status in (404, 409) or b"FAILED_PRECONDITION" in e.content:
                    raise StoreConflict(code) from e
                raise

        return (await asyncio.to_thread(call))["updateTime"]
