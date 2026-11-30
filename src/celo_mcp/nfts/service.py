"""NFT service for ERC-721 and ERC-1155 operations."""

import asyncio
import base64
import ipaddress
import json
import logging
import re
import socket
from collections.abc import Awaitable, Callable
from typing import Any, Literal
from urllib.parse import unquote, urljoin, urlsplit

import httpx
from web3 import Web3
from web3.exceptions import BadFunctionCallOutput, ContractLogicError

from ..blockchain_data import CeloClient
from ..config import get_settings
from ..utils import validate_address
from .models import NFTBalance, NFTCollection, NFTMetadata, NFTToken

logger = logging.getLogger(__name__)

TokenStandard = Literal["ERC721", "ERC1155"]

# ERC-165 Interface Detection ABI
ERC165_ABI = [
    {
        "constant": True,
        "inputs": [{"name": "interfaceId", "type": "bytes4"}],
        "name": "supportsInterface",
        "outputs": [{"name": "", "type": "bool"}],
        "type": "function",
    }
]

# ERC-721 ABI (minimal, plus the optional metadata and enumerable getters)
ERC721_ABI = [
    {
        "constant": True,
        "inputs": [],
        "name": "name",
        "outputs": [{"name": "", "type": "string"}],
        "type": "function",
    },
    {
        "constant": True,
        "inputs": [],
        "name": "symbol",
        "outputs": [{"name": "", "type": "string"}],
        "type": "function",
    },
    {
        "constant": True,
        "inputs": [],
        "name": "totalSupply",
        "outputs": [{"name": "", "type": "uint256"}],
        "type": "function",
    },
    {
        "constant": True,
        "inputs": [{"name": "_owner", "type": "address"}],
        "name": "balanceOf",
        "outputs": [{"name": "", "type": "uint256"}],
        "type": "function",
    },
    {
        "constant": True,
        "inputs": [{"name": "_tokenId", "type": "uint256"}],
        "name": "ownerOf",
        "outputs": [{"name": "", "type": "address"}],
        "type": "function",
    },
    {
        "constant": True,
        "inputs": [{"name": "_tokenId", "type": "uint256"}],
        "name": "tokenURI",
        "outputs": [{"name": "", "type": "string"}],
        "type": "function",
    },
]

# ERC-1155 ABI (minimal)
ERC1155_ABI = [
    {
        "constant": True,
        "inputs": [
            {"name": "_owner", "type": "address"},
            {"name": "_id", "type": "uint256"},
        ],
        "name": "balanceOf",
        "outputs": [{"name": "", "type": "uint256"}],
        "type": "function",
    },
    {
        "constant": True,
        "inputs": [{"name": "_id", "type": "uint256"}],
        "name": "uri",
        "outputs": [{"name": "", "type": "string"}],
        "type": "function",
    },
]

# ERC-20 decimals(): an NFT contract has no reason to have it, so a contract
# that answers is a fungible token sent to the wrong tool.
ERC20_DECIMALS_ABI = [
    {
        "constant": True,
        "inputs": [],
        "name": "decimals",
        "outputs": [{"name": "", "type": "uint8"}],
        "type": "function",
    }
]

# Interface IDs
ERC721_INTERFACE_ID = "0x80ac58cd"
ERC1155_INTERFACE_ID = "0xd9b67a26"

DEFAULT_IPFS_GATEWAY = "https://ipfs.filebase.io/ipfs/"

# The metadata URI comes from tokenURI() of whatever contract the caller
# names, and the server runs unauthenticated, so the fetch is bounded in
# every dimension: total time, body size, redirect hops, and where it may
# connect.
METADATA_TIMEOUT_SECONDS = 10.0
MAX_METADATA_BYTES = 1024 * 1024
MAX_METADATA_REDIRECTS = 3

# Only web3 errors that mean "this contract does not answer this call" are
# treated as optional. Anything else (RPC down, bad response) must surface.
_CONTRACT_CALL_ERRORS = (ContractLogicError, BadFunctionCallOutput)

_TOKEN_ID_PATTERN = re.compile(r"0[xX][0-9a-fA-F]+|[0-9]+")

_METADATA_STRING_FIELDS = (
    "name",
    "description",
    "image",
    "external_url",
    "animation_url",
    "background_color",
)

