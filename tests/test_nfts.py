"""The NFT tools build their models and reach the client.

NFTService used to construct NFTCollection, NFTToken and NFTBalance with
field names the models did not have (standard=, external_link=, an int
total_supply), so every call raised a ValidationError and the two NFT tools
were unregistered. Reported in #67. These tests drive the service through
fake contracts and a fake metadata server, then through the MCP server, so
the models are built the same way they are in production.
"""

import base64
import json
from types import SimpleNamespace

import httpx
import jsonschema
import pytest
from mcp import Client
from web3 import Web3

from celo_mcp import server
from celo_mcp.nfts import NFTBalance, NFTCollection, NFTService, NFTToken
from celo_mcp.nfts.service import (
    ERC721_INTERFACE_ID,
    ERC1155_INTERFACE_ID,
    _parse_metadata,
    _parse_token_id,
    _resolve_uri,
)

CONTRACT = "0x9f46B8290A6D41B28dA037aDE0C3eBe24a5D1160"
OWNER = "0x29a6520A99656e5b17A34471D5d458eFD3696695"
OTHER = "0x0000000000000000000000000000000000000001"

METADATA = {
    "name": "Punk #1",
    "description": "A punk",
    "image": "ipfs://QmImage/1.png",
    "attributes": [{"trait_type": "Hat", "value": "Cap"}],
}


class _RevertError(Exception):
    pass


class _FakeFunction:
    def __init__(self, result):
        self._result = result

    def call(self):
        if isinstance(self._result, Exception):
            raise self._result
        return self._result


class _FakeFunctions:
    """Answers contract.functions.<name>(*args).call() from a table.

    The table maps a function name to a value, an exception to raise, or a
    callable of the call arguments. Names not in the table revert, like a
    contract that does not implement them.
    """

    def __init__(self, table):
        self._table = table

    def __getattr__(self, name):
        def build(*args):
            if name not in self._table:
                return _FakeFunction(_RevertError(f"{name} not implemented"))
            value = self._table[name]
            if callable(value) and not isinstance(value, Exception):
                value = value(*args)
            return _FakeFunction(value)

        return build


class _FakeEth:
    def __init__(self, table):
        self._table = table
        self.addresses = []

    def contract(self, address, abi):
        self.addresses.append(address)
        return SimpleNamespace(functions=_FakeFunctions(self._table))


def _interface(supported: str):
    def supports(interface_id: bytes) -> bool:
        return "0x" + interface_id.hex() == supported

    return supports


ERC721_TABLE = {
    "supportsInterface": _interface(ERC721_INTERFACE_ID),
    "name": "CeloPunks",
    "symbol": "CPUNK",
    "totalSupply": 10_000,
    "ownerOf": lambda token_id: OWNER
    if token_id == 1
    else _RevertError("ERC721: invalid token ID"),
    "tokenURI": lambda token_id: f"ipfs://QmMeta/{token_id}.json",
    "balanceOf": lambda owner: 3 if owner == OWNER else 0,
}

ERC1155_TABLE = {
    "supportsInterface": _interface(ERC1155_INTERFACE_ID),
    "uri": lambda token_id: "https://nft.example/{id}.json",
    "balanceOf": lambda owner, token_id: 2 if (owner, token_id) == (OWNER, 7) else 0,
}


def _service(table, metadata_handler=None) -> NFTService:
    client = SimpleNamespace(w3=SimpleNamespace(eth=_FakeEth(table)))
    transport = None
    if metadata_handler is not None:
        transport = httpx.MockTransport(metadata_handler)
    return NFTService(client, transport=transport)


def _serve(document, status=200):
    def handler(request: httpx.Request) -> httpx.Response:
        handler.requests.append(str(request.url))
        return httpx.Response(status, json=document)

    handler.requests = []
    return handler


# --- helpers ---------------------------------------------------------------


def test_token_ids_accept_decimal_hex_and_int():
    assert _parse_token_id("1") == 1
    assert _parse_token_id(1) == 1
    assert _parse_token_id("0x0a") == 10
    assert _parse_token_id(" 42 ") == 42
    assert _parse_token_id(str(2**256 - 1)) == 2**256 - 1
    for bad in ("", "abc", "-1", str(2**256), True):
        with pytest.raises(ValueError):
            _parse_token_id(bad)


def test_uris_substitute_erc1155_id_and_use_an_ipfs_gateway():
    assert _resolve_uri("https://x/{id}.json", 255) == (
        "https://x/" + "0" * 62 + "ff.json"
    )
    assert _resolve_uri("ipfs://QmA/1.json", 1) == "https://ipfs.io/ipfs/QmA/1.json"
    assert _resolve_uri("ipfs://ipfs/QmA", 1) == "https://ipfs.io/ipfs/QmA"
    assert _resolve_uri("https://x/1.json", 1) == "https://x/1.json"


