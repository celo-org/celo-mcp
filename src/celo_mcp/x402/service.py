"""x402 discovery service.

Lets an agent shop for paid APIs on Celo before paying with its own wallet:
read the terms a seller puts in a 402 response, and read what the Celo
facilitator will settle. This server never pays. It sends no payment header,
follows no redirect, and refuses plain-HTTP URLs, so a request here cannot be
turned into a payment or leak one.
"""

import base64
import binascii
import json
import logging
from decimal import Decimal, InvalidOperation
from typing import Any
from urllib.parse import urlsplit

import httpx

from ..config.x402 import (
    MAINNET,
    get_facilitator_url,
    network_for_offer,
    normalize_network,
)
from .models import (
    X402Asset,
    X402FacilitatorSupport,
    X402Kind,
    X402Offer,
    X402PaymentRequirements,
)

logger = logging.getLogger(__name__)

# Both are read-only from the seller's point of view: no body is ever sent.
SUPPORTED_METHODS = ("GET", "POST")

HTTP_TIMEOUT_SECONDS = 10.0
MAX_RESPONSE_BYTES = 64 * 1024

# x402 v2 puts the terms in this response header as base64 JSON. v1 puts them
# in the JSON body under "accepts".
PAYMENT_REQUIRED_HEADER = "payment-required"

# Headers that would carry a payment. Never sent; listed so the guard in
# _fetch is explicit rather than implied by omission.
PAYMENT_HEADERS = frozenset({"x-payment", "payment-signature"})


