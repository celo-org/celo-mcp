"""Tests for x402 discovery.

Sellers and the facilitator are served through an ``httpx.MockTransport`` and
DNS through a patched ``socket.getaddrinfo``, so nothing here touches the
network. The transport records every request, which is how the tests prove no
payment header is ever sent, no redirect followed, and every connection goes
to the address that was vetted.
"""

import asyncio
import base64
import json
import socket

import httpx
import pytest

import celo_mcp.x402.service as x402_service
from celo_mcp.config.x402 import get_facilitator_url
from celo_mcp.x402 import X402Service
from celo_mcp.x402.service import MAX_EXTRA_BYTES, MAX_HEADER_BYTES, MAX_RESPONSE_BYTES

USDC = "0xcebA9300f2b948710d2653dD7B07f33A8B32118C"
USDT = "0x48065fbBE25f71C9282ddf5e1cD6D6A887483D5e"
PAY_TO = "0x1111111111111111111111111111111111111111"
SELLER_HOST = "api.example.com"
SELLER_URL = f"https://{SELLER_HOST}/v1/weather"
PUBLIC_IP = "93.184.216.34"
PUBLIC_IP_2 = "1.1.1.1"
PUBLIC_IPV6 = "2606:4700:4700::1111"

SUPPORTED_MAINNET = {
    "kinds": [
        {
            "x402Version": 2,
            "scheme": "exact",
            "network": "eip155:42220",
            "extra": {
                "extensions": ["eip2612GasSponsoring", "payment-identifier"],
                "defaultAsset": {
                    "asset": USDC,
                    "symbol": "USDC",
                    "decimals": 6,
                    "name": "USDC",
                    "version": "2",
                    "assetTransferMethod": "eip3009",
                },
                "supportedAssets": [
                    {
                        "asset": USDC,
                        "symbol": "USDC",
                        "decimals": 6,
                        "name": "USDC",
                        "version": "2",
                        "assetTransferMethod": "eip3009",
                    },
                    {
                        "asset": USDT,
                        "symbol": "USDT",
                        "decimals": 6,
                        "name": "Tether USD",
                        "version": "1",
                        "assetTransferMethod": "eip3009",
                        "someFutureField": True,
                    },
                ],
            },
        },
        {
            "x402Version": 1,
            "scheme": "exact",
            "network": "celo",
            "extra": {"supportedAssets": []},
        },
        {
            "x402Version": 2,
            "scheme": "upto",
            "network": "eip155:42220",
            "extra": {
                "facilitatorAddress": "0x0d74d5cefd2e7f24e623330ebe3d8d4cb45ffb48"
            },
        },
    ],
    "extensions": ["eip2612GasSponsoring", "payment-identifier"],
    "signers": {"eip155:42220": ["0x0d74D5Cefd2e7F24E623330ebE3d8D4cB45fFB48"]},
}

V2_OFFER = {
    "scheme": "exact",
    "network": "eip155:42220",
    "amount": "10000",
    "asset": USDC,
    "payTo": PAY_TO,
    "maxTimeoutSeconds": 60,
    "extra": {"name": "USDC", "version": "2", "assetTransferMethod": "eip3009"},
}

V2_PAYLOAD = {
    "x402Version": 2,
    "resource": {
        "url": SELLER_URL,
        "description": "Current weather",
        "mimeType": "application/json",
    },
    "accepts": [V2_OFFER],
}

V1_PAYLOAD = {
    "x402Version": 1,
    "error": "X-PAYMENT header is required",
    "accepts": [
        {
            "scheme": "exact",
            "network": "celo",
            "maxAmountRequired": "2500000",
            "resource": SELLER_URL,
            "description": "Current weather",
            "mimeType": "application/json",
            "payTo": PAY_TO,
            "maxTimeoutSeconds": 300,
            "asset": USDT.lower(),
            "extra": {"name": "Tether USD", "version": "1"},
        }
    ],
}


def _b64(payload: dict) -> str:
    return base64.b64encode(json.dumps(payload).encode()).decode()