def test_metadata_is_coerced_not_rejected():
    parsed = _parse_metadata(
        {
            "name": 7,
            "image": "ipfs://QmI",
            "attributes": {"Hat": "Cap"},
            "unknown": "ignored",
        }
    )

    assert parsed.name == "7"
    assert parsed.image == "https://ipfs.io/ipfs/QmI"
    assert parsed.attributes == [{"trait_type": "Hat", "value": "Cap"}]
    assert parsed.description is None

    assert _parse_metadata({"attributes": [1, {"a": 1}]}).attributes == [{"a": 1}]
    assert _parse_metadata({"attributes": None}).attributes == []


# --- collection ------------------------------------------------------------


async def test_erc721_collection_is_built_with_the_models_field_names():
    collection = await _service(ERC721_TABLE).get_nft_collection_info(CONTRACT)

    assert collection == NFTCollection(
        contract_address=CONTRACT,
        name="CeloPunks",
        symbol="CPUNK",
        token_standard="ERC721",
        total_supply="10000",
    )
    assert isinstance(collection.total_supply, str)


async def test_erc1155_collection_tolerates_missing_name_symbol_supply():
    collection = await _service(ERC1155_TABLE).get_nft_collection_info(CONTRACT)

    assert collection.token_standard == "ERC1155"
    assert (collection.name, collection.symbol, collection.total_supply) == (
        None,
        None,
        None,
    )


async def test_a_contract_without_erc165_is_treated_as_erc721():
    table = {**ERC721_TABLE}
    del table["supportsInterface"]

    collection = await _service(table).get_nft_collection_info(CONTRACT)

    assert collection.token_standard == "ERC721"


async def test_collection_rejects_an_invalid_address():
    with pytest.raises(ValueError, match="Invalid contract address"):
        await _service(ERC721_TABLE).get_nft_collection_info("0x123")


# --- token -----------------------------------------------------------------


async def test_erc721_token_carries_owner_uri_and_fetched_metadata():
    served = _serve(METADATA)
    token = await _service(ERC721_TABLE, served).get_nft_info(CONTRACT, "1")

    assert token == NFTToken(
        contract_address=CONTRACT,
        token_id="1",
        token_standard="ERC721",
        owner=OWNER,
        name="Punk #1",
        symbol="CPUNK",
        metadata={
            "name": "Punk #1",
            "description": "A punk",
            "image": "https://ipfs.io/ipfs/QmImage/1.png",
            "attributes": [{"trait_type": "Hat", "value": "Cap"}],
        },
        metadata_uri="https://ipfs.io/ipfs/QmMeta/1.json",
    )
    assert served.requests == ["https://ipfs.io/ipfs/QmMeta/1.json"]


async def test_dead_metadata_leaves_the_on_chain_fields_intact():
    token = await _service(ERC721_TABLE, _serve({}, status=504)).get_nft_info(
        CONTRACT, 1
    )

    assert token.owner == OWNER
    assert token.metadata_uri == "https://ipfs.io/ipfs/QmMeta/1.json"
    assert token.metadata is None
    assert token.name is None


async def test_metadata_that_is_not_an_object_is_dropped():
    token = await _service(ERC721_TABLE, _serve(["not", "an", "object"])).get_nft_info(
        CONTRACT, 1
    )

    assert token.metadata is None


async def test_on_chain_data_uri_metadata_is_decoded_locally():
    encoded = base64.b64encode(json.dumps({"name": "Inline"}).encode()).decode()
    table = {**ERC721_TABLE, "tokenURI": f"data:application/json;base64,{encoded}"}

    def no_network(request):
        raise AssertionError("data: URIs must not be fetched")

    token = await _service(table, no_network).get_nft_info(CONTRACT, 1)

    assert token.metadata.name == "Inline"
    assert token.name == "Inline"


async def test_erc1155_token_has_no_owner_and_fills_the_id_template():
    served = _serve({"name": "Badge"})
    token = await _service(ERC1155_TABLE, served).get_nft_info(CONTRACT, "7")

    assert token.token_standard == "ERC1155"
    assert token.owner is None
    assert token.symbol is None
    assert token.metadata_uri == "https://nft.example/" + "0" * 63 + "7.json"
    assert served.requests == [token.metadata_uri]
    assert token.name == "Badge"


async def test_a_nonexistent_erc721_token_is_an_error_not_an_empty_token():
    with pytest.raises(ValueError, match="Token 2 does not exist"):
        await _service(ERC721_TABLE, _serve(METADATA)).get_nft_info(CONTRACT, "2")


