"""Opt-in: read the live Celo x402 facilitator through a real MCP client.

Skipped by default like test_tools_onchain.py:

    RUN_ONCHAIN_TESTS=1 pytest tests/test_x402_onchain.py -v

Goes through mcp.Client so the advertised outputSchema is validated against
what the facilitator actually serves today.
"""

import os

import pytest
from mcp import Client

from celo_mcp import server

pytestmark = pytest.mark.skipif(
    not os.environ.get("RUN_ONCHAIN_TESTS"),
    reason="set RUN_ONCHAIN_TESTS=1 to run live chain checks",
)

MAINNET_USDC = "0xcebA9300f2b948710d2653dD7B07f33A8B32118C"


@pytest.fixture(autouse=True)
def _services():
    server.init_services()


async def test_mainnet_facilitator_supports_usdc():
    async with Client(server.server) as client:
        result = await client.call_tool(
            "get_x402_facilitator_support", {"network": "mainnet"}
        )

    assert result.is_error is not True, result.content[0].text
    support = result.structured_content
    assert support["network"] == "mainnet"
    assert support["facilitator_url"] == "https://api.x402.celo.org/supported"

    exact = [
        k
        for k in support["kinds"]
        if k["scheme"] == "exact" and k["network"] == "eip155:42220"
    ]
    assert exact, "no v2 exact kind for Celo mainnet"
    assets = {a["address"].lower(): a for a in exact[0]["supported_assets"]}
    usdc = assets[MAINNET_USDC.lower()]
    assert usdc["symbol"] == "USDC"
    assert usdc["decimals"] == 6
    assert usdc["asset_transfer_method"] == "eip3009"


async def test_facilitator_endpoint_itself_is_not_x402():
    # The facilitator answers 200 to a plain GET, which exercises the
    # non-402 path of the URL tool against a real server.
    async with Client(server.server) as client:
        result = await client.call_tool(
            "get_x402_payment_requirements",
            {"url": "https://api.x402.celo.org/supported"},
        )

    assert result.is_error is not True, result.content[0].text
    assert result.structured_content["is_x402"] is False
    assert result.structured_content["status_code"] == 200