def _v2_response(payload: dict) -> httpx.Response:
    return httpx.Response(402, json={}, headers={"payment-required": _b64(payload)})


@pytest.fixture(autouse=True)
def dns(monkeypatch):
    """Serve DNS from a dict so no test resolves a real name.

    Every host resolves to one public address unless a test says otherwise.
    Values are an address or a list of addresses.
    """
    table: dict[str, object] = {}

    def fake_getaddrinfo(host, port, family=0, type=0, proto=0, flags=0):
        answer = table.get(host, PUBLIC_IP)
        answers = answer if isinstance(answer, list) else [answer]
        return [
            (
                socket.AF_INET6 if ":" in ip else socket.AF_INET,
                socket.SOCK_STREAM,
                6,
                "",
                (ip, port, 0, 0) if ":" in ip else (ip, port),
            )
            for ip in answers
        ]

    monkeypatch.setattr(socket, "getaddrinfo", fake_getaddrinfo)
    return table


class _Transport:
    """Serve the seller and the facilitator, recording every request.

    Requests arrive addressed to the pinned IP, so routing is by Host header.
    """

    def __init__(self, seller):
        self.seller = seller
        self.requests: list[httpx.Request] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        host = request.headers.get("host")
        if host == httpx.URL(get_facilitator_url("mainnet")).host:
            return httpx.Response(200, json=SUPPORTED_MAINNET)
        if host == httpx.URL(get_facilitator_url("testnet")).host:
            return httpx.Response(200, json={"kinds": []})
        return self.seller(request)

    @property
    def seller_requests(self) -> list[httpx.Request]:
        return [r for r in self.requests if r.headers.get("host") == SELLER_HOST]

    @property
    def facilitator_requests(self) -> list[httpx.Request]:
        return [
            r for r in self.requests if r.headers.get("host", "").startswith("api.x402")
        ]


def _service(seller) -> tuple[X402Service, _Transport]:
    transport = _Transport(seller)
    return X402Service(transport=httpx.MockTransport(transport)), transport


async def test_v2_402_header_is_decoded_and_priced():
    service, transport = _service(lambda request: _v2_response(V2_PAYLOAD))
    result = await service.get_payment_requirements(SELLER_URL)

    assert result.is_x402 is True
    assert result.status_code == 402
    assert result.x402_version == 2
    assert result.resource == SELLER_URL
    assert result.description == "Current weather"
    assert result.mime_type == "application/json"
    assert result.error is None

    (offer,) = result.offers
    assert offer.scheme == "exact"
    assert offer.network == "eip155:42220"
    assert offer.pay_to == PAY_TO
    assert offer.asset == USDC
    assert offer.amount == "10000"
    assert offer.amount_formatted == "0.01"
    assert offer.asset_symbol == "USDC"
    assert offer.asset_decimals == 6
    assert offer.max_timeout_seconds == 60
    assert offer.resource == SELLER_URL
    assert offer.error is None
    assert offer.extra == {
        "name": "USDC",
        "version": "2",
        "assetTransferMethod": "eip3009",
    }

    (seller_request,) = transport.seller_requests
    assert seller_request.method == "GET"
    assert seller_request.content == b""
    sent = {name.lower() for name in seller_request.headers}
    assert not sent & {"x-payment", "payment-signature"}


async def test_v1_402_body_is_decoded_and_priced():
    service, _ = _service(lambda request: httpx.Response(402, json=V1_PAYLOAD))
    result = await service.get_payment_requirements(SELLER_URL, method="POST")

    assert result.is_x402 is True
    assert result.method == "POST"
    assert result.x402_version == 1
    assert result.error == "X-PAYMENT header is required"
    # v1 has no top-level resource; it is lifted from the offer.
    assert result.resource == SELLER_URL
    assert result.description == "Current weather"

    (offer,) = result.offers
    assert offer.network == "celo"
    assert offer.amount == "2500000"
    # The asset is matched case-insensitively against the facilitator list.
    assert offer.asset_symbol == "USDT"
    assert offer.amount_formatted == "2.5"
    assert offer.max_timeout_seconds == 300
    assert offer.extra == {"name": "Tether USD", "version": "1"}


