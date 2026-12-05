"""CLI entry point to launch the local FastAPI web management console."""
from __future__ import annotations

import argparse
import pathlib

import uvicorn

from baidu_photo_manager.web.app import create_app


def main() -> None:
    parser = argparse.ArgumentParser(description="Baidu Photo Manager local Web console")
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8765)
    parser.add_argument("--data-dir", type=pathlib.Path, default=pathlib.Path("data"))
    args = parser.parse_args()

    app = create_app(args.data_dir)
    uvicorn.run(app, host=args.host, port=args.port, log_level="info")


if __name__ == "__main__":
    main()
