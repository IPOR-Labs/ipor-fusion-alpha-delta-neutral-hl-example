"""Opt-in round trip against Hyper Core **mainnet**, on a burner account.

Proves the one thing no stub covers and no fake ever could: that a signed
action we build is accepted by the real exchange -- msgpack action hash,
phantom-agent envelope, `source` flag, nonce, and the wire encoding of a
rounded price and size. A signature that recovers to the wrong address is
reported as "account does not exist", never as "bad signature", so the failure
this test exists to catch is otherwise indistinguishable from a misconfigured
account.

Mainnet rather than testnet, deliberately: the `source` flag and the asset
indices are both per network, so a testnet pass proves the testnet envelope and
nothing about this one. The probe below is a bid 10% under the mark -- it cannot
cross, so it never fills, so it costs nothing on either network. Testnet earns
its place later, for write-heavy iteration (a convergence loop run forty times),
not for this.

Skipped unless the credentials are exported:

    HL_MAINNET_AGENT_KEY=0x...        # the agent (API) wallet's private key
    HL_MAINNET_MASTER_ADDRESS=0x...   # the burner master account it signs for
    HL_MAINNET_AGENT_ADDRESS=0x...    # optional; asserted against the signer

Guards below refuse to run against anything that does not look like a burner:
a funded account, or one already holding a position, is assumed to be the wrong
account rather than the intended one.
"""

import os
import time
from decimal import Decimal

import pytest
from eth_account import Account

from delta_neutral_alpha.core_venue import NetworkConfig, require_funded
from delta_neutral_alpha.core_venue_hl import CoreVenueHL
from delta_neutral_alpha.hl_precision import normalize_px, normalize_sz

AGENT_KEY_ENV = "HL_MAINNET_AGENT_KEY"
MASTER_ADDRESS_ENV = "HL_MAINNET_MASTER_ADDRESS"
AGENT_ADDRESS_ENV = "HL_MAINNET_AGENT_ADDRESS"

COIN = "BTC"
# Above the venue's ~$10 minimum order value even after the fraction below
# discounts it, and small enough to simply expense if it ever fills.
PROBE_NOTIONAL_USD = Decimal(15)
# Far enough below the mark that the buy cannot cross, close enough that the
# order still clears the minimum-value check.
PROBE_PRICE_FRACTION = Decimal("0.9")
# These are writes against real money. The burner holds tens of dollars, so an
# account worth more than this is not the one this test is for -- most likely a
# real holder EOA, where a stray order is not a free experiment. Just above
# what the account should ever hold, so a surprise trips it rather than sailing
# under it.
BURNER_CEILING_USD = Decimal(200)

pytestmark = pytest.mark.skipif(
    not (os.environ.get(AGENT_KEY_ENV) and os.environ.get(MASTER_ADDRESS_ENV)),
    reason=f"{AGENT_KEY_ENV} / {MASTER_ADDRESS_ENV} not set (opt-in mainnet test)",
)


@pytest.fixture(scope="module")
def master_address() -> str:
    return os.environ[MASTER_ADDRESS_ENV]


@pytest.fixture(scope="module")
def venue(master_address: str) -> CoreVenueHL:
    config = NetworkConfig.mainnet()
    assert config.is_mainnet
    # The key becomes a LocalAccount here, not inside the constructor: the
    # wrapper never holds the raw string, so a traceback captured across its two
    # network round trips cannot print it.
    return CoreVenueHL.from_account(
        config,
        Account.from_key(os.environ[AGENT_KEY_ENV]),
        account_address=master_address,
    )


@pytest.fixture(scope="module")
def burner(venue: CoreVenueHL, master_address: str) -> str:
    """The master address, once it has been established that it is a burner.

    Every write below depends on this, so it is a fixture rather than a test:
    if the guard fails, the writes do not run at all."""
    # The same startup guard production will call: an unfunded account, or the
    # agent address passed where the master belongs, both read as 0 rather than
    # raising, and would surface later as a failure that looks like a signing bug.
    value = require_funded(venue, master_address)
    assert value < BURNER_CEILING_USD, (
        f"account is worth {value}, above the {BURNER_CEILING_USD} burner "
        f"ceiling; this test writes to mainnet and will not touch it"
    )
    assert venue.venue_position(master_address, COIN) is None, (
        f"account already holds a {COIN} position; this test sends orders on it"
    )
    return master_address


def test_signer_is_the_expected_agent(venue: CoreVenueHL) -> None:
    expected = os.environ.get(AGENT_ADDRESS_ENV)
    if not expected:
        pytest.skip(f"{AGENT_ADDRESS_ENV} not set")
    # A wrong key, a wrong network and an expired agent all report "does not
    # exist"; checking the address separates the first from the other two.
    assert venue.signer_address.lower() == expected.lower()


def test_metadata_reads(venue: CoreVenueHL) -> None:
    sz_decimals = venue.sz_decimals(COIN)
    # Read, never assumed: this value drives both the lot and the tick grid, and
    # it is the mainnet value only because this client talks to mainnet.
    assert 0 <= sz_decimals <= 8
    assert venue.mark_px(COIN) > 0


def test_non_crossing_ioc_round_trip(venue: CoreVenueHL, burner: str) -> None:
    """The signing proof: a real signed order the venue accepts and then
    declines to match. Accepted means the signature verified and the order
    parsed; the account still flat after it means nothing was traded."""
    mark_px = venue.mark_px(COIN)
    sz_decimals = venue.sz_decimals(COIN)
    size = normalize_sz(PROBE_NOTIONAL_USD / mark_px, sz_decimals)
    assert size > 0, f"{PROBE_NOTIONAL_USD} USD is below one lot at mark {mark_px}"
    limit_px = normalize_px(mark_px * PROBE_PRICE_FRACTION, sz_decimals)
    # Rounding must not have walked the price back up into the book.
    assert limit_px < mark_px

    cloid = time.time_ns()
    sent = venue.order(COIN, is_buy=True, size=size, limit_px=limit_px, cloid=cloid)

    assert sent.cloid == cloid
    # `order` does not report the fill, so the position is the check: a bid
    # 10% under the mark cannot cross, and an IOC fills at once or never.
    assert venue.venue_position(burner, COIN) is None, (
        f"the probe filled: {COIN} position opened on {burner}; close it by hand"
    )
