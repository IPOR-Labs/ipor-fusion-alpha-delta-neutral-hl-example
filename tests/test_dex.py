"""Pure-logic tests for dex.py encoders -- no chain, no fork, no Docker."""

import pytest
from web3 import Web3

from delta_neutral_alpha.dex import encode_path

_A = Web3.to_checksum_address("0x" + "11" * 20)
_B = Web3.to_checksum_address("0x" + "22" * 20)
_C = Web3.to_checksum_address("0x" + "33" * 20)


def test_encode_path_two_hop_layout():
    path = encode_path([_A, _B, _C], [500, 3000])
    assert len(path) == 20 + 3 + 20 + 3 + 20  # token|fee|token|fee|token
    assert path[:20] == bytes.fromhex(_A[2:])
    assert path[-20:] == bytes.fromhex(_C[2:])
    assert path[20:23] == (500).to_bytes(3, "big")


def test_encode_path_rejects_single_token():
    with pytest.raises(ValueError, match="at least 2 tokens"):
        encode_path([_A], [])


def test_encode_path_rejects_fee_count_mismatch():
    with pytest.raises(ValueError, match="one per hop"):
        encode_path([_A, _B, _C], [500])  # 3 tokens need 2 fees


def test_encode_path_rejects_non_20_byte_address():
    with pytest.raises(ValueError, match="20-byte address"):
        encode_path(["0xdeadbeef", _B], [500])  # type: ignore[list-item]
