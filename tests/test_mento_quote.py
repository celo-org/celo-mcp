"""get_mento_quote: read-only swap quotes from the Mento Broker, offline.

The chain is a fake ``w3.eth.contract`` keyed by address: a Registry that
names the Broker, a Broker with one exchange provider and getAmountOut, a
provider with a fixed exchange list, and ERC-20s for decimals()/symbol().
Nothing here opens a socket.
"""

from types import SimpleNamespace

import pytest
from mcp import Client
from web3.exceptions import ContractLogicError

from celo_mcp import server
from celo_mcp.mento import MentoQuote, MentoService
from celo_mcp.mento.service import (
    NO_DIRECT_PAIR,
    REGISTRY_ADDRESS,
    _format_units,
    parse_amount,
)
from celo_mcp.tokens.service import STABLE_TOKENS

BROKER = "0x777A8255cA72412f0d706dc03C9D1987306B4CaD"
PROVIDER = "0x22d9db95E6Ae61c104A7B6F6C78D7993B94ec901"
CELO = STABLE_TOKENS["CELO"]["address"]
USDM = STABLE_TOKENS["USDm"]["address"]
USDT = STABLE_TOKENS["USDT"]["address"]
BRLM = STABLE_TOKENS["BRLm"]["address"]
USDM_SEPOLIA = "0xdE9e4C3ce781b4bA68120d6261cbad65ce0aB00b"
# A token no map knows, so symbol and decimals must come from the chain.
UNLISTED = "0x1111111111111111111111111111111111111111"

USDM_CELO_ID = bytes.fromhex("ab" * 32)
USDT_CELO_ID = bytes.fromhex("cd" * 32)
UNLISTED_USDM_ID = bytes.fromhex("ef" * 32)

ONE = 10**18
# 1 USDm buys 4 CELO; 1 USDT (6 decimals) buys 4 CELO; 1 UNLISTED buys 2 USDm.
RATES = {
    (USDM_CELO_ID, USDM.lower()): lambda amount: amount * 4,
    (USDM_CELO_ID, CELO.lower()): lambda amount: amount // 4,
    (USDT_CELO_ID, USDT.lower()): lambda amount: amount * 4 * 10**12,
    (UNLISTED_USDM_ID, UNLISTED.lower()): lambda amount: amount * 2 * 10**10,
}


class _Call:
    def __init__(self, fn):
        self._fn = fn

    def call(self):
        return self._fn()


class _FakeChain:
    """Stands in for ``w3.eth``: contract(address, abi) returns a fake."""

    def __init__(self, broker=BROKER):
        self.broker = broker
        self.exchanges = [
            (USDM_CELO_ID, [USDM, CELO]),
            (USDT_CELO_ID, [USDT, CELO]),
            (UNLISTED_USDM_ID, [UNLISTED, USDM]),
        ]
        self.calls: list[tuple[str, str]] = []

    def contract(self, address, abi):
        chain = self
        addr = address.lower()

        class _Functions:
            def __getattr__(self, name):
                def bound(*args):
                    chain.calls.append((addr, name))
                    return _Call(lambda: chain.dispatch(addr, name, args))

                return bound

        return SimpleNamespace(address=address, functions=_Functions())

    def dispatch(self, address, name, args):
        if address == REGISTRY_ADDRESS.lower():
            assert name == "getAddressForString" and args == ("Broker",)
            return self.broker
        if address == BROKER.lower():
            if name == "getExchangeProviders":
                return [PROVIDER]
            if name == "getAmountOut":
                provider, exchange_id, token_in, token_out, amount_in = args
                assert provider == PROVIDER
                rate = RATES.get((exchange_id, token_in.lower()))
                if rate is None:
                    raise ContractLogicError("execution reverted: NoSuchExchange")
                return rate(amount_in)
        if address == PROVIDER.lower():
            assert name == "getExchanges"
            return self.exchanges
        if address == UNLISTED.lower():
            return {"decimals": 8, "symbol": "UNL"}[name]
        if address == USDM_SEPOLIA.lower():
            # Not in STABLE_TOKENS, so decimals come from the chain; the
            # symbol is already known from the map key and is not read.
            assert name == "decimals"
            return 18
        raise AssertionError(f"unexpected call {name} on {address}")


def _service(chain: _FakeChain, use_testnet=False, **kwargs) -> MentoService:
    network = "celo-sepolia" if use_testnet else "mainnet"
    client = SimpleNamespace(
        use_testnet=use_testnet, network=network, w3=SimpleNamespace(eth=chain)
    )
    return MentoService(client, **kwargs)


# -- unit helpers ----------------------------------------------------------


def test_parse_amount_scales_to_token_decimals():
    assert parse_amount("100", 18) == 100 * ONE
    assert parse_amount("2.5", 6) == 2_500_000
    assert parse_amount(7, 18) == 7 * ONE
    assert parse_amount(" 0.000001 ", 6) == 1


