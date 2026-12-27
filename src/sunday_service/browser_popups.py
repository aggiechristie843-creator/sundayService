"""Close click-triggered ad windows only inside the dedicated capture/resolver context."""

from __future__ import annotations

import asyncio

from playwright.async_api import BrowserContext, Error, Page


class PopupGuard:
    def __init__(self, context: BrowserContext, original: Page, limit: int = 10) -> None:
        self.context = context
        self.original = original
        self.limit = limit
        self.count = 0
        self.tasks: set[asyncio.Task[None]] = set()
        context.on("page", self.opened)

    def opened(self, popup: Page) -> None:
        if popup is self.original:
            return
        self.count += 1
        task = asyncio.create_task(self.dismiss(popup))
        self.tasks.add(task)
        task.add_done_callback(self.tasks.discard)

    async def dismiss(self, popup: Page) -> None:
        try:
            await popup.close()
            await self.original.bring_to_front()
        except Error:
            pass

    async def close(self) -> None:
        self.context.remove_listener("page", self.opened)
        if self.tasks:
            await asyncio.gather(*tuple(self.tasks), return_exceptions=True)
