from ipor_fusion import PlasmaVault, Web3Context
from web3 import Web3

from logging_config import LoggingConfig


class AlphaBot:
    def __init__(self, provider_url: str, private_key: str, plasma_vault_address: str):
        self.plasma_vault_address = Web3.to_checksum_address(plasma_vault_address)
        self.logger = LoggingConfig.get_logger("AlphaBot")

        self.ctx = Web3Context.from_url(
            url=provider_url,
            private_key=private_key,
        )
        self.vault = PlasmaVault(self.ctx, self.plasma_vault_address)

    def do_fusion(self):
        self.logger.info(
            f"Delta-neutral strategy tick for vault {self.plasma_vault_address} "
            "- strategy not implemented yet"
        )
