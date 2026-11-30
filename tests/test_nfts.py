"""The NFT tools build their models and reach the client.

NFTService used to construct NFTCollection, NFTToken and NFTBalance with
field names the models did not have (standard=, external_link=, an int
total_supply), so every call raised a ValidationError and the two NFT tools
were unregistered. Reported in #67. These tests drive the service through
fake contracts and a fake metadata server, then through the MCP server, so
the models are built the same way they are in production.

The metadata URI comes from whatever contract the caller names and the
server runs unauthenticated, so the second half pins the fetch limits: body
size, total time, redirect hops, and no private or loopback destinations.
"""

import asyncio
import base64
import json
from types import SimpleNamespace

import httpx
import jsonschema
import pytest
from mcp import Client
from web3 import Web3
from web3.exceptions import BadFunctionCallOutput, ContractLogicError

from celo_mcp import server
from celo_mcp.nfts import NFTBalance, NFTCollection, NFTService, NFTToken
from celo_mcp.nfts import service as nft_module
from celo_mcp.nfts.service import (
    ERC721_INTERFACE_ID,
    ERC1155_INTERFACE_ID,
    MAX_METADATA_BYTES,
    _parse_metadata,
    _parse_token_id,
    _resolve_uri,
)

CONTRACT = "0x9f46B8290A6D41B28dA037aDE0C3eBe24a5D1160"
OWNER = "0x29a6520A99656e5b17A34471D5d458eFD3696695"
OTHER = "0x0000000000000000000000000000000000000001"
GATEWAY = "https://ipfs.filebase.io/ipfs/"

METADATA = {
    "name": "Punk #1",
    "description": "A punk",
    "image": "ipfs://QmImage/1.png",
    "attributes": [{"trait_type": "Hat", "value": "Cap"}],
}


def _revert(message="execution reverted"):
    return ContractLogicError(message, data="0x08c379a0")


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
                return _FakeFunction(_revert(f"{name} not implemented"))
            value = self._table[name]
            if callable(value) and not isinstance(value, Exception):
                try:
                    value = value(*args)
                except Exception as e:  # the fake "reverts" on .call()
                    value = e
            return _FakeFunction(value)

        return build


class _FakeEth:
    def __init__(self, table, code=b"\x60\x80"):
        self._table = table
        self._code = code
        self.addresses = []

    def contract(self, address, abi):
        self.addresses.append(address)
        return SimpleNamespace(functions=_FakeFunctions(self._table))

    def get_code(self, address):
        self.addresses.append(address)
        return self._code


def _interface(supported: str | None, *, erc165: bool = True):
    """supportsInterface that says yes to one id, no to the rest."""

    def supports(interface_id: bytes) -> bool:
        if not erc165:
            raise _revert("no ERC-165")
        return "0x" + interface_id.hex() == supported

    return supports


ERC721_TABLE = {
    "supportsInterface": _interface(ERC721_INTERFACE_ID),
    "name": "CeloPunks",
    "symbol": "CPUNK",
    "totalSupply": 10_000,
    "ownerOf": lambda token_id: OWNER
    if token_id == 1
    else _revert("execution reverted: ERC721: invalid token ID"),
    "tokenURI": lambda token_id: f"ipfs://QmMeta/{token_id}.json",
    "balanceOf": lambda owner: 3 if owner == OWNER else 0,
}

ERC1155_TABLE = {
    "supportsInterface": _interface(ERC1155_INTERFACE_ID),
    "uri": lambda token_id: "https://nft.example/{id}.json",
    "balanceOf": lambda owner, token_id: 2 if (owner, token_id) == (OWNER, 7) else 0,
}

ERC20_TABLE = {
    "supportsInterface": _interface(None, erc165=False),
    "name": "Mento Dollar",
    "symbol": "USDm",
    "decimals": 18,
    "totalSupply": 10**25,
    "balanceOf": lambda owner: 5 * 10**18,
}

PUBLIC_IP = "93.184.216.34"


async def _public_resolver(host: str) -> list[str]:
    return [PUBLIC_IP]