async def test_post_sends_no_body():
    service, transport = _service(lambda request: httpx.Response(402, json=V1_PAYLOAD))
    await service.get_payment_requirements(SELLER_URL, method="post")

    (seller_request,) = transport.seller_requests
    assert seller_request.method == "POST"
    assert seller_request.content == b""


async def test_unknown_asset_or_network_leaves_amount_formatted_null():
    other_chain = {
        **V2_PAYLOAD,
        "accepts": [
            {**V2_OFFER, "network": "eip155:8453"},
            {**V2_OFFER, "asset": "0x" + "ab" * 20},
        ],
    }
    service, transport = _service(lambda request: _v2_response(other_chain))
    result = await service.get_payment_requirements(SELLER_URL)

    assert [o.amount_formatted for o in result.offers] == [None, None]
    assert [o.amount for o in result.offers] == ["10000", "10000"]
    # Only the Celo offer triggered a facilitator lookup.
    assert len(transport.facilitator_requests) == 1


async def test_facilitator_outage_does_not_fail_the_lookup():
    def handler(request):
        if request.headers.get("host", "").startswith("api.x402"):
            return httpx.Response(503, text="down")
        return _v2_response(V2_PAYLOAD)

    service = X402Service(transport=httpx.MockTransport(handler))
    result = await service.get_payment_requirements(SELLER_URL)

    assert result.is_x402 is True
    assert result.offers[0].amount == "10000"
    assert result.offers[0].amount_formatted is None


async def test_200_response_is_not_x402():
    service, _ = _service(lambda request: httpx.Response(200, json={"temp": 21}))
    result = await service.get_payment_requirements(SELLER_URL)

    assert result.is_x402 is False
    assert result.status_code == 200
    assert result.offers == []
    assert result.error is None


async def test_redirects_are_reported_not_followed():
    def seller(request):
        return httpx.Response(302, headers={"Location": "https://evil.example/pay"})

    service, transport = _service(seller)
    result = await service.get_payment_requirements(SELLER_URL)

    assert result.is_x402 is False
    assert result.status_code == 302
    assert len(transport.requests) == 1


async def test_402_without_terms_is_reported_with_an_error():
    service, _ = _service(lambda request: httpx.Response(402, text="Pay up"))
    result = await service.get_payment_requirements(SELLER_URL)

    assert result.is_x402 is False
    assert result.status_code == 402
    assert "payment-required" in result.error


async def test_undecodable_header_is_reported_with_an_error():
    def seller(request):
        return httpx.Response(402, json={}, headers={"payment-required": "!!not b64"})

    service, _ = _service(seller)
    result = await service.get_payment_requirements(SELLER_URL)

    assert result.is_x402 is False
    assert "Could not decode" in result.error


async def test_header_without_accepts_is_not_x402():
    payload = {"x402Version": 2, "resource": {"url": SELLER_URL}}
    service, _ = _service(lambda request: _v2_response(payload))
    result = await service.get_payment_requirements(SELLER_URL)

    assert result.is_x402 is False
    assert result.offers == []
    assert "no 'accepts' list" in result.error


async def test_no_decodable_offer_is_not_x402():
    payload = {**V2_PAYLOAD, "accepts": ["not an object", {"scheme": "exact"}]}
    service, _ = _service(lambda request: _v2_response(payload))
    result = await service.get_payment_requirements(SELLER_URL)

    assert result.is_x402 is False
    assert result.offers == []
    assert "offer 0: not an object" in result.error
    assert "offer 1: scheme or network missing" in result.error
    assert "No offer in 'accepts' could be decoded" in result.error


