import logging

import pytest
from starlette.requests import Request

from throttlr import _ip
from throttlr._ip import ip_key
from throttlr.integrations.starlette import by_ip, by_network


def request_from(host: str | None) -> Request:
    client = None if host is None else (host, 12345)
    return Request({"type": "http", "headers": [], "client": client})


@pytest.mark.parametrize(
    ("host", "expected"),
    [
        ("203.0.113.7", "ip:203.0.113.7"),
        ("2001:db8:1:2:aaaa::1", "ip:2001:db8:1:2::/64"),
        ("2001:db8:1:2:ffff:ffff:ffff:ffff", "ip:2001:db8:1:2::/64"),
        ("::ffff:203.0.113.7", "ip:203.0.113.7"),  # dual-stack socket, IPv4 client
        ("fe80::1%eth0", "ip:fe80::/64"),  # zone id dropped
        ("testclient", "ip:testclient"),  # not an IP: used verbatim
    ],
)
def test_by_ip(host: str, expected: str) -> None:
    assert by_ip(request_from(host)) == expected


def test_ipv6_clients_in_one_slash_64_share_a_key() -> None:
    assert by_ip(request_from("2001:db8::1")) == by_ip(request_from("2001:db8::ffff"))
    assert by_ip(request_from("2001:db8::1")) != by_ip(request_from("2001:db8:0:1::1"))


def test_by_network_prefixes() -> None:
    key = by_network(ipv4_prefix=24, ipv6_prefix=48)
    assert key(request_from("203.0.113.7")) == "ip:203.0.113.0/24"
    assert key(request_from("2001:db8:1:2::1")) == "ip:2001:db8:1::/48"
    full = by_network(ipv6_prefix=128)
    assert full(request_from("2001:db8::1")) == "ip:2001:db8::1"


@pytest.mark.parametrize(
    ("kwargs", "error"),
    [
        ({"ipv4_prefix": 0}, ValueError),
        ({"ipv4_prefix": 33}, ValueError),
        ({"ipv6_prefix": 129}, ValueError),
        ({"ipv6_prefix": True}, TypeError),
        ({"ipv6_prefix": 64.0}, TypeError),
    ],
)
def test_by_network_rejects_bad_prefixes(kwargs: dict[str, object], error: type[Exception]) -> None:
    with pytest.raises(error):
        by_network(**kwargs)  # type: ignore[arg-type]


def test_missing_address_shares_one_key_and_warns_once(
    caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(_ip, "_warned_unknown", False)
    with caplog.at_level(logging.WARNING, logger="throttlr"):
        assert by_ip(request_from(None)) == "ip:unknown"
        assert ip_key("") == "ip:unknown"
    assert len(caplog.records) == 1
    assert "ip:unknown" in caplog.records[0].getMessage()
