"""Start the platform: python -m plataforma [--host 0.0.0.0] [--porta 8000]"""

import argparse
import asyncio
import logging
import os
import sys

import uvicorn


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--host", default="0.0.0.0")
    parser.add_argument("--porta", type=int, default=8000)
    args = parser.parse_args()

    logging.basicConfig(
        level=os.environ.get("LOG_LEVEL", "INFO").upper(),
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )

    # Async psycopg does not work with Windows' default (Proactor) event loop.
    # loop="none" makes uvicorn use the loop created here instead of picking its own.
    if sys.platform == "win32":
        asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())

    config = uvicorn.Config(
        "plataforma.app:criar_app", factory=True, host=args.host, port=args.porta, loop="none"
    )
    asyncio.run(uvicorn.Server(config).serve())


if __name__ == "__main__":
    main()
