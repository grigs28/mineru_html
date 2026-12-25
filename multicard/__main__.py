"""python3 -m multicard：启动 70 多卡控制器。"""
from __future__ import annotations

import logging

import uvicorn

from .app import create_app
from .cleaner import CardCleaner
from .center_config import CenterConfigClient, load_center_token
from .config import Settings, load_cards
from .lease import LeaseClient
from .service import ControlClient, MultiCardService


def build_service(settings: Settings) -> MultiCardService:
    cards = load_cards(settings.cards_file)
    token = load_center_token(settings.agent_env_file, settings.center_token_file)
    known = set(cards)
    config_client = CenterConfigClient(
        settings.center_url,
        token,
        settings.center_ca or None,
        known,
        domain=settings.domain,
        engine=settings.engine,
    )
    lease_client = LeaseClient(
        settings.center_url,
        token,
        settings.center_ca or None,
        domain=settings.domain,
    )
    control_client = ControlClient(settings)
    cleaner = (
        CardCleaner(settings, own_containers=tuple(w.container for c in cards.values() for w in c.worker_specs() if w.container))
        if settings.cleanup_enabled else None
    )
    return MultiCardService(
        cards, settings, config_client, lease_client, control_client, cleaner=cleaner
    )


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("httpcore").setLevel(logging.WARNING)
    settings = Settings.from_env()
    service = build_service(settings)
    app = create_app(service, settings)
    uvicorn.run(
        app,
        host=settings.listen_host,
        port=settings.listen_port,
        log_level="info",
        access_log=False,
    )


if __name__ == "__main__":
    main()
