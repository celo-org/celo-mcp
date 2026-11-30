"""Read-only quotes from the Mento Broker.

Everything here is an eth_call. The Broker is resolved from the on-chain
Registry on every quote so a Broker upgrade is picked up without a release;
the provider -> exchanges listing behind it is cached for a few minutes because
it changes only by governance and would otherwise be re-walked for every quote.
"""

import asyncio
import logging
import time
from decimal import Context, Decimal, localcontext

from web3 import Web3
from web3.exceptions import ContractLogicError

from ..blockchain_data import CeloClient
from ..tokens.service import CELO_TOKENS, ERC20_ABI, STABLE_TOKENS
from ..utils import validate_address
from .models import MentoQuote

logger = logging.getLogger(__name__)

REGISTRY_ADDRESS = "0x000000000000000000000000000000000000ce10"
ZERO_ADDRESS = "0x0000000000000000000000000000000000000000"
BROKER_REGISTRY_NAME = "Broker"
NO_DIRECT_PAIR = "no direct Mento pair"

# How long a provider -> exchanges listing is reused before being re-read.
EXCHANGES_CACHE_SECONDS = 300.0

# Significant digits of the implied rate; enough for any 18-decimal token.
RATE_CONTEXT = Context(prec=18)

# Amount arithmetic must hold every digit of a uint256 (78) plus decimals;
# the default Decimal precision of 28 would round silently.
AMOUNT_CONTEXT = Context(prec=100)
MAX_UINT256 = 2**256 - 1

REGISTRY_ABI = [
    {
        "name": "getAddressForString",
        "type": "function",
        "stateMutability": "view",
        "inputs": [{"name": "identifier", "type": "string"}],
        "outputs": [{"name": "", "type": "address"}],
    }
]

BROKER_ABI = [
    {
        "name": "getExchangeProviders",
        "type": "function",
        "stateMutability": "view",
        "inputs": [],
        "outputs": [{"name": "", "type": "address[]"}],
    },
    {
        "name": "getAmountOut",
        "type": "function",
        "stateMutability": "view",
        "inputs": [
            {"name": "exchangeProvider", "type": "address"},
            {"name": "exchangeId", "type": "bytes32"},
            {"name": "tokenIn", "type": "address"},
            {"name": "tokenOut", "type": "address"},
            {"name": "amountIn", "type": "uint256"},
        ],
        "outputs": [{"name": "amountOut", "type": "uint256"}],
    },
]

# Every exchange provider registered with the Broker (BiPoolManager today)
# exposes the same listing.
EXCHANGE_PROVIDER_ABI = [
    {
        "name": "getExchanges",
        "type": "function",
        "stateMutability": "view",
        "inputs": [],
        "outputs": [
            {
                "name": "exchanges",
                "type": "tuple[]",
                "components": [
                    {"name": "exchangeId", "type": "bytes32"},
                    {"name": "assets", "type": "address[]"},
                ],
            }
        ],
    }
]


class Exchange:
    """One Mento exchange: a provider, its id and the assets it trades."""

    __slots__ = ("provider", "exchange_id", "assets")

    def __init__(self, provider: str, exchange_id: bytes, assets: list[str]):
        self.provider = provider
        self.exchange_id = exchange_id
        self.assets = [a.lower() for a in assets]

    def trades(self, token_a: str, token_b: str) -> bool:
        return token_a.lower() in self.assets and token_b.lower() in self.assets


class ResolvedToken:
    """A token input mapped to an address, with what the maps know about it."""

    __slots__ = ("address", "symbol", "decimals")

    def __init__(self, address: str, symbol: str | None, decimals: int | None):
        self.address = address
        self.symbol = symbol
        self.decimals = decimals


def _is_zero_address(address: str) -> bool:
    return int(address, 16) == 0


def _format_units(raw: int, decimals: int) -> str:
    """Render a raw integer amount as a plain decimal string, no exponent.

    A uint256 has up to 78 digits, more than the default Decimal context's
    28, so the arithmetic runs in a wider context to keep every digit.
    """
    with localcontext(AMOUNT_CONTEXT):
        value = Decimal(raw).scaleb(-decimals).normalize()
        return format(value, "f")