async def test_offers_with_non_string_scheme_or_network_are_skipped():
    payload = {
        **V2_PAYLOAD,
        "accepts": [{**V2_OFFER, "scheme": 7}, {**V2_OFFER, "network": None}, V2_OFFER],
    }
    service, _ = _service(lambda request: _v2_response(payload))
    result = await service.get_payment_requirements(SELLER_URL)

    assert result.is_x402 is True
    assert len(result.offers) == 1
    assert "offer 0: scheme or network missing or not a string" in result.error
    assert "offer 1: scheme or network missing or not a string" in result.error


async def test_negative_amount_offer_is_skipped():
    payload = {**V2_PAYLOAD, "accepts": [{**V2_OFFER, "amount": "-10000"}, V2_OFFER]}
    service, _ = _service(lambda request: _v2_response(payload))
    result = await service.get_payment_requirements(SELLER_URL)

    assert [o.amount for o in result.offers] == ["10000"]
    assert "offer 0: negative amount -10000" in result.error


async def test_oversize_header_is_rejected_without_decoding():
    padded = {**V2_PAYLOAD, "pad": "x" * MAX_HEADER_BYTES}
    header = _b64(padded)
    assert len(header) > MAX_HEADER_BYTES

    def seller(request):
        return httpx.Response(402, json={}, headers={"payment-required": header})

    service, _ = _service(seller)
    result = await service.get_payment_requirements(SELLER_URL)

    assert result.is_x402 is False
    assert result.offers == []
    assert f"the cap is {MAX_HEADER_BYTES}" in result.error


async def test_oversize_offer_extra_is_dropped_with_an_error():
    big = {**V2_OFFER, "extra": {"name": "USDC", "pad": "x" * MAX_EXTRA_BYTES}}
    service, _ = _service(
        lambda request: _v2_response({**V2_PAYLOAD, "accepts": [big]})
    )
    result = await service.get_payment_requirements(SELLER_URL)

    (offer,) = result.offers
    assert result.is_x402 is True
    assert offer.amount_formatted == "0.01"
    assert offer.extra == {}
    assert offer.error.startswith("extra dropped:")
    assert str(MAX_EXTRA_BYTES) in offer.error


async def test_oversize_kind_extra_is_dropped_with_an_error():
    padded_kind = {
        "x402Version": 2,
        "scheme": "exact",
        "network": "eip155:42220",
        "extra": {
            **SUPPORTED_MAINNET["kinds"][0]["extra"],
            "pad": "x" * MAX_EXTRA_BYTES,
        },
    }

    def handler(request):
        return httpx.Response(200, json={"kinds": [padded_kind]})

    service = X402Service(transport=httpx.MockTransport(handler))
    result = await service.get_facilitator_support()

    (kind,) = result.kinds
    # The modelled fields are still read from the raw extra; only the
    # passthrough copy is dropped.
    assert [a.symbol for a in kind.supported_assets] == ["USDC", "USDT"]
    assert kind.extra == {}
    assert kind.error.startswith("extra dropped:")


async def test_non_https_url_is_rejected_before_any_request():
    service, transport = _service(lambda request: httpx.Response(200))

    with pytest.raises(ValueError, match="Only HTTPS"):
        await service.get_payment_requirements("http://api.example.com/v1/weather")
    with pytest.raises(ValueError, match="Only HTTPS"):
        await service.get_payment_requirements("ftp://api.example.com/x")
    with pytest.raises(ValueError, match="Only HTTPS"):
        await service.get_payment_requirements("not a url")

    assert transport.requests == []


@pytest.mark.parametrize(
    "host",
    [
        "10.0.0.1",
        "127.0.0.1",
        "[::1]",
        "169.254.169.254",
        "[::ffff:10.0.0.1]",
        "[fe80::1]",
        "[fc00::1]",
        "0.0.0.0",
        "100.64.0.1",
        "224.0.0.1",
        "[64:ff9b::a9fe:a9fe]",
    ],
)
async def test_private_literal_ip_is_rejected_before_any_request(host):
    service, transport = _service(lambda request: httpx.Response(200))

    with pytest.raises(ValueError, match="not a public address"):
        await service.get_payment_requirements(f"https://{host}/v1/weather")

    assert transport.requests == []


