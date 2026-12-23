"""A bank that is slow, silent or absurd must not hold up the worker (virtual clock)."""

import httpx
import pytest

from adapter import bank_client
from adapter.bank_client import MAX_VERSION, BankClient, BankUnavailable, FileInfo
from tests.sync_helpers import KEYS, VALID, snapshot_handler


class Trickle(httpx.SyncByteStream):
    """One byte every `pause` virtual seconds: every single read is within its timeout."""

    def __init__(self, clock, body, pause):
        self.clock, self.body, self.pause = clock, body, pause

    def __iter__(self):
        for byte in self.body:
            self.clock.now += self.pause
            yield bytes([byte])


class Clock:
    now = 0.0

    def __call__(self):
        return self.now

    def sleep(self, seconds):
        self.now += seconds


@pytest.fixture
def clock():
    return Clock()


def _client(clock, handler):
    return BankClient(
        "http://bank.test",
        KEYS,
        sleep=clock.sleep,
        clock=clock,
        transport=httpx.MockTransport(handler),
    )


def _slot():
    return "BANK001", "RETAIL"


def test_silent_bank_costs_a_scan_only_a_few_seconds(clock):
    def silent(request):
        clock.now += request.extensions["timeout"]["read"]
        raise httpx.ReadTimeout("no answer")

    client = _client(clock, silent)
    with pytest.raises(BankUnavailable, match="after 1 attempts"):
        client.get_manifest(*_slot(), retry=False)
    assert clock.now <= 5

    clock.now = 0
    with pytest.raises(BankUnavailable, match="after 4 attempts"):
        client.get_manifest(*_slot())  # what a job does
    assert clock.now <= 30


def test_trickling_manifest_is_given_up(clock):
    client = _client(clock, lambda r: httpx.Response(200, stream=Trickle(clock, b"{" * 1000, 4)))
    with pytest.raises(BankUnavailable, match="too slowly"):
        client.get_manifest(*_slot(), retry=False)
    assert clock.now <= 15


def test_huge_manifest_is_given_up(clock):
    client = _client(clock, lambda r: httpx.Response(200, content=b" " * 100_000))
    with pytest.raises(BankUnavailable, match="too large"):
        client.get_manifest(*_slot())


def test_trickling_download_is_given_up(clock, tmp_path):
    body = b"x" * 1000
    client = _client(clock, lambda r: httpx.Response(200, stream=Trickle(clock, body, 30)))
    with pytest.raises(BankUnavailable, match="not complete after 60 s"):
        client.download(*_slot(), 1, "credit", tmp_path / "c.csv", FileInfo(1000, "0" * 64))
    assert clock.now <= 120
    assert list(tmp_path.iterdir()) == []


def test_download_deadline_counts_all_attempts_together(clock, tmp_path):
    def silent(request):
        clock.now += request.extensions["timeout"]["read"]
        raise httpx.ReadTimeout("no answer")

    with pytest.raises(BankUnavailable, match="not complete"):
        _client(clock, silent).download(
            *_slot(), 1, "credit", tmp_path / "c.csv", FileInfo(1000, "0" * 64)
        )
    assert clock.now <= 125  # and not 4 x 60 s


def test_largest_file_has_time_on_a_slow_link():
    seconds = bank_client._download_seconds(256 * 1024 * 1024)
    assert 256 * 1024 / seconds <= 128  # KiB/s that are enough


@pytest.mark.parametrize(("version", "accepted"), [(MAX_VERSION, True), (MAX_VERSION + 1, False)])
def test_version_must_fit_into_the_database(clock, version, accepted):
    client = _client(clock, snapshot_handler(VALID, version))
    if accepted:
        assert client.get_manifest(*_slot()).version == version
    else:
        with pytest.raises(BankUnavailable, match="Malformed"):
            client.get_manifest(*_slot())
