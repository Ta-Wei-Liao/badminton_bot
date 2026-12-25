"""A minimal SNTP client, so the countdown can be anchored to standard time.

Hand-rolled on top of socket and struct rather than pulling in ntplib, to keep
requirements.txt and the PyInstaller bundle untouched.

This only ever talks to a national time server. It never touches the booking site.
"""

import logging
import os
import socket
import struct
import time

NTP_SERVER = "time.stdtime.gov.tw"
NTP_PORT = 123
NTP_PACKET_SIZE = 48

SAMPLE_COUNT = 3
SAMPLE_TIMEOUT_SECONDS = 3.0
# 每一次取樣都逾時的話，一次校時最多花這麼久
MAX_QUERY_SECONDS = SAMPLE_COUNT * SAMPLE_TIMEOUT_SECONDS

# NTP 從 1900 起算，Unix epoch 從 1970 起算。
_NTP_EPOCH_DELTA = 2_208_988_800

# LI=0（無閏秒警告）、VN=3、Mode=3（client）。最後 8 個位元組是 transmit timestamp，
# 每次填不同的隨機值，伺服器會原樣抄回來，用來確認對方是在回答這一次的詢問。
_CLIENT_REQUEST_HEAD = b"\x1b" + b"\x00" * 39

_MODE_SERVER = 4
_LEAP_UNSYNCHRONISED = 3
_MAX_STRATUM = 15


def _decode_timestamp(seconds: int, fraction: int) -> float:
    """Convert a 64-bit NTP timestamp into epoch seconds."""
    return seconds - _NTP_EPOCH_DELTA + fraction / 2**32


def parse_ntp_response(packet: bytes, t1: float, t4: float) -> tuple[float, float]:
    """Extract the clock offset and round-trip delay from an NTP reply.

    Args:
        packet (bytes): the raw 48-byte reply.
        t1 (float): local epoch time the request was sent.
        t4 (float): local epoch time the reply arrived.

    Raises:
        ValueError: if the packet is too short to hold the timestamps.

    Returns:
        tuple[float, float]: (theta, delay) in seconds, where theta is the
            local clock minus the server clock — positive means local is ahead.
    """
    if len(packet) < NTP_PACKET_SIZE:
        raise ValueError(f"NTP 回應長度不足：{len(packet)} 位元組")

    receive_seconds, receive_fraction, transmit_seconds, transmit_fraction = (
        struct.unpack("!IIII", packet[32:48])
    )
    t2 = _decode_timestamp(receive_seconds, receive_fraction)
    t3 = _decode_timestamp(transmit_seconds, transmit_fraction)

    server_minus_local = ((t2 - t1) + (t3 - t4)) / 2
    delay = (t4 - t1) - (t3 - t2)

    return -server_minus_local, delay


def validate_ntp_response(packet: bytes, cookie: bytes) -> None:
    """Refuse a reply that is not a synchronised server answering our request.

    Anyone can send UDP, and an overloaded server answers with a
    "kiss-of-death" packet whose timestamps mean nothing.

    Args:
        packet (bytes): the raw reply.
        cookie (bytes): the 8 bytes we sent as our transmit timestamp.

    Raises:
        ValueError: the reply must not be used.
    """
    if len(packet) < NTP_PACKET_SIZE:
        raise ValueError(f"NTP 回應長度不足：{len(packet)} 位元組")

    leap, mode, stratum = packet[0] >> 6, packet[0] & 0b111, packet[1]
    if mode != _MODE_SERVER:
        raise ValueError(f"不是 NTP 伺服器的回應（mode={mode}）")
    if leap == _LEAP_UNSYNCHRONISED or not 1 <= stratum <= _MAX_STRATUM:
        raise ValueError(f"NTP 伺服器本身沒有校時（leap={leap} stratum={stratum}）")
    if packet[24:32] != cookie:
        raise ValueError("NTP 回應對不上這次的詢問")
    if packet[40:48] == b"\x00" * 8:
        raise ValueError("NTP 回應沒有送出時間")


def pick_best_sample(samples: list[tuple[float, float]]) -> float | None:
    """Return the offset from the sample with the smallest round-trip delay.

    The least-delayed exchange is the one least distorted by queueing, which is
    the standard way to choose among NTP samples.

    Args:
        samples (list[tuple[float, float]]): (theta, delay) pairs.

    Returns:
        float | None: the chosen theta, or None if there are no samples.
    """
    if not samples:
        return None

    return min(samples, key=lambda sample: sample[1])[0]


def _collect_one_sample(server: str, timeout: float) -> tuple[float, float]:
    """Exchange one request/reply with the NTP server. Raises on any failure."""
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as client:
        client.settimeout(timeout)
        # connect 之後，作業系統只會收這個位址送來的封包
        client.connect((server, NTP_PORT))
        cookie = os.urandom(8)
        t1 = time.time()
        client.send(_CLIENT_REQUEST_HEAD + cookie)
        packet = client.recv(256)
        t4 = time.time()

    validate_ntp_response(packet, cookie)
    return parse_ntp_response(packet=packet, t1=t1, t4=t4)


def query_clock_offset(
    server: str = NTP_SERVER,
    sample_count: int = SAMPLE_COUNT,
    timeout: float = SAMPLE_TIMEOUT_SECONDS,
) -> float | None:
    """Measure how far the local clock is from standard time.

    Degrades to None on any failure — losing the countdown to a time server
    outage would be far worse than running with an uncorrected clock.

    Args:
        server (str, optional): NTP host. Defaults to NTP_SERVER.
        sample_count (int, optional): exchanges to attempt. Defaults to 3.
        timeout (float, optional): per-exchange timeout in seconds. Defaults to 3.0.

    Returns:
        float | None: local clock minus standard time in seconds, or None.
    """
    samples: list[tuple[float, float]] = []

    for _ in range(sample_count):
        try:
            samples.append(_collect_one_sample(server=server, timeout=timeout))
        except (OSError, ValueError, struct.error) as error:
            logging.warning("NTP 取樣失敗：%s", error)

    theta = pick_best_sample(samples)
    if theta is None:
        logging.warning("NTP 校時全部失敗，改用未校正的本機時鐘")
    else:
        logging.info(
            "NTP 校時完成：本機時鐘比標準時間%s %.1f 毫秒",
            "快" if theta > 0 else "慢",
            abs(theta) * 1000,
        )

    return theta
