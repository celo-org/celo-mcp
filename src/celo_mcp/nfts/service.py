"""NFT service for ERC-721 and ERC-1155 operations."""

import asyncio
import base64
import json
import logging
from collections.abc import Callable
from typing import Any, Literal
from urllib.parse import unquote

import httpx
from web3 import Web3

from ..blockchain_data import CeloClient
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

# Interface IDs
ERC721_INTERFACE_ID = "0x80ac58cd"
ERC1155_INTERFACE_ID = "0xd9b67a26"

IPFS_GATEWAY = "https://ipfs.io/ipfs/"
METADATA_TIMEOUT_SECONDS = 10.0

_METADATA_STRING_FIELDS = (
    "name",
    "description",
    "image",
    "external_url",
    "animation_url",
    "background_color",
)


def _parse_token_id(token_id: str | int) -> int:
    """Accept a token id as an int, a decimal string or a 0x hex string."""
    if isinstance(token_id, bool):
        raise ValueError(f"Invalid token ID: {token_id!r}")
    if isinstance(token_id, int):
        value = token_id
    else:
        text = str(token_id).strip()
        try:
            value = int(text, 16) if text.lower().startswith("0x") else int(text)
        except ValueError:
            raise ValueError(f"Invalid token ID: {token_id!r}") from None
    if value < 0 or value >= 2**256:
        raise ValueError(f"Token ID out of uint256 range: {token_id!r}")
    return value


def _resolve_uri(uri: str, token_id: int) -> str:
    """Turn an on-chain metadata URI into one that can be fetched.

    ERC-1155 lets a contract return one template with ``{id}`` for every
    token; the client substitutes the id as 64 lowercase hex digits. ipfs://
    URIs go through a public gateway.
    """
    uri = uri.replace("{id}", format(token_id, "064x"))
    if uri.startswith("ipfs://"):
        uri = IPFS_GATEWAY + uri[len("ipfs://") :].removeprefix("ipfs/")
    return uri


def _decode_data_uri(uri: str) -> dict[str, Any] | None:
    """Parse a data: URI holding JSON (base64 or percent-encoded)."""
    header, _, payload = uri.partition(",")
    if ";base64" in header:
        text = base64.b64decode(payload).decode("utf-8")
    else:
        text = unquote(payload)
    result = json.loads(text)
    return result if isinstance(result, dict) else None


def _parse_metadata(raw: dict[str, Any]) -> NFTMetadata:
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
        if fields.get(key, "").startswith("ipfs://"):
            fields[key] = _resolve_uri(fields[key], 0)
    attributes = raw.get("attributes")
    if isinstance(attributes, list):
        fields["attributes"] = [a for a in attributes if isinstance(a, dict)]
    elif isinstance(attributes, dict):
        fields["attributes"] = [
            {"trait_type": k, "value": v} for k, v in attributes.items()
        ]
    return NFTMetadata(**fields)


