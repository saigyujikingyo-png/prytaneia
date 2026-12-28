"""Operator-only WeCom SDK exercise. No login, no socket, no remote delivery."""

import asyncio
from collections import deque
from contextlib import contextmanager
import json
import secrets
from types import SimpleNamespace
from unittest.mock import Mock

from office_reminders import CentralReminders, REMINDER, Resident
from qa_wecom_inbox import BOT


class MemoryBot:
    """Exercise the pinned SDK's queue, serialization and ACK correlation."""

    bot = BOT

    def __init__(self, directory):
        self.tenant = directory.tenant
        self.sdk = directory.sdk
        self.frames = deque(maxlen=128)

    def _ack(self, transport, packet):
        asyncio.get_running_loop().call_soon(
            transport._handle_frame,
            dict(headers=dict(packet["headers"]), errcode=0),
        )

    async def offer(self, user, admit):
        client = self.sdk.WSClient(
            self.sdk.WSClientOptions(
                bot_id=self.bot,
                secret=secrets.token_hex(32),
                logger=Mock(),
                max_reconnect_attempts=0,
            )
        )
        transport = client._ws_manager

        async def send(raw):
            packet = json.loads(raw)
            admit(packet, self.frames.append)
            self._ack(transport, packet)

        transport._ws = SimpleNamespace(open=True, send=send)
        return await client.send_message(
            user, {"msgtype": "markdown", "markdown": {"content": REMINDER}}
        )


@contextmanager
def simulated(a, directory, enabled):
    if enabled is not True or directory is None:
        yield None
        return
    with Resident(CentralReminders(a, directory, MemoryBot(directory))) as central:
        yield central
