import os
import sys

from dotenv import load_dotenv
from ipor_fusion import Web3Context

from delta_neutral_alpha.alpha_bot import (
    AlphaBot,
    check_signer_gas,
    core_venue_from_config,
)
from delta_neutral_alpha.config import (
    ConfigError,
    apply_log_settings,
    load_config,
    load_log_settings,
    read_secret,
    refuse_unless_mainnet,
)
from delta_neutral_alpha.core_venue import CoreVenueError
from delta_neutral_alpha.logging_config import get_logger
from delta_neutral_alpha.scheduler import Scheduler

logger = get_logger("main")


def configure_logging() -> None:
    try:
        settings = load_log_settings(os.environ)
    except ConfigError as exc:
        # No logger yet to report it through.
        print(f"configuration error: {exc}", file=sys.stderr)
        exit(1)
    apply_log_settings(settings)


def main() -> None:
    # Before any logging: the redaction reads the environment at the first line.
    load_dotenv(verbose=True)
    configure_logging()
    try:
        config = load_config(os.environ)
        # Before connecting for real: a fork has no Hyper Core, and refusing
        # it here names the reason instead of failing on an empty precompile.
        refuse_unless_mainnet(config.provider_url)
    except ConfigError as exc:
        logger.error(
            "configuration error",
            error=str(exc),
            hint="fix it in your .env file or environment, then rerun",
        )
        exit(1)

    # The key goes straight from the environment into the object that signs
    # with it and is never held anywhere else -- see config.py's docstring.
    ctx = Web3Context.from_url(
        url=config.provider_url,
        private_key=read_secret("PRIVATE_KEY", os.environ),
    )
    try:
        venue = core_venue_from_config(ctx, config)
    # Its ValueError (not HyperEVM mainnet) cannot fire past
    # refuse_unless_mainnet above.
    except CoreVenueError as exc:
        logger.error(
            "venue error",
            error=str(exc),
            hint="Hyper Core could not be read (info API down, or the coin did "
            "not resolve); rerun once it answers",
        )
        exit(1)

    # The free read before the signed write: a signer with no gas should stop
    # the operator here, not at the first rebalance.
    check_signer_gas(ctx, logger)

    bot = AlphaBot.from_config(
        ctx=ctx,
        venue=venue,
        config=config,
    )
    bot.start()

    Scheduler(fusion_alpha_bot=bot, interval=config.tick_seconds).schedule()


if __name__ == "__main__":
    main()
