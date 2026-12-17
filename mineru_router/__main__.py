"""python3 -m mineru_router：启动 50 多服务器 MinerU 路由。"""
from __future__ import annotations

import logging

from .app import serve
from .config import Settings, load_servers
from .state import RouterState


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    settings = Settings.from_env()
    servers = load_servers(settings.servers_file)
    state = RouterState(servers)
    serve(settings, state)


if __name__ == "__main__":
    main()