class X402Service:
    """Read x402 payment terms and facilitator support. Never pays."""

    def __init__(self, transport: httpx.BaseTransport | None = None):
        """Initialize the x402 service.

        Args:
            transport: httpx transport override. Tests use this to serve
                sellers and the facilitator from a mock instead of the network.
        """
        self._transport = transport

    async def get_payment_requirements(
        self, url: str, method: str = "GET"
    ) -> X402PaymentRequirements:
        """Request a URL without paying and report what it asked for.

        Args:
            url: HTTPS URL of the paid resource.
            method: GET or POST. No body is sent either way.

        Returns:
            The decoded offers when the server answered 402 with x402 terms;
            otherwise ``is_x402`` is false and ``status_code`` says what the
            server did instead.

        Raises:
            ValueError: The URL is not HTTPS, the method is unsupported, the
                server could not be reached, or the response was too large.
        """
        method = method.upper()
        if method not in SUPPORTED_METHODS:
            raise ValueError(
                f"Unsupported method: {method}. This tool only sends "
                f"{' or '.join(SUPPORTED_METHODS)}, without a body, to read the "
                "payment terms."
            )

        status, headers, body = await self._fetch(method, url)

        result = X402PaymentRequirements(
            url=url, method=method, status_code=status, is_x402=False
        )
        if status != 402:
            return result

        payload, decode_error = self._payment_payload(headers, body)
        if payload is None:
            result.error = decode_error
            return result

        self._apply_payload(result, payload)
        if result.offers:
            await self._annotate_amounts(result.offers)
        return result

    async def get_facilitator_support(
        self, network: str = MAINNET
    ) -> X402FacilitatorSupport:
        """Read the Celo facilitator's ``/supported`` list for a network.

        Args:
            network: mainnet or testnet.

        Returns:
            The kinds the facilitator settles, with their assets.

        Raises:
            ValueError: The network is unknown, the facilitator could not be
                reached, or it returned something other than the list.
        """
        network = normalize_network(network)
        url = f"{get_facilitator_url(network)}/supported"

        status, _, body = await self._fetch("GET", url)
        if status != 200:
            raise ValueError(f"Facilitator returned HTTP {status} for {url}")
        try:
            payload = json.loads(body)
        except ValueError as e:
            raise ValueError(f"Facilitator returned invalid JSON: {e}") from e
        if not isinstance(payload, dict) or not isinstance(payload.get("kinds"), list):
            raise ValueError("Facilitator response has no 'kinds' list")

        return X402FacilitatorSupport(
            network=network,
            facilitator_url=url,
            kinds=[
                self._parse_kind(kind)
                for kind in payload["kinds"]
                if isinstance(kind, dict) and "scheme" in kind and "network" in kind
            ],
            extensions=_string_list(payload.get("extensions")),
            signers={
                str(net): _string_list(addresses)
                for net, addresses in (payload.get("signers") or {}).items()
            }
            if isinstance(payload.get("signers"), dict)
            else {},
        )

    async def _fetch(self, method: str, url: str) -> tuple[int, httpx.Headers, bytes]:
        """GET or POST a URL with no body, no redirects and a size cap."""
        parts = urlsplit(url)
        if parts.scheme.lower() != "https" or not parts.netloc:
            raise ValueError(
                f"Only HTTPS URLs are fetched, got: {url}. Payment terms over plain "
                "HTTP could be tampered with in transit."
            )

        # Only an Accept header. In particular nothing in PAYMENT_HEADERS: this
        # request must read the terms, never settle them.
        headers = {"Accept": "application/json"}
        assert not PAYMENT_HEADERS & {h.lower() for h in headers}

        try:
            async with self._client() as client:
                async with client.stream(method, url, headers=headers) as response:
                    body = await self._read_capped(response, url)
                    return response.status_code, response.headers, body
        except httpx.HTTPError as e:
            logger.error(f"x402 request to {url} failed: {e}")
            raise ValueError(f"Could not reach {url}: {e}") from e

    @staticmethod
    async def _read_capped(response: httpx.Response, url: str) -> bytes:
        received = bytearray()
        async for chunk in response.aiter_bytes():
            received.extend(chunk)
            if len(received) > MAX_RESPONSE_BYTES:
                raise ValueError(
                    f"Response from {url} exceeded {MAX_RESPONSE_BYTES} bytes; "
                    "x402 terms are small, so this is not a payment endpoint."
                )
        return bytes(received)

    def _client(self) -> httpx.AsyncClient:
        kwargs: dict[str, Any] = {
            "timeout": HTTP_TIMEOUT_SECONDS,
            "follow_redirects": False,
        }
        if self._transport is not None:
            kwargs["transport"] = self._transport
        return httpx.AsyncClient(**kwargs)

    @staticmethod
    def _payment_payload(
        headers: httpx.Headers, body: bytes
    ) -> tuple[dict[str, Any] | None, str | None]:
        """Find the payment terms: v2 header first, then a v1 body."""
        header = headers.get(PAYMENT_REQUIRED_HEADER)
        if header:
            try:
                decoded = json.loads(_b64decode(header))
            except (ValueError, binascii.Error) as e:
                return (
                    None,
                    f"Could not decode the {PAYMENT_REQUIRED_HEADER} header: {e}",
                )
            if isinstance(decoded, dict):
                return decoded, None
            return None, f"The {PAYMENT_REQUIRED_HEADER} header is not a JSON object"

        try:
            decoded = json.loads(body) if body.strip() else None
        except ValueError:
            decoded = None
        if isinstance(decoded, dict) and isinstance(decoded.get("accepts"), list):
            return decoded, None
        return None, (
            f"HTTP 402 without a {PAYMENT_REQUIRED_HEADER} header or an 'accepts' "
            "list in the body; not an x402 response."
        )

    def _apply_payload(
        self, result: X402PaymentRequirements, payload: dict[str, Any]
    ) -> None:
        """Fill the result from a decoded v1 or v2 payment-required payload."""
        version = payload.get("x402Version")
        result.x402_version = version if isinstance(version, int) else None
        if payload.get("error"):
            result.error = str(payload["error"])

        # v2 carries the resource once, as an object; v1 repeats it per offer.
        resource = payload.get("resource")
        if isinstance(resource, dict):
            result.resource = _opt_str(resource.get("url"))
            result.description = _opt_str(resource.get("description"))
            result.mime_type = _opt_str(resource.get("mimeType"))
        elif isinstance(resource, str):
            result.resource = resource

        accepts = payload.get("accepts")
        offers = []
        for accept in accepts if isinstance(accepts, list) else []:
            if not isinstance(accept, dict):
                continue
            if not accept.get("scheme") or not accept.get("network"):
                logger.warning("Skipping x402 offer without scheme or network")
                continue
            offers.append(self._parse_offer(accept, result))
        result.offers = offers
        result.is_x402 = True

        if offers and result.resource is None:
            result.resource = offers[0].resource
            result.description = offers[0].description
            result.mime_type = offers[0].mime_type

    @staticmethod
    def _parse_offer(
        accept: dict[str, Any], result: X402PaymentRequirements
    ) -> X402Offer:
        amount = accept.get("amount", accept.get("maxAmountRequired"))
        timeout = accept.get("maxTimeoutSeconds")
        extra = accept.get("extra")
        return X402Offer(
            scheme=str(accept["scheme"]),
            network=str(accept["network"]),
            pay_to=_opt_str(accept.get("payTo")),
            asset=_opt_str(accept.get("asset")),
            amount=_opt_str(amount),
            max_timeout_seconds=timeout if isinstance(timeout, int) else None,
            resource=_opt_str(accept.get("resource")) or result.resource,
            description=_opt_str(accept.get("description")) or result.description,
            mime_type=_opt_str(accept.get("mimeType")) or result.mime_type,
            extra=extra if isinstance(extra, dict) else {},
        )

    async def _annotate_amounts(self, offers: list[X402Offer]) -> None:
        """Fill symbol, decimals and a human amount from the facilitator list.

        Only for offers on a network the Celo facilitator serves; anything else
        keeps ``amount_formatted`` null. A facilitator outage degrades to the
        same null rather than failing the whole lookup.
        """
        assets_by_network: dict[str, dict[str, X402Asset]] = {}
        for offer in offers:
            network = network_for_offer(offer.network)
            if network is None or not offer.asset:
                continue
            if network not in assets_by_network:
                assets_by_network[network] = await self._facilitator_assets(network)
            asset = assets_by_network[network].get(offer.asset.lower())
            if asset is None:
                continue
            offer.asset_symbol = asset.symbol
            offer.asset_decimals = asset.decimals
            offer.amount_formatted = _format_amount(offer.amount, asset.decimals)

    async def _facilitator_assets(self, network: str) -> dict[str, X402Asset]:
        try:
            support = await self.get_facilitator_support(network)
        except ValueError as e:
            logger.warning(f"Could not read facilitator assets for {network}: {e}")
            return {}
        assets: dict[str, X402Asset] = {}
        for kind in support.kinds:
            for asset in [*kind.supported_assets, kind.default_asset]:
                if asset is not None:
                    assets.setdefault(asset.address.lower(), asset)
        return assets

    @classmethod
    def _parse_kind(cls, kind: dict[str, Any]) -> X402Kind:
        extra = kind.get("extra")
        extra = extra if isinstance(extra, dict) else {}
        version = kind.get("x402Version")
        supported = extra.get("supportedAssets")
        return X402Kind(
            x402_version=version if isinstance(version, int) else None,
            scheme=str(kind["scheme"]),
            network=str(kind["network"]),
            extensions=_string_list(extra.get("extensions")),
            default_asset=cls._parse_asset(extra.get("defaultAsset")),
            supported_assets=[
                asset
                for asset in map(cls._parse_asset, supported or [])
                if asset is not None
            ]
            if isinstance(supported, list)
            else [],
            facilitator_address=_opt_str(extra.get("facilitatorAddress")),
            extra=extra,
        )

    @staticmethod
    def _parse_asset(data: Any) -> X402Asset | None:
        if not isinstance(data, dict) or not data.get("asset"):
            return None
        decimals = data.get("decimals")
        return X402Asset(
            address=str(data["asset"]),
            symbol=_opt_str(data.get("symbol")),
            decimals=decimals if isinstance(decimals, int) else None,
            name=_opt_str(data.get("name")),
            version=_opt_str(data.get("version")),
            asset_transfer_method=_opt_str(data.get("assetTransferMethod")),
        )


def _b64decode(value: str) -> bytes:
    """Decode standard or URL-safe base64, with or without padding."""
    value = value.strip()
    padded = value + "=" * (-len(value) % 4)
    try:
        return base64.b64decode(padded, validate=True)
    except binascii.Error:
        return base64.urlsafe_b64decode(padded)


def _format_amount(amount: str | None, decimals: int | None) -> str | None:
    """Turn an atomic amount into whole tokens, e.g. 10000 / 6 -> 0.01."""
    if amount is None or decimals is None:
        return None
    try:
        value = Decimal(int(amount)).scaleb(-decimals)
    except (ValueError, InvalidOperation):
        return None
    text = format(value, "f")
    if "." in text:
        text = text.rstrip("0").rstrip(".")
    return text or "0"


def _opt_str(value: Any) -> str | None:
    """Stringify a scalar, keeping None. Ints become decimal strings."""
    if value is None or isinstance(value, dict | list):
        return None
    return str(value)


def _string_list(value: Any) -> list[str]:
    if not isinstance(value, list):
        return []
    return [str(item) for item in value]