class NFTService:
    """Service for NFT operations."""

    def __init__(
        self,
        client: CeloClient,
        transport: httpx.BaseTransport | None = None,
    ):
        """Initialize NFT service.

        Args:
            client: Celo blockchain client
            transport: httpx transport override. Tests use this to serve
                metadata documents without touching the network.
        """
        self.client = client
        self._transport = transport

    def _contract(self, address: str, abi: list[dict[str, Any]]):
        return self.client.w3.eth.contract(
            address=Web3.to_checksum_address(address), abi=abi
        )

    @staticmethod
    async def _call(fn: Callable[[], Any]) -> Any:
        """Run a blocking web3 call without holding the event loop."""
        return await asyncio.get_event_loop().run_in_executor(None, fn)

    async def _try_call(self, fn: Callable[[], Any]) -> Any | None:
        """A contract call that is allowed to be missing or to revert."""
        try:
            return await self._call(fn)
        except Exception as e:
            logger.debug(f"Optional contract call failed: {e}")
            return None

    async def _supports_interface(self, contract_address: str, interface_id: str):
        contract = self._contract(contract_address, ERC165_ABI)
        iid = bytes.fromhex(interface_id[2:])
        return await self._try_call(contract.functions.supportsInterface(iid).call)

    async def _detect_token_standard(self, contract_address: str) -> TokenStandard:
        """Detect if contract is ERC721 or ERC1155 via ERC-165.

        ERC-1155 is checked first because it is the more specific interface.
        A contract that answers neither (or has no supportsInterface) is
        treated as ERC-721, the older standard that predates ERC-165 checks.
        """
        if await self._supports_interface(contract_address, ERC1155_INTERFACE_ID):
            return "ERC1155"
        if await self._supports_interface(contract_address, ERC721_INTERFACE_ID):
            return "ERC721"
        logger.warning(
            f"{contract_address} reports neither ERC-721 nor ERC-1155 via "
            "ERC-165; assuming ERC-721"
        )
        return "ERC721"

    def _http_client(self) -> httpx.AsyncClient:
        kwargs: dict[str, Any] = {
            "timeout": METADATA_TIMEOUT_SECONDS,
            "follow_redirects": True,
        }
        if self._transport is not None:
            kwargs["transport"] = self._transport
        return httpx.AsyncClient(**kwargs)

    async def _fetch_metadata(self, metadata_uri: str) -> dict[str, Any] | None:
        """Fetch the metadata document behind a resolved URI.

        Returns None when the document cannot be fetched or is not a JSON
        object. Metadata lives off-chain and is routinely slow or gone, so a
        failure here must not fail the whole lookup.
        """
        if not metadata_uri:
            return None
        try:
            if metadata_uri.startswith("data:"):
                return _decode_data_uri(metadata_uri)
            async with self._http_client() as client:
                response = await client.get(metadata_uri)
                response.raise_for_status()
                document = response.json()
            return document if isinstance(document, dict) else None
        except Exception as e:
            logger.warning(f"Failed to fetch metadata from {metadata_uri}: {e}")
            return None

    async def get_nft_collection_info(self, contract_address: str) -> NFTCollection:
        """Get NFT collection information.

        Args:
            contract_address: NFT contract address

        Returns:
            NFT collection information
        """
        if not validate_address(contract_address):
            raise ValueError(f"Invalid contract address: {contract_address}")

        standard = await self._detect_token_standard(contract_address)

        # name/symbol/totalSupply are optional for both standards (ERC-1155
        # has none of them in the base interface), so each may be missing.
        contract = self._contract(contract_address, ERC721_ABI)
        name = await self._try_call(contract.functions.name().call)
        symbol = await self._try_call(contract.functions.symbol().call)
        total_supply = await self._try_call(contract.functions.totalSupply().call)

        return NFTCollection(
            contract_address=contract_address,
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
            NFT token information. The metadata is None when the metadata
            URI could not be fetched; the on-chain fields are always filled.

        Raises:
            ValueError: invalid address or token id, or an ERC-721 token that
                does not exist (ownerOf reverts).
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
            except Exception as e:
                raise ValueError(
                    f"Token {token_number} does not exist on {contract_address} "
                    f"(ownerOf reverted: {e})"
                ) from e
            uri_fn = contract.functions.tokenURI(token_number)
        else:
            contract = self._contract(contract_address, ERC1155_ABI)
            uri_fn = contract.functions.uri(token_number)
        raw_uri = await self._try_call(uri_fn.call)

        metadata_uri = _resolve_uri(raw_uri, token_number) if raw_uri else None
        raw_metadata = (
            await self._fetch_metadata(metadata_uri) if metadata_uri else None
        )
        metadata = _parse_metadata(raw_metadata) if raw_metadata is not None else None

        return NFTToken(
            contract_address=contract_address,
            token_id=str(token_number),
            token_standard=standard,
            owner=owner,
            name=metadata.name if metadata else None,
            symbol=collection.symbol,
            metadata=metadata,
            metadata_uri=metadata_uri,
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
                    f"{contract_address} is an ERC-1155 contract: token_id is "
                    "required to read a balance"
                )
            token_number = _parse_token_id(token_id)
            contract = self._contract(contract_address, ERC1155_ABI)
            balance = await self._call(
                contract.functions.balanceOf(owner, token_number).call
            )
            balance_token_id = str(token_number)

        return NFTBalance(
            contract_address=contract_address,
            owner_address=owner_address,
            token_standard=standard,
            token_id=balance_token_id,
            balance=str(balance),
            name=collection.name,
            symbol=collection.symbol,
        )
