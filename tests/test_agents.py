"""ERC-8004 reads: identity and reputation of an agent, offline.

The registries are faked at w3.eth.contract: the service's calls are recorded
and answered from a script, so no node is consulted and no ABI is encoded.
Registration files are served from an httpx.MockTransport and hostnames are
resolved by an injected table, so nothing here touches the network. Issue #69.
"""

import asyncio
import json
from types import SimpleNamespace

import httpx
import jsonschema
import pytest
from web3.exceptions import ContractLogicError

from celo_mcp import server
from celo_mcp.agents import AgentService
from celo_mcp.agents import service as agent_service_module
from celo_mcp.agents.service import REGISTRATION_MAX_BYTES
from celo_mcp.config.contracts import CELO_SEPOLIA_ADDRESSES, MAINNET_ADDRESSES

OWNER = "0x6446aD9821021Eeb9f85B8a18B0153d58166d161"
WALLET = "0x98F7E3Fc142CE7736956cd79d3F6b164C631A3D9"
ZERO = "0x0000000000000000000000000000000000000000"
CLIENT_A = "0xf9946775891a24462cD4ec885d0D4E2675C84355"
CLIENT_B = "0x668aDd9213985E7Fd613Aec87767C892f4b9dF1c"
REGISTRATION = {"type": "https://eips.ethereum.org/EIPS/eip-8004", "name": "fx"}

NOT_FOUND = ContractLogicError("execution reverted", data="0x7e273289")


class _Call:
    def __init__(self, result):
        self._result = result

    def call(self):
        if isinstance(self._result, Exception):
            raise self._result
        return self._result


class _Functions:
    """functions.<name>(*args) -> something with .call(); records every call."""

    def __init__(self, responses, log):
        self._responses = responses
        self._log = log

    def __getattr__(self, name):
        if name not in self._responses:
            raise AttributeError(name)

        def bound(*args):
            self._log.append((name, args))
            result = self._responses[name]
            return _Call(result(*args) if callable(result) else result)

        return bound


class _FakeEth:
    """eth.contract(address=..., abi=...) returns the fake for that address."""

    def __init__(self, registries):
        self.registries = registries
        self.calls: list[tuple[str, str, tuple]] = []
        self.requested: list[tuple[str, int]] = []

    def contract(self, address, abi):
        self.requested.append((address, len(abi)))
        log = []
        contract = SimpleNamespace(
            address=address,
            functions=_Functions(self.registries[address], log),
        )
        self.calls.append((address, log))
        return contract

    def calls_to(self, address):
        return [call for addr, log in self.calls if addr == address for call in log]


# Hostname -> addresses, standing in for DNS. example.org is public; the
# others resolve to ranges a public fetch must never reach.
HOSTS = {
    "example.org": ["93.184.216.34"],
    "gw.example": ["93.184.216.35"],
    "intranet.example": ["10.0.0.5"],
    "half-private.example": ["93.184.216.34", "192.168.1.9"],
    "metadata.example": ["169.254.169.254"],
    "mapped.example": ["::ffff:10.1.2.3"],
}
GATEWAY = "https://gw.example/ipfs/"


def _resolve(host):
    try:
        return HOSTS[host]
    except KeyError:
        raise OSError(f"unknown host {host}") from None


def _service(network, registries, handler=None, ipfs_gateway=GATEWAY):
    eth = _FakeEth(registries)
    client = SimpleNamespace(
        network=network,
        use_testnet=network != "mainnet",
        w3=SimpleNamespace(eth=eth),
    )
    transport = httpx.MockTransport(handler) if handler else None
    service = AgentService(
        client, transport=transport, ipfs_gateway=ipfs_gateway, resolver=_resolve
    )
    return service, eth


def _identity_registry(uri, owner=OWNER, wallet=WALLET):
    return {"ownerOf": owner, "tokenURI": uri, "getAgentWallet": wallet}


def _serve_registration(body=None, status=200, content=None):
    def handler(request):
        handler.requests.append(str(request.url))
        if content is not None:
            return httpx.Response(status, content=content)
        return httpx.Response(status, json=body if body is not None else REGISTRATION)

    handler.requests = []
    return handler