async def test_hostname_resolving_to_a_private_ip_is_rejected(dns):
    service, transport = _service(lambda request: httpx.Response(200))

    for answer in ("10.0.0.1", "::1", "::ffff:169.254.169.254"):
        dns[SELLER_HOST] = answer
        with pytest.raises(ValueError, match="resolves to a non-public address"):
            await service.get_payment_requirements(SELLER_URL)

    # One private answer among public ones is enough to refuse.
    dns[SELLER_HOST] = [PUBLIC_IP, "192.168.1.1"]
    with pytest.raises(ValueError, match="192.168.1.1"):
        await service.get_payment_requirements(SELLER_URL)

    assert transport.requests == []


async def test_unresolvable_hostname_is_rejected(monkeypatch):
    def failing_getaddrinfo(*args, **kwargs):
        raise socket.gaierror(8, "nodename nor servname provided")

    monkeypatch.setattr(socket, "getaddrinfo", failing_getaddrinfo)
    service, transport = _service(lambda request: httpx.Response(200))

    with pytest.raises(ValueError, match="Could not resolve api.example.com"):
        await service.get_payment_requirements(SELLER_URL)

    assert transport.requests == []


async def test_requests_go_to_the_pinned_address(dns):
    dns[SELLER_HOST] = [PUBLIC_IPV6, PUBLIC_IP_2]
    service, transport = _service(lambda request: _v2_response(V2_PAYLOAD))
    result = await service.get_payment_requirements(SELLER_URL)

    assert result.is_x402 is True
    (seller_request,) = transport.seller_requests
    # IPv4 is preferred when both are offered; name stays for Host and SNI.
    assert seller_request.url.host == PUBLIC_IP_2
    assert seller_request.url.port is None
    assert seller_request.url.path == "/v1/weather"
    assert seller_request.headers["host"] == SELLER_HOST
    assert seller_request.extensions["sni_hostname"] == SELLER_HOST

    (facilitator_request,) = transport.facilitator_requests
    assert facilitator_request.url.host == PUBLIC_IP
    assert facilitator_request.headers["host"] == "api.x402.celo.org"
    assert facilitator_request.extensions["sni_hostname"] == "api.x402.celo.org"


async def test_public_literal_ip_is_fetched_as_is():
    service, transport = _service(lambda request: httpx.Response(200))
    result = await service.get_payment_requirements(f"https://{PUBLIC_IP}/v1/weather")

    assert result.status_code == 200
    (request,) = transport.requests
    assert request.url.host == PUBLIC_IP
    assert "sni_hostname" not in request.extensions


async def test_non_443_port_is_rejected_before_any_request():
    service, transport = _service(lambda request: httpx.Response(200))

    with pytest.raises(ValueError, match="Only port 443 is fetched, got 8443"):
        await service.get_payment_requirements(f"https://{SELLER_HOST}:8443/x")
    with pytest.raises(ValueError, match="Only port 443 is fetched, got 80"):
        await service.get_payment_requirements(f"https://{SELLER_HOST}:80/x")
    assert transport.requests == []

    # An explicit :443 is the default port and is fine.
    result = await service.get_payment_requirements(f"https://{SELLER_HOST}:443/x")
    assert result.status_code == 200


async def test_url_credentials_are_rejected_and_not_echoed():
    service, transport = _service(lambda request: httpx.Response(200))

    with pytest.raises(ValueError, match="credentials") as info:
        await service.get_payment_requirements(
            f"https://alice:s3cretpw@{SELLER_HOST}/v1/weather"
        )

    assert "s3cretpw" not in str(info.value)
    assert "alice" not in str(info.value)
    assert transport.requests == []


async def test_unsupported_method_is_rejected_before_any_request():
    service, transport = _service(lambda request: httpx.Response(200))

    with pytest.raises(ValueError, match="Unsupported method: DELETE"):
        await service.get_payment_requirements(SELLER_URL, method="DELETE")

    assert transport.requests == []


