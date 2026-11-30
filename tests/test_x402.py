"""Tests for x402 discovery.

Sellers and the facilitator are served through an ``httpx.MockTransport`` so
nothing here touches the network. The transport records every request, which
is how the tests prove no payment header is ever sent and no redirect followed.
"""

import base64
import json

import httpx
import pytest

from celo_mcp.config.x402 import get_facilitator_url
from celo_mcp.x402 import X402Service
from celo_mcp.x402.service import MAX_RESPONSE_BYTES

USDC = "0xcebA9300f2b948710d2653dD7B07f33A8B32118C"
USDT = "0x48065fbBE25f71C9282ddf5e1cD6D6A887483D5e"
PAY_TO = "0x1111111111111111111111111111111111111111"
SELLER_URL = "https://api.example.com/v1/weather"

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


class _Transport:
    """Serve the seller and the facilitator, recording every request."""

    def __init__(self, seller):
        self.seller = seller
        self.requests: list[httpx.Request] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if str(request.url) == f"{get_facilitator_url('mainnet')}/supported":
            return httpx.Response(200, json=SUPPORTED_MAINNET)
        if str(request.url) == f"{get_facilitator_url('testnet')}/supported":
            return httpx.Response(200, json={"kinds": []})
        return self.seller(request)

    @property
    def seller_requests(self) -> list[httpx.Request]:
        return [r for r in self.requests if r.url.host == "api.example.com"]


def _service(seller) -> tuple[X402Service, _Transport]:
    transport = _Transport(seller)
    return X402Service(transport=httpx.MockTransport(transport)), transport


async def test_v2_402_header_is_decoded_and_priced():
    def seller(request):
        return httpx.Response(
            402, json={}, headers={"PAYMENT-REQUIRED": _b64(V2_PAYLOAD)}
        )

    service, transport = _service(seller)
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
    def seller(request):
        return httpx.Response(402, json=V1_PAYLOAD)

    service, _ = _service(seller)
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
    def seller(request):
        return httpx.Response(402, json=V1_PAYLOAD)

    service, transport = _service(seller)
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

    def seller(request):
        return httpx.Response(
            402, json={}, headers={"payment-required": _b64(other_chain)}
        )

    service, transport = _service(seller)
    result = await service.get_payment_requirements(SELLER_URL)

    assert [o.amount_formatted for o in result.offers] == [None, None]
    assert [o.amount for o in result.offers] == ["10000", "10000"]
    # Only the Celo offer triggered a facilitator lookup.
    facilitator_calls = [
        r for r in transport.requests if r.url.host.startswith("api.x402")
    ]
    assert len(facilitator_calls) == 1


async def test_facilitator_outage_does_not_fail_the_lookup():
    def handler(request):
        if request.url.host.startswith("api.x402"):
            return httpx.Response(503, text="down")
        return httpx.Response(
            402, json={}, headers={"payment-required": _b64(V2_PAYLOAD)}
        )

    service = X402Service(transport=httpx.MockTransport(handler))
    result = await service.get_payment_requirements(SELLER_URL)

    assert result.is_x402 is True
    assert result.offers[0].amount == "10000"
    assert result.offers[0].amount_formatted is None


async def test_200_response_is_not_x402():
    def seller(request):
        return httpx.Response(200, json={"temperature": 21})

    service, _ = _service(seller)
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
    def seller(request):
        return httpx.Response(402, text="Payment Required")

    service, _ = _service(seller)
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


async def test_non_https_url_is_rejected_before_any_request():
    service, transport = _service(lambda request: httpx.Response(200))

    with pytest.raises(ValueError, match="Only HTTPS"):
        await service.get_payment_requirements("http://api.example.com/v1/weather")
    with pytest.raises(ValueError, match="Only HTTPS"):
        await service.get_payment_requirements("ftp://api.example.com/x")
    with pytest.raises(ValueError, match="Only HTTPS"):
        await service.get_payment_requirements("not a url")

    assert transport.requests == []


async def test_unsupported_method_is_rejected_before_any_request():
    service, transport = _service(lambda request: httpx.Response(200))

    with pytest.raises(ValueError, match="Unsupported method: DELETE"):
        await service.get_payment_requirements(SELLER_URL, method="DELETE")

    assert transport.requests == []


async def test_oversize_response_is_rejected():
    def seller(request):
        return httpx.Response(402, content=b"x" * (MAX_RESPONSE_BYTES + 1))

    service, _ = _service(seller)

    with pytest.raises(ValueError, match="exceeded"):
        await service.get_payment_requirements(SELLER_URL)


async def test_network_error_becomes_a_value_error():
    def seller(request):
        raise httpx.ConnectError("boom", request=request)

    service, _ = _service(seller)

    with pytest.raises(ValueError, match="Could not reach"):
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
    # Unknown fields survive in the raw extra rather than breaking parsing.
    assert exact.extra["supportedAssets"][1]["someFutureField"] is True

    upto = result.kinds[2]
    assert upto.default_asset is None
    assert upto.supported_assets == []
    assert upto.facilitator_address == "0x0d74d5cefd2e7f24e623330ebe3d8d4cb45ffb48"

    (request,) = transport.requests
    assert request.method == "GET"
    assert str(request.url) == "https://api.x402.celo.org/supported"


async def test_facilitator_support_accepts_testnet_aliases():
    service, transport = _service(lambda request: httpx.Response(200))

    for name in ("testnet", "celo-sepolia"):
        result = await service.get_facilitator_support(name)
        assert result.network == "testnet"
        assert result.kinds == []

    assert {str(r.url) for r in transport.requests} == {
        "https://api.x402.sepolia.celo.org/supported"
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