MAINNET_IDENTITY = MAINNET_ADDRESSES["IdentityRegistry8004"]
MAINNET_REPUTATION = MAINNET_ADDRESSES["ReputationRegistry8004"]
SEPOLIA_IDENTITY = CELO_SEPOLIA_ADDRESSES["IdentityRegistry8004"]
SEPOLIA_REPUTATION = CELO_SEPOLIA_ADDRESSES["ReputationRegistry8004"]


# --- identity ---------------------------------------------------------------


async def test_identity_reads_the_mainnet_registry_and_fetches_https_registration():
    handler = _serve_registration()
    service, eth = _service(
        "mainnet",
        {MAINNET_IDENTITY: _identity_registry("https://example.org/agent.json")},
        handler,
    )

    result = await service.get_agent_identity(7)

    assert [a for a, _ in eth.requested] == [MAINNET_IDENTITY]
    assert eth.calls_to(MAINNET_IDENTITY) == [
        ("ownerOf", (7,)),
        ("tokenURI", (7,)),
        ("getAgentWallet", (7,)),
    ]
    assert result.agent_id == "7"
    assert result.network == "mainnet"
    assert result.registry_address == MAINNET_IDENTITY
    assert result.owner == OWNER
    assert result.agent_wallet == WALLET
    assert result.agent_uri == "https://example.org/agent.json"
    assert result.registration == REGISTRATION
    assert result.registration_error is None
    assert handler.requests == ["https://example.org/agent.json"]


async def test_identity_follows_the_network_to_the_sepolia_registry():
    service, eth = _service(
        "celo-sepolia",
        {SEPOLIA_IDENTITY: _identity_registry("", wallet=ZERO)},
    )

    result = await service.get_agent_identity(1)

    assert [a for a, _ in eth.requested] == [SEPOLIA_IDENTITY]
    assert result.network == "celo-sepolia"
    assert result.registry_address == SEPOLIA_IDENTITY
    assert result.agent_wallet is None
    assert result.agent_uri is None
    assert result.registration is None
    assert result.registration_error is None


async def test_ipfs_uris_are_fetched_through_the_configured_gateway():
    handler = _serve_registration()
    service, _ = _service(
        "mainnet",
        {MAINNET_IDENTITY: _identity_registry("ipfs://bafyexample/agent.json")},
        handler,
        ipfs_gateway="https://my-node.example:8080/ipfs",
    )

    result = await service.get_agent_identity(1)

    assert handler.requests == [
        "https://my-node.example:8080/ipfs/bafyexample/agent.json"
    ]
    assert result.registration == REGISTRATION


def test_the_gateway_comes_from_the_settings_by_default(monkeypatch):
    monkeypatch.delenv("CELO_MCP_IPFS_GATEWAY", raising=False)
    client = SimpleNamespace(network="mainnet", w3=None)

    default = AgentService(client).ipfs_gateway
    assert default.startswith("https://") and default.endswith("/ipfs/")

    monkeypatch.setenv("CELO_MCP_IPFS_GATEWAY", "https://pin.example/ipfs/")
    assert AgentService(client).ipfs_gateway == "https://pin.example/ipfs/"


@pytest.mark.parametrize(
    "uri",
    [
        "ipfs://bafy/../../admin",
        "ipfs://bafy?x=1",
        "ipfs://bafy#frag",
        "ipfs://user@bafy",
        "ipfs://",
    ],
)
async def test_ipfs_paths_are_restricted_to_plain_segments(uri):
    handler = _serve_registration()
    service, _ = _service(
        "mainnet", {MAINNET_IDENTITY: _identity_registry(uri)}, handler
    )

    result = await service.get_agent_identity(1)

    assert handler.requests == []
    assert result.registration is None
    assert "ipfs:// URI is not a CID" in result.registration_error


async def test_other_uri_schemes_are_not_fetched():
    handler = _serve_registration()
    uri = "data:application/json;base64,e30="
    service, _ = _service(
        "mainnet", {MAINNET_IDENTITY: _identity_registry(uri)}, handler
    )

    result = await service.get_agent_identity(1)

    assert handler.requests == []
    assert result.agent_uri == uri
    assert result.registration is None
    assert "https://" in result.registration_error
    assert "ipfs://" in result.registration_error