def _service(
    table, metadata_handler=None, *, code=b"\x60\x80", resolver=None, gateway=None
) -> NFTService:
    client = SimpleNamespace(
        network="mainnet", w3=SimpleNamespace(eth=_FakeEth(table, code=code))
    )
    transport = None
    if metadata_handler is not None:
        transport = httpx.MockTransport(metadata_handler)
    return NFTService(
        client,
        transport=transport,
        resolver=resolver or _public_resolver,
        ipfs_gateway=gateway or GATEWAY,
    )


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
    assert _parse_token_id("0XFF") == 255
    assert _parse_token_id(" 42 ") == 42
    assert _parse_token_id(str(2**256 - 1)) == 2**256 - 1


@pytest.mark.parametrize(
    "bad", ["", "abc", "-1", "+1", "1_0", "0x", "1.0", "1e3", str(2**256), True]
)
def test_token_ids_reject_anything_int_would_quietly_accept(bad):
    with pytest.raises(ValueError):
        _parse_token_id(bad)


def test_uris_substitute_erc1155_id_and_use_the_gateway():
    assert _resolve_uri("https://x/{id}.json", 255) == (
        "https://x/" + "0" * 62 + "ff.json"
    )
    assert (
        _resolve_uri("ipfs://QmA/1.json", 1)
        == "https://ipfs.filebase.io/ipfs/QmA/1.json"
    )
    assert _resolve_uri("ipfs://ipfs/QmA", 1) == "https://ipfs.filebase.io/ipfs/QmA"
    assert _resolve_uri("https://x/1.json", 1) == "https://x/1.json"
    assert (
        _resolve_uri("ipfs://QmA", 1, "https://gw.example/ipfs")
        == "https://gw.example/ipfs/QmA"
    )


def test_metadata_is_coerced_not_rejected():
    parsed = _parse_metadata(
        {
            "name": 7,
            "image": "ipfs://QmI/{id}.png",
            "attributes": {"Hat": "Cap"},
            "unknown": "ignored",
        },
        token_id=1,
        gateway="https://gw.example/",
    )

    assert parsed.name == "7"
    assert parsed.image == "https://gw.example/QmI/" + "0" * 63 + "1.png"
    assert parsed.attributes == [{"trait_type": "Hat", "value": "Cap"}]
    assert parsed.description is None

    assert _parse_metadata({"attributes": [1, {"a": 1}]}).attributes == [{"a": 1}]
    assert _parse_metadata({"attributes": None}).attributes == []


def test_the_ipfs_gateway_comes_from_settings(monkeypatch):
    monkeypatch.setenv("CELO_MCP_IPFS_GATEWAY", "https://gw.example/ipfs/")
    client = SimpleNamespace(network="mainnet", w3=SimpleNamespace(eth=_FakeEth({})))

    assert NFTService(client).ipfs_gateway == "https://gw.example/ipfs/"

    monkeypatch.delenv("CELO_MCP_IPFS_GATEWAY")
    assert NFTService(client).ipfs_gateway == nft_module.DEFAULT_IPFS_GATEWAY


# --- collection and standard detection -------------------------------------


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
    table = {**ERC721_TABLE, "supportsInterface": _interface(None, erc165=False)}

    collection = await _service(table).get_nft_collection_info(CONTRACT)

    assert collection.token_standard == "ERC721"


async def test_an_address_with_no_code_is_an_error():
    with pytest.raises(ValueError, match="No contract at"):
        await _service(ERC721_TABLE, code=b"").get_nft_collection_info(CONTRACT)


async def test_a_contract_denying_both_interfaces_is_an_error():
    table = {**ERC721_TABLE, "supportsInterface": _interface(None)}

    with pytest.raises(ValueError, match="neither ERC-721 nor ERC-1155"):
        await _service(table).get_nft_collection_info(CONTRACT)


async def test_an_erc20_is_refused_and_pointed_at_the_token_tools():
    with pytest.raises(ValueError, match="looks like an ERC-20") as info:
        await _service(ERC20_TABLE).get_nft_balance(CONTRACT, OWNER)

    assert "get_token_balance" in str(info.value)


async def test_an_rpc_failure_propagates_instead_of_becoming_a_guess():
    table = {**ERC721_TABLE, "supportsInterface": ConnectionError("rpc down")}

    with pytest.raises(ConnectionError, match="rpc down"):
        await _service(table).get_nft_collection_info(CONTRACT)