Resolver = Callable[[str], Awaitable[list[str]]]


class MetadataFetchError(Exception):
    """The metadata document could not be fetched within the limits."""


def _parse_token_id(token_id: str | int) -> int:
    """Accept a token id as an int, a decimal string or a 0x hex string."""
    if isinstance(token_id, bool):
        raise ValueError(f"Invalid token ID: {token_id!r}")
    if isinstance(token_id, int):
        value = token_id
    else:
        text = str(token_id).strip()
        if not _TOKEN_ID_PATTERN.fullmatch(text):
            raise ValueError(f"Invalid token ID: {token_id!r}")
        value = int(text, 16) if text.lower().startswith("0x") else int(text)
    if value < 0 or value >= 2**256:
        raise ValueError(f"Token ID out of uint256 range: {token_id!r}")
    return value


def _resolve_uri(uri: str, token_id: int, gateway: str = DEFAULT_IPFS_GATEWAY) -> str:
    """Turn an on-chain metadata URI into one that can be fetched.

    ERC-1155 lets a contract return one template with ``{id}`` for every
    token; the client substitutes the id as 64 lowercase hex digits. ipfs://
    URIs go through the configured gateway.
    """
    uri = uri.replace("{id}", format(token_id, "064x"))
    if uri.startswith("ipfs://"):
        uri = gateway.rstrip("/") + "/" + uri[len("ipfs://") :].removeprefix("ipfs/")
    return uri


def _decode_data_uri(uri: str) -> dict[str, Any] | None:
    """Parse a data: URI holding JSON (base64 or percent-encoded)."""
    header, _, payload = uri.partition(",")
    if len(payload) > MAX_METADATA_BYTES:
        raise MetadataFetchError(
            f"metadata document is larger than {MAX_METADATA_BYTES} bytes"
        )
    if ";base64" in header:
        text = base64.b64decode(payload).decode("utf-8")
    else:
        text = unquote(payload)
    result = json.loads(text)
    return result if isinstance(result, dict) else None


def _parse_metadata(
    raw: dict[str, Any], token_id: int = 0, gateway: str = DEFAULT_IPFS_GATEWAY
) -> NFTMetadata:
    """Build NFTMetadata from an arbitrary metadata document.

    Metadata in the wild is loose: numbers where strings are expected,
    attributes as an object instead of a list. Coerce rather than reject so a
    sloppy document still yields a model that matches the output schema.
    """
    fields: dict[str, Any] = {}
    for key in _METADATA_STRING_FIELDS:
        value = raw.get(key)
        if value is not None:
            fields[key] = value if isinstance(value, str) else str(value)
    for key in ("image", "animation_url"):
        if key in fields:
            fields[key] = _resolve_uri(fields[key], token_id, gateway)
    attributes = raw.get("attributes")
    if isinstance(attributes, list):
        fields["attributes"] = [a for a in attributes if isinstance(a, dict)]
    elif isinstance(attributes, dict):
        fields["attributes"] = [
            {"trait_type": k, "value": v} for k, v in attributes.items()
        ]
    return NFTMetadata(**fields)


def _is_public_ip(text: str) -> bool:
    try:
        ip = ipaddress.ip_address(text)
    except ValueError:
        return False
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        ip = ip.ipv4_mapped
    # is_global is the IANA special-purpose registry in one flag: it also
    # covers ranges the individual flags miss, such as 100.64.0.0/10 (RFC
    # 6598 shared address space, used by Cloud Run VPC connectors).
    return ip.is_global


async def _default_resolver(host: str) -> list[str]:
    """Resolve a hostname to every address it currently points at."""
    loop = asyncio.get_event_loop()
    infos = await loop.getaddrinfo(host, None, type=socket.SOCK_STREAM)
    return [info[4][0] for info in infos]