@pytest.mark.parametrize(
    ("handler", "expected"),
    [
        (_serve_registration(status=404), "HTTP 404"),
        (_serve_registration(content=b"not json"), "not valid JSON"),
        (_serve_registration(body=[1, 2]), "not a JSON object"),
        (
            _serve_registration(content=b"x" * (REGISTRATION_MAX_BYTES + 1)),
            "exceeds 256 KiB",
        ),
    ],
)
async def test_a_bad_registration_file_leaves_registration_null(handler, expected):
    service, _ = _service(
        "mainnet",
        {MAINNET_IDENTITY: _identity_registry("https://example.org/agent.json")},
        handler,
    )

    result = await service.get_agent_identity(1)

    assert result.owner == OWNER
    assert result.registration is None
    assert expected in result.registration_error


@pytest.mark.parametrize(
    "uri",
    [
        "https://[::1/x",
        "https://",
        "https:///agent.json",
        "https://exa mple.org/agent.json",
        "https://example.org:99999/agent.json",
        # These pass urlsplit and resolve; httpx itself raises InvalidURL.
        "https://example.org/agent\x00.json",
        "https://example.org/agent\x7f.json",
        "https:// example.org/x",
    ],
)
async def test_a_malformed_url_leaves_registration_null(uri):
    handler = _serve_registration()
    service, _ = _service(
        "mainnet", {MAINNET_IDENTITY: _identity_registry(uri)}, handler
    )

    result = await service.get_agent_identity(1)

    assert result.owner == OWNER
    assert result.agent_uri == uri
    assert result.registration is None
    assert result.registration_error
    assert handler.requests == []


# --- SSRF -------------------------------------------------------------------


@pytest.mark.parametrize("status", [301, 302, 307, 308])
async def test_redirects_are_not_followed(status):
    def handler(request):
        handler.requests.append(str(request.url))
        return httpx.Response(
            status, headers={"Location": "http://169.254.169.254/latest/meta-data"}
        )

    handler.requests = []
    service, _ = _service(
        "mainnet",
        {MAINNET_IDENTITY: _identity_registry("https://example.org/agent.json")},
        handler,
    )

    result = await service.get_agent_identity(1)

    assert handler.requests == ["https://example.org/agent.json"]
    assert result.registration is None
    assert f"redirects (HTTP {status})" in result.registration_error


@pytest.mark.parametrize(
    "uri",
    [
        "https://intranet.example/agent.json",
        "https://half-private.example/agent.json",
        "https://metadata.example/agent.json",
        "https://mapped.example/agent.json",
        "https://10.0.0.1/agent.json",
        "https://127.0.0.1/agent.json",
        "https://[::1]/agent.json",
        "https://[fe80::1]/agent.json",
        "https://[::ffff:192.168.0.1]/agent.json",
        "https://0.0.0.0/agent.json",
        "https://localhost/agent.json",
        "https://api.localhost/agent.json",
        "https://LOCALHOST/agent.json",
    ],
)
async def test_private_and_local_hosts_are_never_fetched(uri):
    handler = _serve_registration()
    service, _ = _service(
        "mainnet", {MAINNET_IDENTITY: _identity_registry(uri)}, handler
    )

    result = await service.get_agent_identity(1)

    assert handler.requests == []
    assert result.registration is None
    assert "private or local address" in result.registration_error


async def test_userinfo_in_the_url_is_refused():
    handler = _serve_registration()
    uri = "https://example.org@intranet.example/agent.json"
    service, _ = _service(
        "mainnet", {MAINNET_IDENTITY: _identity_registry(uri)}, handler
    )

    result = await service.get_agent_identity(1)

    assert handler.requests == []
    assert result.registration is None
    assert "userinfo" in result.registration_error


async def test_an_unresolvable_host_leaves_registration_null():
    handler = _serve_registration()
    service, _ = _service(
        "mainnet",
        {MAINNET_IDENTITY: _identity_registry("https://nowhere.example/x")},
        handler,
    )

    result = await service.get_agent_identity(1)

    assert handler.requests == []
    assert result.registration is None
    assert "cannot resolve nowhere.example" in result.registration_error


async def test_the_fetch_has_a_total_deadline(monkeypatch):
    # A slow-drip server: each chunk arrives inside httpx's per-operation
    # timeout, but the whole body would take far longer than the deadline.
    monkeypatch.setattr(agent_service_module, "REGISTRATION_TIMEOUT_SECONDS", 0.2)

    async def drip():
        for _ in range(100):
            await asyncio.sleep(0.05)
            yield b"x"

    async def handler(request):
        return httpx.Response(200, content=drip())

    service, _ = _service(
        "mainnet",
        {MAINNET_IDENTITY: _identity_registry("https://example.org/agent.json")},
        handler,
    )

    start = asyncio.get_running_loop().time()
    result = await service.get_agent_identity(1)
    elapsed = asyncio.get_running_loop().time() - start

    assert result.owner == OWNER
    assert result.registration is None
    assert "timed out after 0.2 s" in result.registration_error
    assert elapsed < 2


