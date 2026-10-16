import os
import sys

from dotenv import load_dotenv
from eth_account import Account
from ipor_fusion import Web3Context

from alpha_bot import AlphaBot, check_signer_gas
from config import (
    ConfigError,
    apply_log_settings,
    load_config,
    load_log_settings,
    read_secret,
)
from core_venue_hl import CoreVenueHL
from logging_config import get_logger
from perp_leg import PerpLeg
from scheduler import Scheduler

# Before any logging: the redaction reads the environment at the first line.
load_dotenv(verbose=True)

logger = get_logger("main")


def configure_logging() -> None:
    try:
        settings = load_log_settings(os.environ)
    except ConfigError as exc:
        # No logger yet to report it through.
        print(f"configuration error: {exc}", file=sys.stderr)
        exit(1)
    apply_log_settings(settings)


if __name__ == "__main__":
    configure_logging()
    try:
        config = load_config(os.environ)
    except ConfigError as exc:
        logger.error(
            "configuration error",
            error=str(exc),
            hint="fix it in your .env file or environment, then rerun",
        )
        exit(1)

    # Both keys go straight from the environment into the object that signs
    # with them and are never held anywhere else -- see config.py's docstring.
    ctx = Web3Context.from_url(
        url=config.provider_url,
        private_key=read_secret("PRIVATE_KEY", os.environ),
    )
    venue = CoreVenueHL.from_account(
        config.core_network,
        Account.from_key(read_secret("HL_AGENT_KEY", os.environ)),
        account_address=config.perp.address,
    )

    # The free read before the signed write: a signer with no gas should stop
    # the operator here, not at the first rebalance.
    check_signer_gas(ctx, logger)

    bot = AlphaBot.from_config(
        ctx=ctx,
        venue_perp=PerpLeg(venue, config.perp),
        config=config,
    )
    bot.start()

    Scheduler(fusion_alpha_bot=bot, interval=config.tick_seconds).schedule()