class NFTService:
    """Service for NFT operations."""

    def __init__(
        self,
        client: CeloClient,
        transport: httpx.BaseTransport | None = None,
        resolver: Resolver | None = None,
        ipfs_gateway: str | None = None,
    ):
        """Initialize NFT service.

        Args:
            client: Celo blockchain client
            transport: httpx transport override. Tests use this to serve
                metadata documents without touching the network.
            resolver: hostname resolver override, for the same reason.
            ipfs_gateway: HTTP gateway for ipfs:// metadata URIs. Defaults to
                the CELO_MCP_IPFS_GATEWAY setting.
        """
        self.client = client
        self._transport = transport
        self._resolve = resolver or _default_resolver
        self.ipfs_gateway = ipfs_gateway or get_settings().ipfs_gateway

    def _contract(self, address: str, abi: list[dict[str, Any]]):
        return self.client.w3.eth.contract(
            address=Web3.to_checksum_address(address), abi=abi
        )

    @staticmethod
    async def _call(fn: Callable[[], Any]) -> Any:
        """Run a blocking web3 call without holding the event loop."""
        return await asyncio.get_event_loop().run_in_executor(None, fn)

    async def _try_call(self, fn: Callable[[], Any]) -> Any | None:
        """A contract call that is allowed to be missing or to revert.

        Only a revert or an undecodable return counts as "not there". A
        transport failure is re-raised: an RPC outage must not be reported
        as a contract that lacks the function.
        """
        try:
            return await self._call(fn)
        except _CONTRACT_CALL_ERRORS as e:
            logger.debug(f"Optional contract call failed: {e}")
            return None

    async def _supports_interface(
        self, contract_address: str, interface_id: str
    ) -> bool | None:
        contract = self._contract(contract_address, ERC165_ABI)
        iid = bytes.fromhex(interface_id[2:])
        return await self._try_call(contract.functions.supportsInterface(iid).call)

    async def _detect_token_standard(self, contract_address: str) -> TokenStandard:
        """Detect if contract is ERC721 or ERC1155 via ERC-165.

        ERC-1155 is checked first because it is the more specific interface.
        A contract without ERC-165 at all is treated as ERC-721 (the older
        standard predates ERC-165) unless it answers decimals(), which marks
        it as an ERC-20. An address with no code, or a contract that answers
        ERC-165 but denies both interfaces, is an error rather than a guess.
        """
        checksum = Web3.to_checksum_address(contract_address)
        code = await self._call(lambda: self.client.w3.eth.get_code(checksum))
        if not code:
            raise ValueError(
                f"No contract at {checksum}: the address has no code on "
                f"{self.client.network}"
            )

        if await self._supports_interface(contract_address, ERC1155_INTERFACE_ID):
            return "ERC1155"
        supports_721 = await self._supports_interface(
            contract_address, ERC721_INTERFACE_ID
        )
        if supports_721:
            return "ERC721"

        decimals_contract = self._contract(contract_address, ERC20_DECIMALS_ABI)
        decimals = await self._try_call(decimals_contract.functions.decimals().call)
        if decimals is not None:
            raise ValueError(
                f"{checksum} looks like an ERC-20 token (it has decimals()), "
                "not an NFT contract; use get_token_info or get_token_balance"
            )
        if supports_721 is False:
            # ERC-165 answered, and said no to both. (The 1155 answer was
            # falsy to get here; a revert would have given None for 721 too
            # unless the contract is deliberately odd.)
            raise ValueError(
                f"{checksum} supports neither ERC-721 nor ERC-1155 (ERC-165 "
                "returned false for both interface IDs)"
            )
        logger.warning(f"{checksum} has no ERC-165 supportsInterface; assuming ERC-721")
        return "ERC721"

    async def _check_fetch_url(self, url: str) -> None:
        """Refuse URLs the metadata fetcher must not follow.

        Only http(s), no credentials in the URL, and the host must resolve to
        public addresses only: a URI from an arbitrary contract must not be
        able to point the server at itself, its network or a metadata
        service on the host.

        The host is resolved here and again by httpx when it connects, so a
        DNS answer that changes between the two (rebinding) is not caught.
        Pinning the connection to the checked address is tracked in #75,
        which consolidates the outbound-fetch guards into one helper.
        """
        parts = urlsplit(url)
        if parts.scheme not in ("http", "https"):
            raise MetadataFetchError(f"unsupported URL scheme {parts.scheme!r}")
        if parts.username is not None or parts.password is not None:
            raise MetadataFetchError("URL with credentials refused")
        host = parts.hostname
        if not host:
            raise MetadataFetchError("URL has no host")
        if host == "localhost" or host.endswith(".localhost"):
            raise MetadataFetchError("URL points at localhost")
        try:
            addresses = [host] if _is_ip_literal(host) else await self._resolve(host)
        except (OSError, ValueError) as e:
            raise MetadataFetchError(f"cannot resolve {host}: {e}") from e
        if not addresses or not all(_is_public_ip(a) for a in addresses):
            raise MetadataFetchError(
                f"{host} resolves to a private, loopback or reserved address"
            )

    def _http_client(self) -> httpx.AsyncClient:
        kwargs: dict[str, Any] = {
            "timeout": METADATA_TIMEOUT_SECONDS,
            # Redirects are followed by hand so every hop is re-checked.
            "follow_redirects": False,
            "headers": {"Accept": "application/json"},
        }
        if self._transport is not None:
            kwargs["transport"] = self._transport
        return httpx.AsyncClient(**kwargs)

    async def _fetch_json(self, url: str) -> Any:
        """GET a JSON document within the size, hop and address limits."""
        async with self._http_client() as client:
            for _hop in range(MAX_METADATA_REDIRECTS + 1):
                await self._check_fetch_url(url)
                async with client.stream("GET", url) as response:
                    if response.is_redirect:
                        location = response.headers.get("location")
                        if not location:
                            raise MetadataFetchError("redirect without Location")
                        url = urljoin(url, location)
                        continue
                    response.raise_for_status()
                    declared = response.headers.get("content-length")
                    if declared and not (
                        declared.strip().isdigit()
                        and int(declared) <= MAX_METADATA_BYTES
                    ):
                        # A header that is not a number is as untrustworthy
                        # as one that is too large.
                        raise MetadataFetchError(
                            f"metadata document is larger than "
                            f"{MAX_METADATA_BYTES} bytes"
                        )
                    body = bytearray()
                    async for chunk in response.aiter_bytes():
                        body += chunk
                        if len(body) > MAX_METADATA_BYTES:
                            raise MetadataFetchError(
                                f"metadata document is larger than "
                                f"{MAX_METADATA_BYTES} bytes"
                            )
                    return json.loads(bytes(body))
            raise MetadataFetchError(f"more than {MAX_METADATA_REDIRECTS} redirects")

    async def _fetch_metadata(
        self, metadata_uri: str
    ) -> tuple[dict[str, Any] | None, str | None]:
        """Fetch the metadata document behind a resolved URI.

        Returns (document, None) on success and (None, reason) when the
        document cannot be fetched or is not a JSON object. Metadata lives
        off-chain and is routinely slow or gone, so a failure here must not
        fail the whole lookup; the reason is reported next to the null.
        """
        try:
            if metadata_uri.startswith("data:"):
                document = _decode_data_uri(metadata_uri)
            else:
                async with asyncio.timeout(METADATA_TIMEOUT_SECONDS):
                    document = await self._fetch_json(metadata_uri)
        except TimeoutError:
            reason = f"timed out after {METADATA_TIMEOUT_SECONDS:g}s"
        except httpx.HTTPStatusError as e:
            reason = f"HTTP {e.response.status_code}"
        except (MetadataFetchError, httpx.HTTPError) as e:
            reason = str(e)
        except (ValueError, UnicodeDecodeError) as e:
            # json.JSONDecodeError and binascii.Error are both ValueErrors.
            reason = f"not valid JSON: {e}"
        else:
            if isinstance(document, dict):
                return document, None
            reason = "metadata document is not a JSON object"
        logger.warning(f"Failed to fetch metadata from {metadata_uri}: {reason}")
        return None, reason

    async def get_nft_collection_info(self, contract_address: str) -> NFTCollection:
        """Get NFT collection information.

        Args:
            contract_address: NFT contract address

        Returns:
            NFT collection information
        """
        if not validate_address(contract_address):
            raise ValueError(f"Invalid contract address: {contract_address}")
        checksum = Web3.to_checksum_address(contract_address)

        standard = await self._detect_token_standard(contract_address)

        # name/symbol/totalSupply are optional for both standards (ERC-1155
        # has none of them in the base interface), so each may be missing.
        contract = self._contract(contract_address, ERC721_ABI)
        name = await self._try_call(contract.functions.name().call)
        symbol = await self._try_call(contract.functions.symbol().call)
        total_supply = await self._try_call(contract.functions.totalSupply().call)

        return NFTCollection(
            contract_address=checksum,
            name=name,
            symbol=symbol,
            token_standard=standard,
            total_supply=str(total_supply) if total_supply is not None else None,
        )

    async def get_nft_info(
        self, contract_address: str, token_id: str | int
    ) -> NFTToken:
        """Get NFT token information.

        Args:
            contract_address: NFT contract address
            token_id: Token ID (decimal string, 0x hex string or int)

        Returns:
            NFT token information. The metadata is None, with the reason in
            metadata_error, when the metadata URI could not be fetched; the
            on-chain fields are always filled.

        Raises:
            ValueError: invalid address or token id, an address that is not
                an NFT contract, or an ERC-721 token that does not exist
                (ownerOf reverts).
        """
        if not validate_address(contract_address):
            raise ValueError(f"Invalid contract address: {contract_address}")
        token_number = _parse_token_id(token_id)

        collection = await self.get_nft_collection_info(contract_address)
        standard = collection.token_standard

        owner = None
        if standard == "ERC721":
            contract = self._contract(contract_address, ERC721_ABI)
            try:
                owner = await self._call(contract.functions.ownerOf(token_number).call)
            except _CONTRACT_CALL_ERRORS as e:
                raise ValueError(
                    f"Token {token_number} does not exist on "
                    f"{collection.contract_address} ({_revert_reason(e)})"
                ) from None
            uri_fn = contract.functions.tokenURI(token_number)
        else:
            contract = self._contract(contract_address, ERC1155_ABI)
            uri_fn = contract.functions.uri(token_number)
        raw_uri = await self._try_call(uri_fn.call)

        metadata_uri = None
        metadata = None
        metadata_error = None
        if raw_uri:
            metadata_uri = _resolve_uri(raw_uri, token_number, self.ipfs_gateway)
            raw_metadata, metadata_error = await self._fetch_metadata(metadata_uri)
            if raw_metadata is not None:
                metadata = _parse_metadata(
                    raw_metadata, token_number, self.ipfs_gateway
                )

        return NFTToken(
            contract_address=collection.contract_address,
            token_id=str(token_number),
            token_standard=standard,
            owner=owner,
            name=metadata.name if metadata else None,
            symbol=collection.symbol,
            metadata=metadata,
            metadata_uri=metadata_uri,
            metadata_error=metadata_error,
        )

    async def get_nft_balance(
        self,
        contract_address: str,
        owner_address: str,
        token_id: str | int | None = None,
    ) -> NFTBalance:
        """Get NFT balance for an address.

        Args:
            contract_address: NFT contract address
            owner_address: Owner address
            token_id: Token ID (required for ERC1155, ignored for ERC721)

        Returns:
            NFT balance information
        """
        if not validate_address(contract_address):
            raise ValueError(f"Invalid contract address: {contract_address}")
        if not validate_address(owner_address):
            raise ValueError(f"Invalid owner address: {owner_address}")

        collection = await self.get_nft_collection_info(contract_address)
        standard = collection.token_standard
        owner = Web3.to_checksum_address(owner_address)

        if standard == "ERC721":
            contract = self._contract(contract_address, ERC721_ABI)
            balance = await self._call(contract.functions.balanceOf(owner).call)
            balance_token_id = None
        else:
            if token_id is None or token_id == "":
                raise ValueError(
                    f"{collection.contract_address} is an ERC-1155 contract: "
                    "token_id is required to read a balance"
                )
            token_number = _parse_token_id(token_id)
            contract = self._contract(contract_address, ERC1155_ABI)
            balance = await self._call(
                contract.functions.balanceOf(owner, token_number).call
            )
            balance_token_id = str(token_number)

        return NFTBalance(
            contract_address=collection.contract_address,
            owner_address=owner,
            token_standard=standard,
            token_id=balance_token_id,
            balance=str(balance),
            name=collection.name,
            symbol=collection.symbol,
        )


def _is_ip_literal(host: str) -> bool:
    try:
        ipaddress.ip_address(host)
    except ValueError:
        return False
    return True


def _revert_reason(error: Exception) -> str:
    """The human part of a revert, without the raw return data."""
    message = getattr(error, "message", None)
    if isinstance(message, str) and message:
        return message
    return "ownerOf reverted"