async def test_a_registration_timeout_leaves_registration_null():
    def handler(request):
        raise httpx.ReadTimeout("timed out", request=request)

    service, _ = _service(
        "mainnet",
        {MAINNET_IDENTITY: _identity_registry("https://example.org/agent.json")},
        handler,
    )

    result = await service.get_agent_identity(1)

    assert result.registration is None
    assert "Could not fetch registration" in result.registration_error


async def test_an_unregistered_agent_is_reported_as_not_found():
    service, _ = _service(
        "mainnet", {MAINNET_IDENTITY: _identity_registry("", owner=NOT_FOUND)}
    )

    with pytest.raises(ValueError, match="Agent not found.*42.*mainnet"):
        await service.get_agent_identity(42)


# --- reputation -------------------------------------------------------------


def _reputation_registry(clients, summary=None, feedback=None):
    return {
        "getClients": clients,
        "getSummary": summary
        if summary is not None
        else AssertionError("getSummary must not be called without clients"),
        "readAllFeedback": feedback
        if feedback is not None
        else AssertionError("readAllFeedback must not be called without clients"),
    }


async def test_reputation_with_no_clients_is_an_empty_summary():
    service, eth = _service(
        "mainnet",
        {
            MAINNET_IDENTITY: _identity_registry(""),
            MAINNET_REPUTATION: _reputation_registry([]),
        },
    )

    result = await service.get_agent_reputation(5)

    assert [n for n, _ in eth.calls_to(MAINNET_REPUTATION)] == ["getClients"]
    assert result.agent_id == "5"
    assert result.registry_address == MAINNET_REPUTATION
    assert result.clients == []
    assert result.feedback_count == 0
    assert result.summary_value is None
    assert result.summary_value_decimals is None
    assert result.summary_value_formatted is None
    assert result.feedback == []


async def test_reputation_summarises_and_lists_feedback():
    big = 2**60
    feedback = (
        [CLIENT_A, CLIENT_A, CLIENT_B],
        [1, 2, 1],
        [85, -45, big],
        [0, 1, 0],
        ["fx-trade", "agentguard", ""],
        ["buy", "trust-v2", ""],
        [False, False, False],
    )
    service, eth = _service(
        "mainnet",
        {
            MAINNET_IDENTITY: _identity_registry(""),
            MAINNET_REPUTATION: _reputation_registry(
                [CLIENT_A, CLIENT_B], summary=(3, 5167, 2), feedback=feedback
            ),
        },
    )

    result = await service.get_agent_reputation(1, tag1="fx-trade", tag2="buy")

    assert eth.calls_to(MAINNET_REPUTATION) == [
        ("getClients", (1,)),
        ("getSummary", (1, [CLIENT_A, CLIENT_B], "fx-trade", "buy")),
        ("readAllFeedback", (1, [CLIENT_A, CLIENT_B], "fx-trade", "buy", False)),
    ]
    assert result.tag1 == "fx-trade"
    assert result.tag2 == "buy"
    assert result.clients == [CLIENT_A, CLIENT_B]
    assert result.feedback_count == 3
    assert result.summary_value == 5167
    assert result.summary_value_decimals == 2
    assert result.summary_value_formatted == "51.67"

    assert [e.client for e in result.feedback] == [CLIENT_A, CLIENT_A, CLIENT_B]
    assert [e.feedback_index for e in result.feedback] == [1, 2, 1]
    assert [e.value for e in result.feedback] == [85, -45, str(big)]
    assert [e.value_formatted for e in result.feedback] == ["85", "-4.5", str(big)]
    assert [e.tag1 for e in result.feedback] == ["fx-trade", "agentguard", ""]
    assert [e.tag2 for e in result.feedback] == ["buy", "trust-v2", ""]
    assert all(e.revoked is False for e in result.feedback)