async def test_token_rejects_bad_inputs():
    service = _service(ERC721_TABLE)
    with pytest.raises(ValueError, match="Invalid contract address"):
        await service.get_nft_info("nope", "1")
    with pytest.raises(ValueError, match="Invalid token ID"):
        await service.get_nft_info(CONTRACT, "one")


# --- balance ---------------------------------------------------------------


async def test_erc721_balance_counts_the_owners_tokens():
    balance = await _service(ERC721_TABLE).get_nft_balance(CONTRACT, OWNER)

    assert balance == NFTBalance(
        contract_address=CONTRACT,
        owner_address=OWNER,
        token_standard="ERC721",
        token_id=None,
        balance="3",
        name="CeloPunks",
        symbol="CPUNK",
    )


async def test_erc721_balance_ignores_a_token_id_and_checksums_the_owner():
    balance = await _service(ERC721_TABLE).get_nft_balance(
        CONTRACT, OWNER.lower(), token_id="1"
    )

    assert balance.balance == "3"
    assert balance.token_id is None
    assert balance.owner_address == OWNER.lower()


async def test_erc1155_balance_is_for_one_token_id():
    balance = await _service(ERC1155_TABLE).get_nft_balance(CONTRACT, OWNER, "7")

    assert balance.token_standard == "ERC1155"
    assert balance.token_id == "7"
    assert balance.balance == "2"

    other = await _service(ERC1155_TABLE).get_nft_balance(CONTRACT, OTHER, 7)
    assert other.balance == "0"


async def test_erc1155_balance_requires_a_token_id():
    with pytest.raises(ValueError, match="token_id is required"):
        await _service(ERC1155_TABLE).get_nft_balance(CONTRACT, OWNER)


async def test_balance_rejects_an_invalid_owner():
    with pytest.raises(ValueError, match="Invalid owner address"):
        await _service(ERC721_TABLE).get_nft_balance(CONTRACT, "0xabc")


async def test_contract_addresses_are_checksummed_before_web3_sees_them():
    service = _service(ERC721_TABLE)
    await service.get_nft_balance(CONTRACT.lower(), OWNER)

    assert all(Web3.is_checksum_address(a) for a in service.client.w3.eth.addresses)


# --- server ----------------------------------------------------------------


@pytest.fixture
def nft_service(monkeypatch):
    service = _service(ERC721_TABLE, _serve(METADATA))
    monkeypatch.setattr(server, "nft_service", service)
    return service


async def test_nft_tools_are_registered_read_only_with_titles_and_schemas():
    tools = {t.name: t for t in await server.list_tools()}

    for name in ("get_nft_info", "get_nft_balance"):
        tool = tools[name]
        assert tool.title == server.TOOL_TITLES[name]
        assert tool.annotations.read_only_hint is True
        assert tool.output_schema["type"] == "object"
        assert name in server.TOOL_HANDLERS

    assert tools["get_nft_info"].input_schema["required"] == [
        "contract_address",
        "token_id",
    ]
    assert tools["get_nft_balance"].input_schema["required"] == [
        "contract_address",
        "address",
    ]
    assert server.OUTPUT_MODELS["get_nft_info"] is NFTToken
    assert server.OUTPUT_MODELS["get_nft_balance"] is NFTBalance


async def test_get_nft_info_result_matches_its_output_schema(nft_service):
    tools = {t.name: t for t in await server.list_tools()}

    result = await server.call_tool_result(
        "get_nft_info", {"contract_address": CONTRACT, "token_id": 1}
    )

    assert result.is_error is not True, result.content[0].text
    jsonschema.validate(result.structured_content, tools["get_nft_info"].output_schema)
    assert result.structured_content["owner"] == OWNER
    assert result.structured_content["metadata"]["name"] == "Punk #1"
    assert json.loads(result.content[0].text) == result.structured_content


async def test_get_nft_balance_through_a_real_client(nft_service):
    async with Client(server.server) as client:
        result = await client.call_tool(
            "get_nft_balance", {"contract_address": CONTRACT, "address": OWNER}
        )

    assert result.is_error is not True, result.content[0].text
    assert result.structured_content["balance"] == "3"
    assert result.structured_content["token_standard"] == "ERC721"


async def test_erc1155_balance_without_token_id_is_a_clear_tool_error(monkeypatch):
    monkeypatch.setattr(server, "nft_service", _service(ERC1155_TABLE))

    result = await server.call_tool_result(
        "get_nft_balance", {"contract_address": CONTRACT, "address": OWNER}
    )

    assert result.is_error is True
    assert "ERC-1155" in result.content[0].text
    assert "token_id is required" in result.content[0].text