def parse_amount(amount: str | int | float, decimals: int) -> int:
    """Turn a human-readable amount into the token's smallest unit.

    Rejects non-numbers, zero and negatives, amounts with more decimal
    places than the token carries (instead of silently rounding), and
    anything that does not fit a uint256.
    """
    if not isinstance(amount, str | int | float) or isinstance(amount, bool):
        raise ValueError(f"Amount must be a number or numeric string, got {amount!r}")
    try:
        with localcontext(AMOUNT_CONTEXT):
            value = Decimal(str(amount).strip())
            if not value.is_finite() or value <= 0:
                raise ValueError(f"Amount must be a positive number, got {amount!r}")
            raw = value.scaleb(decimals)
            if raw != raw.to_integral_value():
                raise ValueError(
                    f"Amount {amount!r} has more than {decimals} decimal places, "
                    "which this token cannot represent"
                )
            raw_int = int(raw)
    except ArithmeticError:
        # InvalidOperation (not a number) or Overflow (absurd exponent).
        raise ValueError(f"Invalid amount: {amount!r}") from None
    if raw_int > MAX_UINT256:
        raise ValueError(f"Amount {amount!r} does not fit in a uint256")
    return raw_int


class MentoService:
    """Read-only Mento Broker quotes."""

    def __init__(
        self, client: CeloClient, cache_seconds: float = EXCHANGES_CACHE_SECONDS
    ):
        self.client = client
        self.cache_seconds = cache_seconds
        # (broker address, expiry, exchanges). Keyed on the broker so a new
        # Broker in the Registry drops the old listing immediately.
        self._exchanges_cache: tuple[str, float, list[Exchange]] | None = None

    # -- chain access ------------------------------------------------------

    def _contract(self, address: str, abi: list[dict]):
        return self.client.w3.eth.contract(
            address=Web3.to_checksum_address(address), abi=abi
        )

    async def _call(self, bound_function):
        loop = asyncio.get_event_loop()
        return await loop.run_in_executor(None, bound_function.call)

    async def _broker_address(self) -> str:
        registry = self._contract(REGISTRY_ADDRESS, REGISTRY_ABI)
        return await self._call(
            registry.functions.getAddressForString(BROKER_REGISTRY_NAME)
        )

    async def _exchanges(self, broker: str) -> list[Exchange]:
        """Every exchange of every provider the Broker knows, cached."""
        now = time.monotonic()
        cached = self._exchanges_cache
        if cached and cached[0].lower() == broker.lower() and cached[1] > now:
            return cached[2]

        broker_contract = self._contract(broker, BROKER_ABI)
        providers = await self._call(broker_contract.functions.getExchangeProviders())

        exchanges: list[Exchange] = []
        for provider in providers:
            provider_contract = self._contract(provider, EXCHANGE_PROVIDER_ABI)
            listing = await self._call(provider_contract.functions.getExchanges())
            for entry in listing:
                exchange_id, assets = entry[0], entry[1]
                exchanges.append(Exchange(provider, bytes(exchange_id), list(assets)))

        self._exchanges_cache = (broker, now + self.cache_seconds, exchanges)
        return exchanges

    # -- token resolution --------------------------------------------------

    def _network_key(self) -> str:
        return "testnet" if getattr(self.client, "use_testnet", False) else "mainnet"

    def _known_symbols(self) -> dict[str, tuple[str, str]]:
        """upper-cased symbol -> (canonical symbol, address) for this network."""
        network = self._network_key()
        symbols = {
            symbol.upper(): (symbol, addresses[network])
            for symbol, addresses in CELO_TOKENS.items()
            if addresses.get(network)
        }
        if network == "mainnet":
            for symbol, info in STABLE_TOKENS.items():
                symbols.setdefault(symbol.upper(), (symbol, info["address"]))
        return symbols

    def _resolve_token(self, token: str) -> ResolvedToken:
        if not isinstance(token, str):
            raise ValueError(
                f"Token must be a symbol or 0x address string, got {token!r}"
            )
        token = token.strip()
        symbol = decimals = None
        if validate_address(token):
            address = Web3.to_checksum_address(token)
        else:
            known = self._known_symbols()
            match = known.get(token.upper())
            if match is None:
                raise ValueError(
                    f"Unknown token {token!r}. Use a 0x address or one of: "
                    + ", ".join(canonical for canonical, _ in known.values())
                )
            symbol, address = match
            address = Web3.to_checksum_address(address)

        # Matched by address, so this is safe on any network: a testnet
        # deployment at a different address simply does not match.
        for info in STABLE_TOKENS.values():
            if info["address"].lower() == address.lower():
                symbol, decimals = info["symbol"], info["decimals"]
                break
        return ResolvedToken(address, symbol, decimals)

    async def _fill_decimals(self, token: ResolvedToken) -> None:
        """Read decimals() on chain when the token maps do not have it."""
        if token.decimals is None:
            erc20 = self._contract(token.address, ERC20_ABI)
            token.decimals = int(await self._call(erc20.functions.decimals()))

    async def _fill_symbol(self, token: ResolvedToken) -> None:
        """Read symbol() on chain when the token maps do not have it."""
        if token.symbol is None:
            erc20 = self._contract(token.address, ERC20_ABI)
            try:
                token.symbol = await self._call(erc20.functions.symbol())
            except Exception as e:  # symbol() is optional in ERC-20
                logger.debug(f"No symbol() on {token.address}: {e}")

    # -- quotes ------------------------------------------------------------

    async def get_quote(
        self, from_token: str, to_token: str, amount: str | int | float
    ) -> MentoQuote:
        """Quote selling ``amount`` of ``from_token`` for ``to_token``.

        Only single-exchange routes are quoted. A pair that Mento can only
        reach through an intermediate asset comes back ``available: false``.
        """
        token_in = self._resolve_token(from_token)
        token_out = self._resolve_token(to_token)
        if token_in.address.lower() == token_out.address.lower():
            raise ValueError("from_token and to_token are the same token")

        # Decimals first, then the amount check, then symbols: a bad amount
        # fails before any optional RPC read.
        await self._fill_decimals(token_in)
        amount_in = parse_amount(amount, token_in.decimals)
        await self._fill_decimals(token_out)
        await self._fill_symbol(token_in)
        await self._fill_symbol(token_out)

        network = getattr(self.client, "network", self._network_key())
        base = dict(
            network=network,
            token_in=token_in.address,
            token_in_symbol=token_in.symbol,
            token_in_decimals=token_in.decimals,
            token_out=token_out.address,
            token_out_symbol=token_out.symbol,
            token_out_decimals=token_out.decimals,
            amount_in=str(amount_in),
            amount_in_formatted=_format_units(amount_in, token_in.decimals),
        )

        broker = await self._broker_address()
        if _is_zero_address(broker):
            return MentoQuote(
                available=False,
                reason=f"Mento Broker is not registered on {network}",
                **base,
            )

        exchanges = await self._exchanges(broker)
        match = next(
            (x for x in exchanges if x.trades(token_in.address, token_out.address)),
            None,
        )
        if match is None:
            return MentoQuote(
                available=False, reason=NO_DIRECT_PAIR, broker=broker, **base
            )

        broker_contract = self._contract(broker, BROKER_ABI)
        try:
            amount_out = await self._call(
                broker_contract.functions.getAmountOut(
                    Web3.to_checksum_address(match.provider),
                    match.exchange_id,
                    token_in.address,
                    token_out.address,
                    amount_in,
                )
            )
        except ContractLogicError as e:
            # The pair exists but the Broker refused this amount (trading
            # limits, paused pool). That is an answer, not a tool failure.
            return MentoQuote(
                available=False,
                reason=f"Broker rejected the quote: {e}",
                broker=broker,
                exchange_provider=Web3.to_checksum_address(match.provider),
                exchange_id="0x" + match.exchange_id.hex(),
                **base,
            )

        amount_out = int(amount_out)
        rate = RATE_CONTEXT.divide(
            Decimal(amount_out).scaleb(-token_out.decimals),
            Decimal(amount_in).scaleb(-token_in.decimals),
        )

        return MentoQuote(
            available=True,
            amount_out=str(amount_out),
            amount_out_formatted=_format_units(amount_out, token_out.decimals),
            rate=format(rate.normalize(), "f"),
            broker=broker,
            exchange_provider=Web3.to_checksum_address(match.provider),
            exchange_id="0x" + match.exchange_id.hex(),
            **base,
        )
