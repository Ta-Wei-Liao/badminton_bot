"""Tests for the SNTP client. Only loopback sockets are opened."""

import struct

import pytest

from badminton_bot.utils import ntp_client
from badminton_bot.utils.ntp_client import (
    parse_ntp_response,
    pick_best_sample,
    query_clock_offset,
    validate_ntp_response,
)

NTP_EPOCH_DELTA = 2_208_988_800


def build_packet(server_receive_epoch: float, server_transmit_epoch: float) -> bytes:
    """Assemble the 48-byte reply an NTP server would send. Test helper only."""

    def _encode(epoch: float) -> bytes:
        ntp_seconds = int(epoch) + NTP_EPOCH_DELTA
        fraction = int((epoch % 1) * (2**32))
        return struct.pack("!II", ntp_seconds, fraction)

    header_and_ignored_fields = b"\x1c" + b"\x00" * 23
    originate_timestamp = b"\x00" * 8
    return (
        header_and_ignored_fields
        + originate_timestamp
        + _encode(server_receive_epoch)
        + _encode(server_transmit_epoch)
    )


class TestParseNtpResponse:
    def test_a_perfectly_synced_clock_has_no_offset(self):
        t1, t4 = 1_800_000_000.000, 1_800_000_000.040
        packet = build_packet(
            server_receive_epoch=1_800_000_000.019,
            server_transmit_epoch=1_800_000_000.021,
        )
        theta, delay = parse_ntp_response(packet=packet, t1=t1, t4=t4)
        assert theta == pytest.approx(0.0, abs=0.002)
        assert delay == pytest.approx(0.038, abs=0.002)

    def test_a_local_clock_running_fast_yields_a_positive_theta(self):
        """theta 的定義是本機減伺服器，本機快就是正的。"""
        t1, t4 = 1_800_000_000.500, 1_800_000_000.540
        packet = build_packet(
            server_receive_epoch=1_800_000_000.019,
            server_transmit_epoch=1_800_000_000.021,
        )
        theta, _ = parse_ntp_response(packet=packet, t1=t1, t4=t4)
        assert theta == pytest.approx(0.5, abs=0.002)

    def test_a_local_clock_running_slow_yields_a_negative_theta(self):
        t1, t4 = 1_799_999_999.700, 1_799_999_999.740
        packet = build_packet(
            server_receive_epoch=1_799_999_999.919,
            server_transmit_epoch=1_799_999_999.921,
        )
        theta, _ = parse_ntp_response(packet=packet, t1=t1, t4=t4)
        assert theta == pytest.approx(-0.2, abs=0.002)

    def test_rejects_a_truncated_packet(self):
        with pytest.raises(ValueError):
            parse_ntp_response(packet=b"\x00" * 20, t1=0.0, t4=0.1)


class TestPickBestSample:
    def test_takes_the_offset_from_the_lowest_delay_sample(self):
        """延遲最小的樣本受排隊影響最少，是 NTP 的標準做法。"""
        samples = [(0.30, 0.200), (0.11, 0.020), (0.25, 0.150)]
        assert pick_best_sample(samples) == 0.11

    def test_returns_none_when_every_sample_failed(self):
        assert pick_best_sample([]) is None


class TestQueryClockOffset:
    def test_returns_the_best_offset_across_samples(self, monkeypatch):
        monkeypatch.setattr(
            ntp_client,
            "_collect_one_sample",
            lambda server, timeout: (0.11, 0.020),
        )
        assert query_clock_offset(sample_count=3) == 0.11

    def test_a_total_failure_degrades_instead_of_raising(self, monkeypatch):
        """NTP 掛掉絕不能中斷搶場地。"""

        def _always_fails(server, timeout):
            raise OSError("模擬逾時")

        monkeypatch.setattr(ntp_client, "_collect_one_sample", _always_fails)
        assert query_clock_offset(sample_count=3) is None

    def test_survives_a_partial_failure(self, monkeypatch):
        results = iter([OSError("模擬逾時"), (0.11, 0.020), (0.40, 0.300)])

        def _flaky(server, timeout):
            outcome = next(results)
            if isinstance(outcome, Exception):
                raise outcome
            return outcome

        monkeypatch.setattr(ntp_client, "_collect_one_sample", _flaky)
        assert query_clock_offset(sample_count=3) == 0.11


COOKIE = b"12345678"


def build_reply(first_byte=0x1C, stratum=1, originate=COOKIE) -> bytes:
    """A well-formed server reply; each argument breaks one property."""
    timestamps = build_packet(1_800_000_000.0, 1_800_000_000.0)[32:]
    return bytes([first_byte, stratum]) + b"\x00" * 22 + originate + timestamps


class TestValidateNtpResponse:
    """UDP 誰都能回；不是在回答我們這一問的封包一律捨棄。"""

    def test_accepts_a_genuine_reply(self):
        validate_ntp_response(build_reply(), COOKIE)

    @pytest.mark.parametrize(
        "packet",
        [
            pytest.param(b"\x00" * 48, id="all-zero"),
            pytest.param(build_reply()[:20], id="truncated"),
            pytest.param(build_reply(first_byte=0x1B), id="not-a-server"),
            pytest.param(build_reply(first_byte=0xDC), id="unsynchronised"),
            pytest.param(build_reply(stratum=0), id="kiss-of-death"),
            pytest.param(build_reply(stratum=16), id="stratum-too-high"),
            pytest.param(build_reply(originate=b"\x00" * 8), id="not-our-question"),
            pytest.param(build_reply()[:40] + b"\x00" * 8, id="no-transmit-time"),
        ],
    )
    def test_rejects_anything_else(self, packet):
        with pytest.raises(ValueError):
            validate_ntp_response(packet, COOKIE)


class TestCollectOneSample:
    @staticmethod
    def _ask(monkeypatch, make_reply):
        """Run one exchange against a local UDP server on 127.0.0.1."""
        import socket
        import threading

        server = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        server.bind(("127.0.0.1", 0))
        server.settimeout(2)

        def answer():
            request, client = server.recvfrom(256)
            server.sendto(make_reply(request), client)

        thread = threading.Thread(target=answer)
        thread.start()
        monkeypatch.setattr(ntp_client, "NTP_PORT", server.getsockname()[1])
        try:
            return ntp_client._collect_one_sample("127.0.0.1", timeout=2)
        finally:
            thread.join()
            server.close()

    def test_a_reply_echoing_our_request_is_used(self, monkeypatch):
        theta, _ = self._ask(monkeypatch, lambda req: build_reply(originate=req[40:48]))
        assert theta != 0

    def test_a_reply_that_does_not_is_rejected(self, monkeypatch):
        with pytest.raises(ValueError):
            self._ask(monkeypatch, lambda req: build_reply(originate=b"\x01" * 8))
