"""ERC-8004 reads: an agent's registration and its reputation on Celo.

The Identity Registry is an ERC-721 whose token id is the agent id; the
Reputation Registry stores feedback that clients leave per agent. Both are read
with ABI fragments for just the functions used, and the addresses follow
`client.network` so testnet mode reads the Celo Sepolia registries.

Every function signature here was checked against the live mainnet contracts.
"""

import asyncio
import json
import logging
from decimal import Decimal
from typing import Any

import httpx
from web3.exceptions import ContractLogicError

from ..config.contracts import get_contract_address
from ..contracts.service import _to_json_safe
from .models import AgentIdentity, AgentReputation, FeedbackEntry

logger = logging.getLogger(__name__)

IDENTITY_REGISTRY = "IdentityRegistry8004"
REPUTATION_REGISTRY = "ReputationRegistry8004"

ZERO_ADDRESS = "0x0000000000000000000000000000000000000000"
IPFS_GATEWAY = "https://ipfs.io/ipfs/"

REGISTRATION_TIMEOUT_SECONDS = 10.0
REGISTRATION_MAX_BYTES = 256 * 1024

_VIEW = {"type": "function", "stateMutability": "view"}

IDENTITY_ABI: list[dict[str, Any]] = [
    {
        **_VIEW,
        "name": "ownerOf",
        "inputs": [{"name": "tokenId", "type": "uint256"}],
        "outputs": [{"name": "", "type": "address"}],
    },
    {
        **_VIEW,
        "name": "tokenURI",
        "inputs": [{"name": "tokenId", "type": "uint256"}],
        "outputs": [{"name": "", "type": "string"}],
    },
    {
        **_VIEW,
        "name": "getAgentWallet",
        "inputs": [{"name": "agentId", "type": "uint256"}],
        "outputs": [{"name": "", "type": "address"}],
    },
]

REPUTATION_ABI: list[dict[str, Any]] = [
    {
        **_VIEW,
        "name": "getClients",
        "inputs": [{"name": "agentId", "type": "uint256"}],
        "outputs": [{"name": "", "type": "address[]"}],
    },
    {
        **_VIEW,
        "name": "getSummary",
        "inputs": [
            {"name": "agentId", "type": "uint256"},
            {"name": "clientAddresses", "type": "address[]"},
            {"name": "tag1", "type": "string"},
            {"name": "tag2", "type": "string"},
        ],
        "outputs": [
            {"name": "count", "type": "uint64"},
            {"name": "summaryValue", "type": "int128"},
            {"name": "summaryValueDecimals", "type": "uint8"},
        ],
    },
    {
        **_VIEW,
        "name": "readAllFeedback",
        "inputs": [
            {"name": "agentId", "type": "uint256"},
            {"name": "clientAddresses", "type": "address[]"},
            {"name": "tag1", "type": "string"},
            {"name": "tag2", "type": "string"},
            {"name": "includeRevoked", "type": "bool"},
        ],
        "outputs": [
            {"name": "clients", "type": "address[]"},
            {"name": "feedbackIndexes", "type": "uint64[]"},
            {"name": "values", "type": "int128[]"},
            {"name": "valueDecimals", "type": "uint8[]"},
            {"name": "tag1s", "type": "string[]"},
            {"name": "tag2s", "type": "string[]"},
            {"name": "revokedStatuses", "type": "bool[]"},
        ],
    },
]


def _format_with_decimals(value: int, decimals: int) -> str:
    """Scale an integer by 10**decimals without going through a float."""
    return format(Decimal(value).scaleb(-decimals), "f")


def _registration_url(uri: str) -> str | None:
    """The URL to fetch a registration from, or None for schemes we leave alone."""
    if uri.startswith("https://"):
        return uri
    if uri.startswith("ipfs://"):
        return IPFS_GATEWAY + uri[len("ipfs://") :].lstrip("/")
    return None


