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
nothing about this one. The probe below is a bid 10% under mid -- it cannot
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
# Far enough below mid that the buy cannot cross, close enough that the order
# still clears the minimum-value check.
PROBE_PRICE_FRACTION = Decimal("0.9")
# These are writes against real money. The burner holds tens of dollars, so an
# account worth more than this is not the one this test is for -- most likely a
# real holder EOA, where a stray order or a leverage change is not a free
# experiment. Just above what the account should ever hold, so a surprise trips
# it rather than sailing under it.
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
        f"account already holds a {COIN} position; this test changes leverage "
        f"and would move the margin under it"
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
    assert venue.mid(COIN) > 0


@pytest.mark.usefixtures("burner")
def test_set_leverage_round_trip(venue: CoreVenueHL) -> None:
    # The cheapest signed write there is: no order, no position, but the same
    # signing path as one. Not raising IS the assertion: set_leverage routes
    # through _require_ok, which turns any non-ok response into CoreVenueError.
    # What it does not prove is that the value took effect -- a silently
    # no-op'd update passes, and reading it back needs an open position.
    venue.set_leverage(COIN, 3, is_cross=True)


@pytest.mark.usefixtures("burner")
def test_non_crossing_ioc_round_trip(venue: CoreVenueHL) -> None:
    """The signing proof: a real signed order the venue accepts and then
    declines to match. Reaching "could not immediately match" means the
    signature verified and the order parsed -- and nothing was traded."""
    mid = venue.mid(COIN)
    sz_decimals = venue.sz_decimals(COIN)
    size = normalize_sz(PROBE_NOTIONAL_USD / mid, sz_decimals)
    assert size > 0, f"{PROBE_NOTIONAL_USD} USD is below one lot at mid {mid}"
    limit_px = normalize_px(mid * PROBE_PRICE_FRACTION, sz_decimals)
    # Rounding must not have walked the price back up into the book.
    assert limit_px < mid

    fill = venue.order(COIN, is_buy=True, size=size, limit_px=limit_px)

    # A bid 10% under mid cannot cross, so a fill here means the price or the
    # side is not what this test thinks it is.
    assert fill.size == 0
    assert fill.ref_id is None