async def test_reputation_follows_the_network_and_rejects_unknown_agents():
    service, eth = _service(
        "celo-sepolia",
        {
            SEPOLIA_IDENTITY: _identity_registry("", owner=NOT_FOUND),
            SEPOLIA_REPUTATION: _reputation_registry([CLIENT_A]),
        },
    )

    with pytest.raises(ValueError, match="Agent not found"):
        await service.get_agent_reputation(9)

    assert {a for a, _ in eth.requested} == {SEPOLIA_IDENTITY, SEPOLIA_REPUTATION}
    assert eth.calls_to(SEPOLIA_REPUTATION) == []


# --- through the server -----------------------------------------------------


@pytest.fixture
def mainnet_services(monkeypatch):
    handler = _serve_registration()
    service, _ = _service(
        "mainnet",
        {
            MAINNET_IDENTITY: _identity_registry("https://example.org/agent.json"),
            MAINNET_REPUTATION: _reputation_registry(
                [CLIENT_A],
                summary=(1, 51, 0),
                feedback=([CLIENT_A], [1], [51], [0], ["a"], ["b"], [False]),
            ),
        },
        handler,
    )
    monkeypatch.setattr(server, "agent_service", service)
    return service


@pytest.mark.parametrize(
    ("tool", "arguments"),
    [
        ("get_agent_identity", {"agent_id": 1}),
        ("get_agent_reputation", {"agent_id": 1}),
        ("get_agent_reputation", {"agent_id": "1", "tag1": "a"}),
    ],
)
async def test_structured_content_matches_the_output_schema(
    mainnet_services, tool, arguments
):
    schema = {t.name: t for t in await server.list_tools()}[tool].output_schema

    result = await server.call_tool_result(tool, arguments)

    assert result.is_error is not True, result.content[0].text
    jsonschema.validate(result.structured_content, schema)
    assert json.loads(result.content[0].text) == result.structured_content


async def test_an_unknown_agent_is_an_is_error_result(monkeypatch):
    service, _ = _service(
        "mainnet", {MAINNET_IDENTITY: _identity_registry("", owner=NOT_FOUND)}
    )
    monkeypatch.setattr(server, "agent_service", service)

    result = await server.call_tool_result("get_agent_identity", {"agent_id": 404})

    assert result.is_error is True
    assert result.content[0].text.startswith("Error: Agent not found")
    assert result.structured_content is None


@pytest.mark.parametrize(
    "bad", [-1, "abc", True, 1.5, None, "1_0", " 1 ", "+1", "-1", "0x10", "１"]
)
async def test_a_malformed_agent_id_is_rejected_before_any_call(monkeypatch, bad):
    service, eth = _service("mainnet", {})
    monkeypatch.setattr(server, "agent_service", service)

    result = await server.call_tool_result("get_agent_identity", {"agent_id": bad})

    assert result.is_error is True
    assert "agent_id must be a non-negative integer" in result.content[0].text
    assert eth.requested == []


@pytest.mark.parametrize("bad", [2**256, str(2**256), 2**300])
async def test_an_agent_id_at_or_above_uint256_is_rejected_cleanly(monkeypatch, bad):
    service, eth = _service("mainnet", {})
    monkeypatch.setattr(server, "agent_service", service)

    result = await server.call_tool_result("get_agent_identity", {"agent_id": bad})

    assert result.is_error is True
    assert result.content[0].text == "Error: agent_id must be below 2**256"
    assert eth.requested == []


async def test_a_digit_string_agent_id_reads_that_agent(mainnet_services):
    result = await server.call_tool_result("get_agent_identity", {"agent_id": "10"})

    assert result.is_error is not True
    assert result.structured_content["agent_id"] == "10"


@pytest.mark.parametrize("tag", ["tag1", "tag2"])
@pytest.mark.parametrize("bad", [1, ["a"], {"a": 1}, True])
async def test_non_string_tags_are_rejected_before_any_call(monkeypatch, tag, bad):
    service, eth = _service("mainnet", {})
    monkeypatch.setattr(server, "agent_service", service)

    result = await server.call_tool_result(
        "get_agent_reputation", {"agent_id": 1, tag: bad}
    )

    assert result.is_error is True
    assert result.content[0].text == f"Error: {tag} must be a string"
    assert eth.requested == []


async def test_both_tools_are_listed_as_read_only():
    tools = {t.name: t for t in await server.list_tools()}

    for name in ("get_agent_identity", "get_agent_reputation"):
        assert tools[name].annotations.read_only_hint is True
        assert tools[name].title
        assert tools[name].output_schema is not None