@pytest.mark.parametrize("bad", ["abc", "", "0", "-1", "nan", "1.0000001", None, True])
def test_parse_amount_rejects_non_positive_and_too_precise(bad):
    with pytest.raises(ValueError):
        parse_amount(bad, 6)


def test_parse_amount_keeps_every_digit_past_the_default_decimal_precision():
    # 29 significant digits: the default Decimal context (28) would round the
    # trailing 9 away and accept the amount as a different number.
    with pytest.raises(ValueError, match="more than 18 decimal places"):
        parse_amount("1234567890.1234567890123456789", 18)
    assert (
        parse_amount("1234567890.123456789012345678", 18)
        == 1234567890123456789012345678
    )


@pytest.mark.parametrize("huge", ["1e60", "1e999999", str(2**256)])
def test_parse_amount_rejects_amounts_that_do_not_fit_uint256(huge):
    with pytest.raises(ValueError, match="uint256|Invalid amount"):
        parse_amount(huge, 18)


def test_parse_amount_accepts_the_largest_uint256():
    assert parse_amount(str(2**256 - 1), 0) == 2**256 - 1


def test_format_units_is_plain_decimal():
    assert _format_units(100 * ONE, 18) == "100"
    assert _format_units(555_642_063_073_901_063_165, 18) == "555.642063073901063165"
    assert _format_units(2_500_000, 6) == "2.5"
    assert _format_units(0, 18) == "0"


def test_format_units_keeps_every_digit_of_a_large_amount():
    assert _format_units(10**28 + 1, 18) == "10000000000.000000000000000001"
    assert _format_units(2**256 - 1, 0) == str(2**256 - 1)


# -- quotes ----------------------------------------------------------------


async def test_direct_pair_is_quoted_with_rate_and_exchange_id():
    chain = _FakeChain()
    quote = await _service(chain).get_quote("USDm", "CELO", "100")

    assert quote.available is True and quote.reason is None
    assert quote.network == "mainnet"
    assert (quote.token_in, quote.token_in_symbol) == (USDM, "USDm")
    assert (quote.token_out, quote.token_out_symbol) == (CELO, "CELO")
    assert quote.amount_in == str(100 * ONE)
    assert quote.amount_in_formatted == "100"
    assert quote.amount_out == str(400 * ONE)
    assert quote.amount_out_formatted == "400"
    assert quote.rate == "4"
    assert quote.broker == BROKER
    assert quote.exchange_provider == PROVIDER
    assert quote.exchange_id == "0x" + USDM_CELO_ID.hex()


async def test_pair_matches_regardless_of_asset_order():
    # The exchange lists [USDm, CELO]; selling CELO means token_in is the
    # second asset. Matching must not depend on the listing order.
    chain = _FakeChain()
    quote = await _service(chain).get_quote("CELO", "USDm", "8")

    assert quote.available is True
    assert quote.exchange_id == "0x" + USDM_CELO_ID.hex()
    assert quote.amount_out_formatted == "2"
    assert quote.rate == "0.25"


async def test_symbols_are_case_insensitive_and_addresses_accepted():
    chain = _FakeChain()
    service = _service(chain)

    by_symbol = await service.get_quote("usdm", "celo", 1)
    by_address = await service.get_quote(USDM.lower(), CELO, "1")

    assert by_symbol.amount_out == by_address.amount_out == str(4 * ONE)
    assert by_address.token_in_symbol == "USDm"


async def test_six_decimal_token_uses_its_own_decimals_each_way():
    chain = _FakeChain()
    quote = await _service(chain).get_quote("USDT", "CELO", "2.5")

    assert quote.token_in_decimals == 6
    assert quote.amount_in == "2500000"
    assert quote.amount_in_formatted == "2.5"
    assert quote.amount_out_formatted == "10"
    assert quote.rate == "4"
    # getAmountOut received the 6-decimal raw amount, not an 18-decimal one.
    assert ("0x777a8255ca72412f0d706dc03c9d1987306b4cad", "getAmountOut") in chain.calls


async def test_unknown_token_reads_decimals_and_symbol_on_chain():
    chain = _FakeChain()
    quote = await _service(chain).get_quote(UNLISTED, "USDm", "3")

    assert (quote.token_in_symbol, quote.token_in_decimals) == ("UNL", 8)
    assert quote.amount_in == str(3 * 10**8)
    assert quote.amount_out_formatted == "6"
    assert quote.rate == "2"


