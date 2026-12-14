"""Coalesced invalidations for panels served by the single IMAP worker."""

import asyncio
import json
from uuid import uuid4


class MailEvents:
    def __init__(self):
        self.listeners = set()
        self.revision = uuid4().hex

    def changed(self):
        # Also advance with no SSE clients. A sleeping tab can compare its last
        # applied revision after reconnecting, including across panel restarts.
        self.revision = uuid4().hex
        for listener in self.listeners:
            listener.set()

    def sync_event(self):
        return "event: sync\ndata: " + json.dumps({"revision": self.revision}) + "\n\n"

    async def stream(self):
        listener = asyncio.Event()
        self.listeners.add(listener)
        try:
            # Also reconcile changes missed during a browser/proxy disconnect.
            yield self.sync_event()
            while True:
                try:
                    await asyncio.wait_for(listener.wait(), timeout=20)
                except asyncio.TimeoutError:
                    yield ": keepalive\n\n"
                else:
                    listener.clear()
                    yield self.sync_event()
        finally:
            self.listeners.discard(listener)


mail_events = MailEvents()
