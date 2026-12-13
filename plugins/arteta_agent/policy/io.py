import asyncio
import sqlite3

from . import store


async def read_policy(operation):
    for attempt in range(3):
        try:
            return await asyncio.wait_for(
                asyncio.get_running_loop().run_in_executor(None, operation), timeout=1.0)
        except sqlite3.OperationalError as error:
            if not store.is_busy_error(error) or attempt == 2:
                raise
            await asyncio.sleep(0.02 * (attempt + 1))