async def test_non_string_arguments_are_rejected():
    service, transport = _service(lambda request: httpx.Response(200))

    with pytest.raises(ValueError, match="url must be a string"):
        await service.get_payment_requirements(123)
    with pytest.raises(ValueError, match="method must be a string"):
        await service.get_payment_requirements(SELLER_URL, method=5)
    with pytest.raises(ValueError, match="network must be a string"):
        await service.get_facilitator_support(42220)

    assert transport.requests == []


async def test_oversize_response_is_rejected():
    def seller(request):
        return httpx.Response(402, content=b"x" * (MAX_RESPONSE_BYTES + 1))

    service, _ = _service(seller)

    with pytest.raises(ValueError, match="exceeded"):
        await service.get_payment_requirements(SELLER_URL)


class _DripStream(httpx.AsyncByteStream):
    """A body that never finishes but never stalls long enough to time out
    a per-read timeout."""

    async def __aiter__(self):
        while True:
            await asyncio.sleep(0.01)
            yield b"x"


async def test_total_deadline_covers_a_dripping_response():
    service, _ = _service(lambda request: httpx.Response(402, stream=_DripStream()))
    service.timeout = 0.2

    with pytest.raises(ValueError, match="did not finish within 0.2 seconds"):
        await service.get_payment_requirements(SELLER_URL)


async def test_total_deadline_covers_dns(monkeypatch):
    async def slow_resolve(host):
        await asyncio.sleep(5)
        return []

    monkeypatch.setattr(x402_service, "_resolve", slow_resolve)
    service, transport = _service(lambda request: httpx.Response(200))
    service.timeout = 0.1

    with pytest.raises(ValueError, match="did not finish within 0.1 seconds"):
        await service.get_payment_requirements(SELLER_URL)

    assert transport.requests == []


async def test_network_error_becomes_a_value_error():
    def seller(request):
        raise httpx.ConnectError("boom", request=request)

    service, _ = _service(seller)

    with pytest.raises(ValueError, match="Could not reach api.example.com: boom"):
        await service.get_payment_requirements(SELLER_URL)


async def test_empty_exception_message_falls_back_to_the_type_name():
    def seller(request):
        raise httpx.ConnectTimeout("", request=request)

    service, _ = _service(seller)

    with pytest.raises(
        ValueError, match="Could not reach api.example.com: ConnectTimeout"
    ):
        await service.get_payment_requirements(SELLER_URL)


async def test_facilitator_support_is_parsed():
    service, transport = _service(lambda request: httpx.Response(200))
    result = await service.get_facilitator_support("mainnet")

    assert result.network == "mainnet"
    assert result.facilitator_url == "https://api.x402.celo.org/supported"
    assert result.extensions == ["eip2612GasSponsoring", "payment-identifier"]
    assert result.signers == {
        "eip155:42220": ["0x0d74D5Cefd2e7F24E623330ebE3d8D4cB45fFB48"]
    }
    assert [(k.x402_version, k.scheme, k.network) for k in result.kinds] == [
        (2, "exact", "eip155:42220"),
        (1, "exact", "celo"),
        (2, "upto", "eip155:42220"),
    ]

    exact = result.kinds[0]
    assert exact.extensions == ["eip2612GasSponsoring", "payment-identifier"]
    assert exact.default_asset.symbol == "USDC"
    assert exact.default_asset.decimals == 6
    assert [a.symbol for a in exact.supported_assets] == ["USDC", "USDT"]
    assert exact.supported_assets[1].asset_transfer_method == "eip3009"
    assert exact.supported_assets[1].name == "Tether USD"
    assert exact.error is None
    # Unknown fields survive in the raw extra rather than breaking parsing.
    assert exact.extra["supportedAssets"][1]["someFutureField"] is True

    upto = result.kinds[2]
    assert upto.default_asset is None
    assert upto.supported_assets == []
    assert upto.facilitator_address == "0x0d74d5cefd2e7f24e623330ebe3d8d4cb45ffb48"

    (request,) = transport.requests
    assert request.method == "GET"
    assert request.headers["host"] == "api.x402.celo.org"
    assert request.url.path == "/supported"


