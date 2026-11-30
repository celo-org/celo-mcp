"""Opt-in: read a real ERC-8004 agent on Celo mainnet through the MCP client.

Skipped by default like test_tools_onchain.py:

    RUN_ONCHAIN_TESTS=1 pytest tests/test_agents_onchain.py -v
"""

import os

import pytest
from mcp import Client

from celo_mcp import server
from celo_mcp.config.contracts import MAINNET_ADDRESSES

pytestmark = pytest.mark.skipif(
    not os.environ.get("RUN_ONCHAIN_TESTS"),
    reason="set RUN_ONCHAIN_TESTS=1 to run live chain checks",
)

# Mainnet agent 1 is the lowest id with a non-empty getClients(). Feedback can
# be revoked but clients are never removed, so the checks below stay valid.
AGENT_WITH_FEEDBACK = 1
# Mainnet agent 15's tokenURI is an ipfs:// CID; it proves the default gateway
# in CELO_MCP_IPFS_GATEWAY actually serves.
AGENT_WITH_IPFS_URI = 15
UNREGISTERED_AGENT = 99_999_999


@pytest.fixture(autouse=True)
def _mainnet(monkeypatch):
    for var in ("CELO_MCP_RPC_URL", "CELO_MCP_USE_TESTNET"):
        monkeypatch.delenv(var, raising=False)
    server.init_services()


async def test_identity_and_reputation_resolve_for_an_agent_with_feedback():
    async with Client(server.server) as client:
        identity = await client.call_tool(
            "get_agent_identity", {"agent_id": AGENT_WITH_FEEDBACK}
        )
        reputation = await client.call_tool(
            "get_agent_reputation", {"agent_id": AGENT_WITH_FEEDBACK}
        )

    assert identity.is_error is not True, identity.content[0].text
    ident = identity.structured_content
    assert ident["registry_address"] == MAINNET_ADDRESSES["IdentityRegistry8004"]
    assert ident["network"] == "mainnet"
    assert ident["owner"].startswith("0x")
    assert int(ident["owner"], 16) != 0
    assert ident["agent_uri"]

    assert reputation.is_error is not True, reputation.content[0].text
    rep = reputation.structured_content
    assert rep["registry_address"] == MAINNET_ADDRESSES["ReputationRegistry8004"]
    assert len(rep["clients"]) >= 1
    assert int(rep["feedback_count"]) >= 1
    assert rep["summary_value_formatted"] is not None
    assert len(rep["feedback"]) >= 1
    assert all(entry["revoked"] is False for entry in rep["feedback"])


async def test_an_ipfs_registration_resolves_through_the_default_gateway(
    monkeypatch,
):
    monkeypatch.delenv("CELO_MCP_IPFS_GATEWAY", raising=False)
    server.init_services()

    async with Client(server.server) as client:
        result = await client.call_tool(
            "get_agent_identity", {"agent_id": AGENT_WITH_IPFS_URI}
        )

    ident = result.structured_content
    assert ident["agent_uri"].startswith("ipfs://")
    assert ident["registration"] is not None, ident["registration_error"]
    assert ident["registration_error"] is None


async def test_an_unregistered_agent_is_an_error_not_a_traceback():
    async with Client(server.server) as client:
        result = await client.call_tool(
            "get_agent_identity", {"agent_id": UNREGISTERED_AGENT}
        )

    assert result.is_error is True
    assert "Agent not found" in result.content[0].text
    assert "Traceback" not in result.content[0].text