async def test_pair_without_a_single_exchange_is_unavailable():
    # USDm and USDT each trade against CELO, but no exchange lists both, so
    # the tool must not route through CELO.
    chain = _FakeChain()
    quote = await _service(chain).get_quote("USDm", "USDT", "100")

    assert quote.available is False
    assert quote.reason == NO_DIRECT_PAIR
    assert quote.broker == BROKER
    assert quote.amount_out is None and quote.rate is None
    assert quote.exchange_id is None
    assert not any(name == "getAmountOut" for _, name in chain.calls)


async def test_zero_broker_address_means_unavailable_on_this_network():
    chain = _FakeChain(broker="0x0000000000000000000000000000000000000000")
    quote = await _service(chain, use_testnet=True).get_quote("USDm", "CELO", "1")

    assert quote.available is False
    assert quote.network == "celo-sepolia"
    assert "not registered on celo-sepolia" in quote.reason
    assert quote.broker is None
    # Sepolia resolves USDm to its testnet deployment.
    assert quote.token_in == USDM_SEPOLIA
    assert (quote.token_in_symbol, quote.token_in_decimals) == ("USDm", 18)
    assert not any(addr == BROKER.lower() for addr, _ in chain.calls)


async def test_broker_revert_is_reported_not_raised():
    chain = _FakeChain()
    # An exchange the provider lists but the Broker will not price.
    chain.exchanges.append((bytes.fromhex("11" * 32), [BRLM, CELO]))
    quote = await _service(chain).get_quote("BRLm", "CELO", "1")

    assert quote.available is False
    assert "NoSuchExchange" in quote.reason
    assert quote.exchange_id == "0x" + "11" * 32


async def test_exchange_listing_is_cached_until_the_broker_changes(monkeypatch):
    chain = _FakeChain()
    service = _service(chain, cache_seconds=300)

    def listing_reads():
        return sum(1 for _, name in chain.calls if name == "getExchanges")

    await service.get_quote("USDm", "CELO", "1")
    await service.get_quote("USDT", "CELO", "1")
    assert listing_reads() == 1

    # Expired: re-read.
    now = service._exchanges_cache[1]
    monkeypatch.setattr("celo_mcp.mento.service.time.monotonic", lambda: now + 1)
    await service.get_quote("USDm", "CELO", "1")
    assert listing_reads() == 2

    # A different Broker in the Registry invalidates the cache at once.
    chain.broker = "0x9999999999999999999999999999999999999999"
    chain.dispatch_original = chain.dispatch

    def dispatch(address, name, args):
        if address == chain.broker.lower():
            address = BROKER.lower()
        return chain.dispatch_original(address, name, args)

    chain.dispatch = dispatch
    await service.get_quote("USDm", "CELO", "1")
    assert listing_reads() == 3


@pytest.mark.parametrize(
    ("from_token", "to_token", "amount", "message"),
    [
        ("DOGE", "CELO", "1", "Unknown token 'DOGE'"),
        ("USDm", "USDm", "1", "same token"),
        ("USDm", "CELO", "0", "positive"),
        ("USDm", "CELO", "1e-30", "decimal places"),
        ("USDm", "CELO", "1e999999", "Invalid amount"),
        (123, "CELO", "1", "Token must be a symbol or 0x address string"),
        ("USDm", None, "1", "Token must be a symbol or 0x address string"),
    ],
)
async def test_bad_inputs_raise_value_error(from_token, to_token, amount, message):
    with pytest.raises(ValueError, match=message):
        await _service(_FakeChain()).get_quote(from_token, to_token, amount)


async def test_bad_amount_fails_before_any_optional_read():
    # Decimals are needed to judge the amount; symbol() is not, and the
    # Registry and Broker are not touched at all.
    chain = _FakeChain()
    with pytest.raises(ValueError, match="decimal places"):
        await _service(chain).get_quote(UNLISTED, "USDm", "1.000000001")

    assert chain.calls == [(UNLISTED.lower(), "decimals")]


# -- through the MCP server --------------------------------------------------


async def test_tool_result_matches_the_advertised_output_schema(monkeypatch):
    monkeypatch.setattr(server, "mento_service", _service(_FakeChain()))

    async with Client(server.server) as client:
        tools = {t.name: t for t in (await client.list_tools()).tools}
        tool = tools["get_mento_quote"]
        assert tool.title == "Mento swap quote"
        assert tool.annotations.read_only_hint is True
        assert tool.output_schema == MentoQuote.model_json_schema()

        result = await client.call_tool(
            "get_mento_quote", {"from_token": "USDm", "to_token": "CELO", "amount": 100}
        )
        assert result.is_error is not True, result.content[0].text
        assert result.structured_content["amount_out_formatted"] == "400"
        assert result.structured_content["exchange_id"] == "0x" + USDM_CELO_ID.hex()

        unknown = await client.call_tool(
            "get_mento_quote", {"from_token": "DOGE", "to_token": "CELO", "amount": 1}
        )
        assert unknown.is_error is True
        assert "Unknown token 'DOGE'" in unknown.content[0].text