async def test_facilitator_support_accepts_testnet_aliases():
    service, transport = _service(lambda request: httpx.Response(200))

    for name in ("testnet", "celo-sepolia"):
        result = await service.get_facilitator_support(name)
        assert result.network == "testnet"
        assert result.kinds == []

    assert {r.headers["host"] for r in transport.requests} == {
        "api.x402.sepolia.celo.org"
    }


async def test_facilitator_support_rejects_unknown_network():
    service, transport = _service(lambda request: httpx.Response(200))

    with pytest.raises(ValueError, match="Unsupported x402 network"):
        await service.get_facilitator_support("alfajores")

    assert transport.requests == []


async def test_facilitator_support_rejects_malformed_list():
    def handler(request):
        return httpx.Response(200, json={"hello": "world"})

    service = X402Service(transport=httpx.MockTransport(handler))

    with pytest.raises(ValueError, match="no 'kinds' list"):
        await service.get_facilitator_support()


async def test_check_seller_reads_vet402_without_a_key():
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, json={"recommendation": "ALLOW"})

    service = X402Service(transport=httpx.MockTransport(handler))
    result = await service.check_seller(SELLER_URL, "post")
    (request,) = seen
    assert request.method == "GET" and request.headers["host"] == "vet402.com"
    assert request.url.path == "/api/v1/check" and result["recommendation"] == "ALLOW"
    assert dict(request.url.params) == {"url": SELLER_URL, "method": "POST"}
    assert "authorization" not in request.headers
    with pytest.raises(ValueError, match="https"):
        await service.check_seller("http://api.example.com/x")
    assert len(seen) == 1
    down = X402Service(transport=httpx.MockTransport(lambda r: httpx.Response(503)))
    with pytest.raises(ValueError, match="503"):
        await down.check_seller(SELLER_URL)


async def test_check_seller_rejects_a_json_array():
    service = X402Service(
        transport=httpx.MockTransport(
            lambda request: httpx.Response(200, content=b"[]")
        )
    )

    with pytest.raises(ValueError, match="not a JSON object"):
        await service.check_seller(SELLER_URL)


async def test_check_seller_rejects_invalid_json():
    service = X402Service(
        transport=httpx.MockTransport(lambda request: httpx.Response(200, content=b"{"))
    )

    with pytest.raises(ValueError, match="invalid JSON"):
        await service.check_seller(SELLER_URL)


async def test_check_seller_rejects_unsupported_method_before_any_request():
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, json={"recommendation": "ALLOW"})

    service = X402Service(transport=httpx.MockTransport(handler))
    with pytest.raises(ValueError, match="Unsupported method: DELETE"):
        await service.check_seller(SELLER_URL, "DELETE")

    assert seen == []


async def test_check_seller_sends_the_vet402_key_only_when_set(monkeypatch):
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, json={"recommendation": "ALLOW"})

    service = X402Service(transport=httpx.MockTransport(handler))
    monkeypatch.delenv("CELO_MCP_VET402_API_KEY", raising=False)
    await service.check_seller(SELLER_URL)
    monkeypatch.setenv("CELO_MCP_VET402_API_KEY", "test-key")
    await service.check_seller(SELLER_URL)
    assert "authorization" not in seen[0].headers
    assert seen[1].headers["authorization"] == "Bearer test-key"
    assert seen[1].headers["host"] == "vet402.com"


async def test_extra_headers_never_go_to_a_seller():
    transport = httpx.MockTransport(lambda r: httpx.Response(200))
    service = X402Service(transport=transport)
    key = {"Authorization": "Bearer k"}
    with pytest.raises(ValueError, match="only sent to vet402.com"):
        await service._fetch("GET", SELLER_URL, extra_headers=key)