async def test_an_rpc_failure_on_owner_of_is_not_a_missing_token():
    table = {**ERC721_TABLE, "ownerOf": httpx.ConnectError("rpc down")}

    with pytest.raises(httpx.ConnectError):
        await _service(table, _serve(METADATA)).get_nft_info(CONTRACT, 1)


async def test_only_reverts_and_bad_outputs_are_optional():
    table = {**ERC721_TABLE, "name": BadFunctionCallOutput("empty return")}

    collection = await _service(table).get_nft_collection_info(CONTRACT)

    assert collection.name is None
    assert collection.symbol == "CPUNK"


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
            "image": "https://ipfs.filebase.io/ipfs/QmImage/1.png",
            "attributes": [{"trait_type": "Hat", "value": "Cap"}],
        },
        metadata_uri="https://ipfs.filebase.io/ipfs/QmMeta/1.json",
        metadata_error=None,
    )
    assert served.requests == ["https://ipfs.filebase.io/ipfs/QmMeta/1.json"]
    assert not hasattr(token, "balance")


async def test_dead_metadata_leaves_the_on_chain_fields_intact():
    token = await _service(ERC721_TABLE, _serve({}, status=504)).get_nft_info(
        CONTRACT, 1
    )

    assert token.owner == OWNER
    assert token.metadata_uri == "https://ipfs.filebase.io/ipfs/QmMeta/1.json"
    assert token.metadata is None
    assert token.metadata_error == "HTTP 504"
    assert token.name is None


async def test_metadata_that_is_not_an_object_is_dropped():
    token = await _service(ERC721_TABLE, _serve(["not", "an", "object"])).get_nft_info(
        CONTRACT, 1
    )

    assert token.metadata is None
    assert token.metadata_error == "metadata document is not a JSON object"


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


async def test_a_nonexistent_erc721_token_is_an_error_without_revert_bytes():
    with pytest.raises(ValueError) as info:
        await _service(ERC721_TABLE, _serve(METADATA)).get_nft_info(CONTRACT, "2")

    message = str(info.value)
    assert message.startswith(f"Token 2 does not exist on {CONTRACT}")
    assert "ERC721: invalid token ID" in message
    assert "0x08c379a0" not in message


async def test_token_rejects_bad_inputs():
    service = _service(ERC721_TABLE)
    with pytest.raises(ValueError, match="Invalid contract address"):
        await service.get_nft_info("nope", "1")
    with pytest.raises(ValueError, match="Invalid token ID"):
        await service.get_nft_info(CONTRACT, "one")


# --- metadata fetch limits -------------------------------------------------


async def test_an_oversized_body_is_cut_off_and_reported():
    big = b'{"name": "' + b"x" * MAX_METADATA_BYTES + b'"}'

    def handler(request):
        # No Content-Length, so the streaming byte count has to catch it.
        return httpx.Response(200, stream=httpx.ByteStream(big))

    token = await _service(ERC721_TABLE, handler).get_nft_info(CONTRACT, 1)

    assert token.metadata is None
    assert token.metadata_error == (
        f"metadata document is larger than {MAX_METADATA_BYTES} bytes"
    )
    assert token.owner == OWNER


async def test_a_declared_oversized_body_is_refused_before_reading():
    def handler(request):
        return httpx.Response(
            200,
            headers={"content-length": str(MAX_METADATA_BYTES + 1)},
            stream=httpx.ByteStream(b"{}"),
        )

    token = await _service(ERC721_TABLE, handler).get_nft_info(CONTRACT, 1)

    assert token.metadata is None
    assert "larger than" in token.metadata_error


async def test_a_non_numeric_content_length_is_treated_as_oversized():
    def handler(request):
        return httpx.Response(
            200,
            headers={"content-length": "lots"},
            stream=httpx.ByteStream(b"{}"),
        )

    token = await _service(ERC721_TABLE, handler).get_nft_info(CONTRACT, 1)

    assert token.metadata is None
    assert "larger than" in token.metadata_error