class AgentService:
    """Read ERC-8004 agent identities and reputation."""

    def __init__(self, client, transport: httpx.BaseTransport | None = None):
        """Initialize the agent service.

        Args:
            client: Celo blockchain client; its network picks the registries.
            transport: httpx transport override. Tests use this to serve
                registration files from a mock instead of the network.
        """
        self.client = client
        self._transport = transport

    def _registry(self, name: str, abi: list[dict[str, Any]]):
        address = get_contract_address(name, self.client.network)
        return address, self.client.w3.eth.contract(address=address, abi=abi)

    async def _owner_of(self, contract, agent_id: int) -> str:
        """ownerOf, turning the ERC-721 revert for an unknown id into a message."""
        try:
            return await asyncio.to_thread(contract.functions.ownerOf(agent_id).call)
        except ContractLogicError as e:
            raise ValueError(
                f"Agent not found: no agent with id {agent_id} in the ERC-8004 "
                f"Identity Registry on {self.client.network}"
            ) from e

    async def get_agent_identity(self, agent_id: int) -> AgentIdentity:
        """Resolve an agent's owner, wallet, URI and registration file.

        Raises:
            ValueError: The agent id is not registered.
        """
        address, identity = self._registry(IDENTITY_REGISTRY, IDENTITY_ABI)

        owner = await self._owner_of(identity, agent_id)
        uri, wallet = await asyncio.gather(
            asyncio.to_thread(identity.functions.tokenURI(agent_id).call),
            asyncio.to_thread(identity.functions.getAgentWallet(agent_id).call),
        )

        registration = None
        registration_error = None
        if uri:
            registration, registration_error = await self._fetch_registration(uri)

        return AgentIdentity(
            agent_id=str(agent_id),
            network=self.client.network,
            registry_address=address,
            owner=owner,
            agent_wallet=None if wallet == ZERO_ADDRESS else wallet,
            agent_uri=uri or None,
            registration=registration,
            registration_error=registration_error,
        )

    async def get_agent_reputation(
        self, agent_id: int, tag1: str = "", tag2: str = ""
    ) -> AgentReputation:
        """Summarise and list the feedback clients left for an agent.

        An agent with no clients gets an empty summary: getSummary itself
        reverts on an empty client list, so it is not called.

        Raises:
            ValueError: The agent id is not registered.
        """
        _, identity = self._registry(IDENTITY_REGISTRY, IDENTITY_ABI)
        address, reputation = self._registry(REPUTATION_REGISTRY, REPUTATION_ABI)

        await self._owner_of(identity, agent_id)
        clients = list(
            await asyncio.to_thread(reputation.functions.getClients(agent_id).call)
        )

        result = AgentReputation(
            agent_id=str(agent_id),
            network=self.client.network,
            registry_address=address,
            tag1=tag1,
            tag2=tag2,
            clients=clients,
        )
        if not clients:
            return result

        summary, feedback = await asyncio.gather(
            asyncio.to_thread(
                reputation.functions.getSummary(agent_id, clients, tag1, tag2).call
            ),
            asyncio.to_thread(
                reputation.functions.readAllFeedback(
                    agent_id, clients, tag1, tag2, False
                ).call
            ),
        )
        count, summary_value, summary_decimals = summary

        result.feedback_count = _to_json_safe(count)
        result.summary_value = _to_json_safe(summary_value)
        result.summary_value_decimals = summary_decimals
        result.summary_value_formatted = _format_with_decimals(
            summary_value, summary_decimals
        )
        result.feedback = [
            FeedbackEntry(
                client=client,
                feedback_index=_to_json_safe(index),
                value=_to_json_safe(value),
                value_decimals=decimals,
                value_formatted=_format_with_decimals(value, decimals),
                tag1=entry_tag1,
                tag2=entry_tag2,
                revoked=revoked,
            )
            for client, index, value, decimals, entry_tag1, entry_tag2, revoked in zip(
                *feedback, strict=True
            )
        ]
        return result

    async def _fetch_registration(
        self, uri: str
    ) -> tuple[dict[str, Any] | None, str | None]:
        """Fetch the registration JSON behind a URI.

        Returns (registration, None) on success and (None, reason) on any
        failure, so a bad or unreachable registration file never fails the
        identity read that found it.
        """
        url = _registration_url(uri)
        if url is None:
            return None, (
                "Registration not fetched: only https:// and ipfs:// URIs are fetched"
            )

        try:
            body = await self._download(url)
        except httpx.HTTPError as e:
            logger.warning(f"Could not fetch agent registration from {url}: {e}")
            return None, f"Could not fetch registration: {e}"
        except ValueError as e:
            return None, str(e)

        try:
            registration = json.loads(body)
        except (UnicodeDecodeError, json.JSONDecodeError) as e:
            return None, f"Registration is not valid JSON: {e}"
        if not isinstance(registration, dict):
            return None, "Registration is not a JSON object"
        return registration, None

    async def _download(self, url: str) -> bytes:
        """GET a URL, refusing bodies above REGISTRATION_MAX_BYTES."""
        kwargs: dict[str, Any] = {
            "timeout": REGISTRATION_TIMEOUT_SECONDS,
            "follow_redirects": True,
        }
        if self._transport is not None:
            kwargs["transport"] = self._transport

        async with httpx.AsyncClient(**kwargs) as client:
            async with client.stream("GET", url) as response:
                if response.status_code >= 400:
                    raise ValueError(
                        f"Could not fetch registration: HTTP {response.status_code}"
                    )
                chunks: list[bytes] = []
                size = 0
                async for chunk in response.aiter_bytes():
                    size += len(chunk)
                    if size > REGISTRATION_MAX_BYTES:
                        raise ValueError(
                            "Registration not fetched: the file exceeds "
                            f"{REGISTRATION_MAX_BYTES // 1024} KiB"
                        )
                    chunks.append(chunk)
        return b"".join(chunks)
