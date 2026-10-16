"""The fork-block pin behind FORK_CACHE_DIR (offline)."""

import os
import time
from collections.abc import Callable
from pathlib import Path

import pytest

from tests.anvil import (
    FORK_PIN_FILE,
    FORK_PIN_MAX_AGE_S,
    AnvilForkContainer,
    ensure_private_dir,
    pinned_fork_block,
)


def counted_latest_block(block: int) -> tuple[Callable[[], int], list[int]]:
    """A chain read returning ``block``, and the list of its calls."""
    calls: list[int] = []

    def read() -> int:
        calls.append(block)
        return block

    return read, calls


def test_the_first_run_pins_the_latest_block(tmp_path: Path):
    read, calls = counted_latest_block(100)
    assert pinned_fork_block(tmp_path / "pin", read) == 100
    assert (tmp_path / "pin" / FORK_PIN_FILE).read_text() == "100"
    assert calls == [100]
    assert os.listdir(tmp_path / "pin") == [FORK_PIN_FILE]


def test_later_runs_reuse_the_pin_without_reading_the_chain(tmp_path: Path):
    pinned_fork_block(tmp_path, lambda: 100)
    read, calls = counted_latest_block(200)
    assert pinned_fork_block(tmp_path, read) == 100
    assert calls == []


def test_a_stale_pin_is_replaced(tmp_path: Path):
    pinned_fork_block(tmp_path, lambda: 100)
    stale = time.time() - FORK_PIN_MAX_AGE_S - 1
    os.utime(tmp_path / FORK_PIN_FILE, (stale, stale))
    assert pinned_fork_block(tmp_path, lambda: 200) == 200
    assert pinned_fork_block(tmp_path, lambda: 300) == 200


def test_an_unparsable_pin_is_replaced(tmp_path: Path):
    # E.g. left empty by a run killed while writing it.
    (tmp_path / FORK_PIN_FILE).write_text("")
    assert pinned_fork_block(tmp_path, lambda: 200) == 200


def test_a_zero_pin_is_replaced(tmp_path: Path):
    (tmp_path / FORK_PIN_FILE).write_text("0")
    assert pinned_fork_block(tmp_path, lambda: 200) == 200


def test_a_pin_dated_in_the_future_is_replaced(tmp_path: Path):
    # E.g. after the clock was set back: its age would never reach the limit.
    pinned_fork_block(tmp_path, lambda: 100)
    future = time.time() + 3600
    os.utime(tmp_path / FORK_PIN_FILE, (future, future))
    assert pinned_fork_block(tmp_path, lambda: 200) == 200


def test_a_run_that_loses_the_race_takes_the_winners_pin(tmp_path: Path):
    # The winner writes its pin between this run's freshness check and its
    # own link.
    def read() -> int:
        (tmp_path / FORK_PIN_FILE).write_text("100")
        return 200

    assert pinned_fork_block(tmp_path, read) == 100
    assert os.listdir(tmp_path) == [FORK_PIN_FILE]


def test_a_new_cache_directory_is_private(tmp_path: Path):
    ensure_private_dir(tmp_path / "cache")
    assert (tmp_path / "cache").stat().st_mode & 0o777 == 0o700


def test_new_parent_directories_are_private_too(tmp_path: Path):
    # Under a umask such as 002, mkdir(parents=True) would leave them 0775,
    # which the parent check then refuses.
    old_umask = os.umask(0o002)
    try:
        ensure_private_dir(tmp_path / "a" / "b")
    finally:
        os.umask(old_umask)
    assert (tmp_path / "a").stat().st_mode & 0o777 == 0o700


def test_the_checked_path_is_returned_resolved(tmp_path: Path):
    mine = tmp_path / "mine"
    (tmp_path / "link").symlink_to(mine, target_is_directory=True)
    mine.mkdir(mode=0o700)
    assert ensure_private_dir(tmp_path / "link") == mine.resolve()


def test_an_existing_directory_only_you_can_write_is_accepted(tmp_path: Path):
    mine = tmp_path / "mine"
    mine.mkdir()
    mine.chmod(0o755)
    ensure_private_dir(mine)


@pytest.mark.parametrize("mode", [0o720, 0o702])
def test_a_cache_directory_others_can_write_is_refused(tmp_path: Path, mode: int):
    shared = tmp_path / "shared"
    shared.mkdir()
    shared.chmod(mode)
    with pytest.raises(ValueError, match="writable by no one else"):
        pinned_fork_block(shared, lambda: 100)


def test_a_parent_others_can_write_is_refused(tmp_path: Path):
    parent = tmp_path / "parent"
    parent.mkdir()
    parent.chmod(0o770)
    with pytest.raises(ValueError, match="lets others replace"):
        ensure_private_dir(parent / "cache")


def test_a_symlink_is_checked_at_its_target(tmp_path: Path):
    shared = tmp_path / "shared"
    shared.mkdir()
    shared.chmod(0o777)
    (tmp_path / "link").symlink_to(shared)
    with pytest.raises(ValueError, match="writable by no one else"):
        ensure_private_dir(tmp_path / "link")


def test_a_cache_needs_a_pinned_block(tmp_path: Path):
    with pytest.raises(ValueError, match="pinned block"):
        AnvilForkContainer("http://unused", cache_dir=tmp_path)