def test_public_addresses_still_pass_the_global_check():
    assert nft_module._is_public_ip(PUBLIC_IP)
    assert nft_module._is_public_ip("2606:4700::1111")
    assert not nft_module._is_public_ip("100.64.0.1")
    assert not nft_module._is_public_ip("::ffff:10.0.0.1")
    assert not nft_module._is_public_ip("not-an-ip")


@pytest.mark.parametrize(
    "uri",
    [
        "http://10.0.0.5/meta.json",
        "http://127.0.0.1:8545/",
        "http://169.254.169.254/latest/meta-data/",
        "http://100.64.0.1/x",
        "http://0.0.0.0/x",
        "http://[::1]/meta.json",
        "http://[::ffff:192.168.1.1]/meta.json",
        "http://localhost/meta.json",
        "http://user:pw@nft.example/meta.json",
        "ftp://nft.example/meta.json",
    ],
)
async def test_private_loopback_and_credentialed_urls_are_never_fetched(uri):
    def handler(request):
        raise AssertionError(f"fetched {request.url}")

    table = {**ERC721_TABLE, "tokenURI": uri}
    token = await _service(table, handler).get_nft_info(CONTRACT, 1)

    assert token.metadata is None
    assert token.metadata_error
    assert token.metadata_uri == uri


async def test_a_hostname_resolving_to_a_private_address_is_never_fetched():
    def handler(request):
        raise AssertionError(f"fetched {request.url}")

    async def internal(host):
        return [PUBLIC_IP, "10.1.2.3"]

    table = {**ERC721_TABLE, "tokenURI": "https://metadata.internal/1.json"}
    token = await _service(table, handler, resolver=internal).get_nft_info(CONTRACT, 1)

    assert token.metadata is None
    assert "private, loopback or reserved" in token.metadata_error


async def test_redirects_are_followed_three_times_and_each_hop_is_checked():
    def handler(request):
        handler.requests.append(str(request.url))
        path = request.url.path
        if path == "/1.json":
            return httpx.Response(302, headers={"location": "/2.json"})
        if path == "/2.json":
            return httpx.Response(302, headers={"location": "http://10.0.0.1/x"})
        raise AssertionError(f"fetched {request.url}")

    handler.requests = []
    table = {**ERC721_TABLE, "tokenURI": "https://nft.example/1.json"}
    token = await _service(table, handler).get_nft_info(CONTRACT, 1)

    assert token.metadata is None
    assert "private, loopback or reserved" in token.metadata_error
    assert handler.requests == [
        "https://nft.example/1.json",
        "https://nft.example/2.json",
    ]


async def test_too_many_redirects_stop():
    def handler(request):
        n = int(request.url.path.strip("/") or 0)
        handler.count += 1
        return httpx.Response(302, headers={"location": f"/{n + 1}"})

    handler.count = 0
    table = {**ERC721_TABLE, "tokenURI": "https://nft.example/0"}
    token = await _service(table, handler).get_nft_info(CONTRACT, 1)

    assert token.metadata_error == "more than 3 redirects"
    assert handler.count == 4


async def test_the_fetch_has_a_total_deadline(monkeypatch):
    monkeypatch.setattr(nft_module, "METADATA_TIMEOUT_SECONDS", 0.05)

    async def slow(request):
        await asyncio.sleep(1)
        return httpx.Response(200, json=METADATA)

    token = await _service(ERC721_TABLE, slow).get_nft_info(CONTRACT, 1)

    assert token.metadata is None
    assert token.metadata_error == "timed out after 0.05s"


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


async def test_erc721_balance_ignores_a_token_id_and_echoes_checksums():
    balance = await _service(ERC721_TABLE).get_nft_balance(
        CONTRACT.lower(), OWNER.lower(), token_id="1"
    )

    assert balance.balance == "3"
    assert balance.token_id is None
    assert balance.owner_address == OWNER
    assert balance.contract_address == CONTRACT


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
    assert "balance" not in tools["get_nft_info"].output_schema["properties"]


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


async def test_an_erc20_address_is_a_tool_error_not_a_balance(monkeypatch):
    monkeypatch.setattr(server, "nft_service", _service(ERC20_TABLE))

    result = await server.call_tool_result(
        "get_nft_balance", {"contract_address": CONTRACT, "address": OWNER}
    )

    assert result.is_error is True
    assert "looks like an ERC-20" in result.content[0].text
