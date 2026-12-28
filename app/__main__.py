import asyncio
import uvicorn
from app.config import settings
from app.db import init_db
from app.bot import run_bot
from app.webhook import web


async def main():
    init_db()
    server = uvicorn.Server(
        uvicorn.Config(web, host=settings.host, port=settings.port, log_level="info")
    )
    await asyncio.gather(server.serve(), run_bot())


if __name__ == "__main__":
    asyncio.run(main())
