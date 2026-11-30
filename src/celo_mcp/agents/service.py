"""ERC-8004 reads: an agent's registration and its reputation on Celo.

The Identity Registry is an ERC-721 whose token id is the agent id; the
Reputation Registry stores feedback that clients leave per agent. Both are read
with ABI fragments for just the functions used, and the addresses follow
`client.network` so testnet mode reads the Celo Sepolia registries.

Every function signature here was checked against the live mainnet contracts.

The registration URI is attacker-controlled: anyone can register an agent with
any tokenURI, and a hosted server fetching it is a server-side request forgery
surface. So only https:// is fetched directly, redirects are not followed, URLs
with userinfo are refused, and the host is resolved and refused if any address
is loopback, private, link-local or otherwise not a public unicast address.
ipfs:// goes through the operator-configured gateway, which is trusted as
configured, with the CID path restricted to plain path characters.
"""

import asyncio
import ipaddress
import json
import logging
import re
import socket
from collections.abc import Callable
from decimal import Decimal
from typing import Any
from urllib.parse import urlsplit

import httpx
from web3.exceptions import ContractLogicError

from ..config import get_settings
from ..config.contracts import get_contract_address
from ..contracts.service import _to_json_safe
from .models import AgentIdentity, AgentReputation, FeedbackEntry

logger = logging.getLogger(__name__)

IDENTITY_REGISTRY = "IdentityRegistry8004"
REPUTATION_REGISTRY = "ReputationRegistry8004"

ZERO_ADDRESS = "0x0000000000000000000000000000000000000000"

# Total deadline for one registration fetch, DNS lookup included. httpx's own
# timeout is per socket operation, which a slow-drip server can stretch out.
REGISTRATION_TIMEOUT_SECONDS = 10.0
REGISTRATION_MAX_BYTES = 256 * 1024

# What may follow ipfs:// once the gateway prefix is prepended: a CID and an
# optional path of plain segments. No query, fragment, userinfo or dot segments.
_IPFS_PATH = re.compile(r"[A-Za-z0-9._~-]+(?:/[A-Za-z0-9._~-]+)*")

Resolver = Callable[[str], list[str]]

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


def _resolve_host(host: str) -> list[str]:
    """Every address a hostname resolves to, as strings."""
    infos = socket.getaddrinfo(host, None, proto=socket.IPPROTO_TCP)
    return [info[4][0] for info in infos]


def _is_public_address(text: str) -> bool:
    """Whether an IP address is one a public fetch may legitimately reach."""
    address = ipaddress.ip_address(text)
    mapped = getattr(address, "ipv4_mapped", None)
    if mapped is not None:
        address = mapped
    return not (
        address.is_private
        or address.is_loopback
        or address.is_link_local
        or address.is_multicast
        or address.is_reserved
        or address.is_unspecified
    )


class AgentService:
    """Read ERC-8004 agent identities and reputation."""

    def __init__(
        self,
        client,
        transport: httpx.BaseTransport | None = None,
        ipfs_gateway: str | None = None,
        resolver: Resolver | None = None,
    ):
        """Initialize the agent service.

        Args:
            client: Celo blockchain client; its network picks the registries.
            transport: httpx transport override. Tests use this to serve
                registration files from a mock instead of the network.
            ipfs_gateway: URL prefix for ipfs:// URIs. Defaults to the
                CELO_MCP_IPFS_GATEWAY setting.
            resolver: hostname -> addresses, used for the private-address
                check. Defaults to the system resolver; tests inject one.
        """
        self.client = client
        self._transport = transport
        gateway = ipfs_gateway or get_settings().ipfs_gateway
        self.ipfs_gateway = gateway if gateway.endswith("/") else gateway + "/"
        self._resolve = resolver or _resolve_host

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

    # --- registration files -------------------------------------------------

    async def _fetch_registration(
        self, uri: str
    ) -> tuple[dict[str, Any] | None, str | None]:
        """Fetch the registration JSON behind a URI.

        Returns (registration, None) on success and (None, reason) on any
        failure, so a bad or unreachable registration file never fails the
        identity read that found it.
        """
        try:
            async with asyncio.timeout(REGISTRATION_TIMEOUT_SECONDS):
                url = await self._registration_url(uri)
                body = await self._download(url)
        except TimeoutError:
            return None, (
                "Could not fetch registration: timed out after "
                f"{REGISTRATION_TIMEOUT_SECONDS:g} s"
            )
        except (httpx.HTTPError, httpx.InvalidURL) as e:
            logger.warning(f"Could not fetch agent registration for {uri!r}: {e}")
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

    async def _registration_url(self, uri: str) -> str:
        """Turn an agent URI into a URL that is safe to fetch.

        Raises:
            ValueError: The scheme is not fetched, the URL is malformed or
                carries userinfo, or its host is not a public address.
        """
        if uri.startswith("ipfs://"):
            path = uri[len("ipfs://") :].lstrip("/")
            if not _IPFS_PATH.fullmatch(path) or {".", ".."} & set(path.split("/")):
                raise ValueError(
                    "Registration not fetched: the ipfs:// URI is not a CID with "
                    "an optional plain path"
                )
            # The gateway is operator configuration, so it is not subjected to
            # the public-address check: a local IPFS node is a valid choice.
            return self.ipfs_gateway + path

        if not uri.startswith("https://"):
            raise ValueError(
                "Registration not fetched: only https:// and ipfs:// URIs are fetched"
            )

        parts = urlsplit(uri)
        if parts.username is not None or parts.password is not None:
            raise ValueError(
                "Registration not fetched: URIs with userinfo are not fetched"
            )
        host = parts.hostname
        if not host:
            raise ValueError("Registration not fetched: the URI has no host")
        try:
            parts.port
        except ValueError as e:
            raise ValueError(f"Registration not fetched: {e}") from e
        await self._check_public_host(host)
        return uri

    async def _check_public_host(self, host: str) -> None:
        if host == "localhost" or host.endswith(".localhost"):
            raise ValueError(
                "Registration not fetched: the URI points at a private or local address"
            )
        try:
            ipaddress.ip_address(host)
            addresses = [host]
        except ValueError:
            try:
                addresses = await asyncio.to_thread(self._resolve, host)
            except (socket.gaierror, OSError) as e:
                raise ValueError(
                    f"Could not fetch registration: cannot resolve {host}: {e}"
                ) from e
        if not addresses:
            raise ValueError(f"Could not fetch registration: cannot resolve {host}")
        if not all(_is_public_address(a) for a in addresses):
            raise ValueError(
                "Registration not fetched: the URI points at a private or local address"
            )

    async def _download(self, url: str) -> bytes:
        """GET a URL once, no redirects, refusing bodies above the size cap."""
        kwargs: dict[str, Any] = {
            "timeout": REGISTRATION_TIMEOUT_SECONDS,
            "follow_redirects": False,
        }
        if self._transport is not None:
            kwargs["transport"] = self._transport

        async with httpx.AsyncClient(**kwargs) as client:
            async with client.stream("GET", url) as response:
                if 300 <= response.status_code < 400:
                    raise ValueError(
                        "Registration not fetched: the URI redirects (HTTP "
                        f"{response.status_code}) and redirects are not followed"
                    )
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
