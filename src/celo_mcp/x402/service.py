"""x402 discovery service.

Lets an agent shop for paid APIs on Celo before paying with its own wallet:
read the terms a seller puts in a 402 response, and read what the Celo
facilitator will settle. This server never pays. It sends no payment header,
follows no redirect, and refuses plain-HTTP URLs, so a request here cannot be
turned into a payment or leak one.

The URL tool is an outbound-request primitive on a server that may run without
authentication, so it is also hardened against being used as a port scanner
or a way into the hosting network: only HTTPS on port 443 to a hostname that
resolves to public addresses, with the vetted address pinned for the connect,
no URL credentials, and one deadline over the whole exchange.
"""

import asyncio
import base64
import binascii
import ipaddress
import json
import logging
import re
import socket
from decimal import Decimal, InvalidOperation
from typing import Any
from urllib.parse import urlencode, urlsplit

import httpx

from ..config.x402 import (
    MAINNET,
    VET402_CHECK_URL,
    VET402_RECORD_URL_PREFIX,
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
    X402SellerDelivery,
    X402SellerRecord,
    X402SellerTerms,
)

logger = logging.getLogger(__name__)

# Both are read-only from the seller's point of view: no body is ever sent.
SUPPORTED_METHODS = ("GET", "POST")

HTTPS_PORT = 443

# One deadline for DNS, connect, TLS, headers and body together. httpx's own
# timeout is per read, which a dripping server can stretch indefinitely.
HTTP_TIMEOUT_SECONDS = 10.0
MAX_RESPONSE_BYTES = 64 * 1024
MAX_HEADER_BYTES = 16 * 1024
# Serialised size of an offer's or kind's `extra`. Real ones are a few hundred
# bytes; anything larger is padding that would only bloat the model's context.
MAX_EXTRA_BYTES = 8 * 1024

# Bounds on what check_x402_seller passes through from vet402. Reason codes are
# short machine tokens; anything else is dropped rather than truncated.
MAX_REASON_CODES = 16
MAX_REASON_CODE_LENGTH = 64
_REASON_CODE = re.compile(r"[A-Za-z0-9_.:-]+")
MAX_SELLER_FIELD_LENGTH = 128
MAX_RECORD_URL_LENGTH = 256
_SELLER_STATUSES = {"allow", "warn", "block"}

# x402 v2 puts the terms in this response header as base64 JSON. v1 puts them
# in the JSON body under "accepts".
PAYMENT_REQUIRED_HEADER = "payment-required"

# Headers that would carry a payment. Never sent; listed so the guard in
# _fetch is explicit rather than implied by omission.
PAYMENT_HEADERS = frozenset({"x-payment", "payment-signature"})

# NAT64 well-known prefix: an IPv4 address embedded in the low 32 bits.
_NAT64 = ipaddress.ip_network("64:ff9b::/96")

IPAddress = ipaddress.IPv4Address | ipaddress.IPv6Address


class X402Service:
    """Read x402 payment terms and facilitator support. Never pays."""

    def __init__(self, transport: httpx.AsyncBaseTransport | None = None):
        """Initialize the x402 service.

        Args:
            transport: httpx transport override. Tests use this to serve
                sellers and the facilitator from a mock instead of the network.
        """
        self._transport = transport
        self.timeout = HTTP_TIMEOUT_SECONDS

    async def get_payment_requirements(
        self, url: str, method: str = "GET"
    ) -> X402PaymentRequirements:
        """Request a URL without paying and report what it asked for.

        Args:
            url: HTTPS URL of the paid resource, on port 443, without
                credentials, at a host that resolves to a public address.
            method: GET or POST. No body is sent either way.

        Returns:
            The decoded offers when the server answered 402 with x402 terms;
            otherwise ``is_x402`` is false and ``status_code`` says what the
            server did instead.

        Raises:
            ValueError: The URL or method is not acceptable, the server could
                not be reached in time, or the response was too large.
        """
        if not isinstance(url, str):
            raise ValueError("url must be a string")
        if not isinstance(method, str):
            raise ValueError("method must be a string")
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
        if not isinstance(network, str):
            raise ValueError("network must be a string")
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
                if isinstance(kind, dict)
                and isinstance(kind.get("scheme"), str)
                and isinstance(kind.get("network"), str)
            ],
            extensions=_string_list(payload.get("extensions")),
            signers={
                str(net): _string_list(addresses)
                for net, addresses in (payload.get("signers") or {}).items()
            }
            if isinstance(payload.get("signers"), dict)
            else {},
        )

    async def check_seller(
        self, url: str, method: str | None = None
    ) -> X402SellerRecord:
        """Read vet402's record for an x402 URL, keeping only fixed fields.

        Sends one key-less GET to vet402.com with the URL as a query
        parameter. The response is reduced to X402SellerRecord; every other
        key vet402 returns is dropped.
        """
        parts = urlsplit(url if isinstance(url, str) else "")
        if parts.scheme.lower() != "https" or not parts.hostname or "@" in parts.netloc:
            raise ValueError("url must be an absolute https URL, without credentials")
        params = {"url": url}
        if method:
            if not isinstance(method, str):
                raise ValueError("method must be a string")
            method = method.upper()
            if method not in SUPPORTED_METHODS:
                raise ValueError(
                    f"Unsupported method: {method}. This tool only sends "
                    f"{' or '.join(SUPPORTED_METHODS)}."
                )
            params["method"] = method
        status, headers, body = await self._fetch(
            "GET", f"{VET402_CHECK_URL}?{urlencode(params)}"
        )
        if status != 200:
            retry_after = headers.get("retry-after") if status == 429 else None
            extra = f"; Retry-After: {retry_after}" if retry_after else ""
            raise ValueError(f"vet402.com returned HTTP {status}{extra}")
        try:
            payload = json.loads(body)
        except ValueError as e:
            raise ValueError(f"vet402.com returned invalid JSON: {e}") from e
        if not isinstance(payload, dict):
            raise ValueError("vet402.com response is not a JSON object")
        return _parse_seller_record(payload)

    async def _fetch(self, method: str, url: str) -> tuple[int, httpx.Headers, bytes]:
        """GET or POST a vetted URL with no body, no redirects and a size cap.

        The whole exchange, DNS included, runs under one deadline.
        """
        # Only an Accept header. In particular nothing in PAYMENT_HEADERS: this
        # request must read the terms, never settle them.
        headers = {"Accept": "application/json"}
        assert not PAYMENT_HEADERS & {h.lower() for h in headers}

        host = urlsplit(url).hostname or "<no host>"
        try:
            async with asyncio.timeout(self.timeout):
                host, address = await _vet_url(url)
                async with self._client(host, address) as client:
                    async with client.stream(method, url, headers=headers) as response:
                        body = await self._read_capped(response, host)
                        return response.status_code, response.headers, body
        except TimeoutError:
            logger.error(f"x402 request to {host} timed out")
            raise ValueError(
                f"Request to {host} did not finish within {self.timeout:g} seconds"
            ) from None
        except httpx.HTTPError as e:
            # ConnectTimeout and friends stringify to nothing; name the type.
            reason = str(e) or type(e).__name__
            logger.error(f"x402 request to {host} failed: {reason}")
            raise ValueError(f"Could not reach {host}: {reason}") from e

    @staticmethod
    async def _read_capped(response: httpx.Response, host: str) -> bytes:
        received = bytearray()
        async for chunk in response.aiter_bytes():
            received.extend(chunk)
            if len(received) > MAX_RESPONSE_BYTES:
                raise ValueError(
                    f"Response from {host} exceeded {MAX_RESPONSE_BYTES} bytes; "
                    "x402 terms are small, so this is not a payment endpoint."
                )
        return bytes(received)

    def _client(self, host: str, address: str) -> httpx.AsyncClient:
        inner = (
            self._transport
            if self._transport is not None
            else httpx.AsyncHTTPTransport()
        )
        return httpx.AsyncClient(
            timeout=self.timeout,
            follow_redirects=False,
            transport=_PinnedTransport(inner, host, address),
        )

    @staticmethod
    def _payment_payload(
        headers: httpx.Headers, body: bytes
    ) -> tuple[dict[str, Any] | None, str | None]:
        """Find the payment terms: v2 header first, then a v1 body."""
        header = headers.get(PAYMENT_REQUIRED_HEADER)
        if header:
            if len(header) > MAX_HEADER_BYTES:
                return None, (
                    f"The {PAYMENT_REQUIRED_HEADER} header is {len(header)} bytes; "
                    f"the cap is {MAX_HEADER_BYTES}."
                )
            try:
                decoded = json.loads(_b64decode(header))
            except (ValueError, binascii.Error) as e:
                return (
                    None,
                    f"Could not decode the {PAYMENT_REQUIRED_HEADER} header: {e}",
                )
            if not isinstance(decoded, dict):
                return (
                    None,
                    f"The {PAYMENT_REQUIRED_HEADER} header is not a JSON object",
                )
            if not isinstance(decoded.get("accepts"), list):
                return (
                    None,
                    f"The {PAYMENT_REQUIRED_HEADER} header has no 'accepts' list",
                )
            return decoded, None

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
        """Fill the result from a decoded v1 or v2 payment-required payload.

        ``is_x402`` is set only when at least one offer decoded; otherwise
        ``error`` says what was wrong with the ones the seller sent.
        """
        version = payload.get("x402Version")
        result.x402_version = version if isinstance(version, int) else None
        problems: list[str] = []
        if payload.get("error"):
            problems.append(str(payload["error"]))

        # v2 carries the resource once, as an object; v1 repeats it per offer.
        resource = payload.get("resource")
        if isinstance(resource, dict):
            result.resource = _opt_str(resource.get("url"))
            result.description = _opt_str(resource.get("description"))
            result.mime_type = _opt_str(resource.get("mimeType"))
        elif isinstance(resource, str):
            result.resource = resource

        offers: list[X402Offer] = []
        for index, accept in enumerate(payload["accepts"]):
            offer, problem = self._parse_offer(accept, result, index)
            if offer is not None:
                offers.append(offer)
            if problem:
                problems.append(problem)
        result.offers = offers
        result.is_x402 = bool(offers)
        if not offers:
            problems.append("No offer in 'accepts' could be decoded")
        result.error = "; ".join(problems) or None

        if offers and result.resource is None:
            result.resource = offers[0].resource
            result.description = offers[0].description
            result.mime_type = offers[0].mime_type

    @staticmethod
    def _parse_offer(
        accept: Any, result: X402PaymentRequirements, index: int
    ) -> tuple[X402Offer | None, str | None]:
        """Normalise one entry of ``accepts``; None with a reason if unusable."""
        if not isinstance(accept, dict):
            return None, f"offer {index}: not an object"
        scheme, network = accept.get("scheme"), accept.get("network")
        if not isinstance(scheme, str) or not isinstance(network, str):
            return None, f"offer {index}: scheme or network missing or not a string"
        if not scheme or not network:
            return None, f"offer {index}: scheme or network is empty"

        amount = _opt_str(accept.get("amount", accept.get("maxAmountRequired")))
        if amount is not None and _is_negative(amount):
            return None, f"offer {index}: negative amount {amount}"

        timeout = accept.get("maxTimeoutSeconds")
        extra, extra_error = _cap_extra(accept.get("extra"))
        offer = X402Offer(
            scheme=scheme,
            network=network,
            pay_to=_opt_str(accept.get("payTo")),
            asset=_opt_str(accept.get("asset")),
            amount=amount,
            max_timeout_seconds=timeout if isinstance(timeout, int) else None,
            resource=_opt_str(accept.get("resource")) or result.resource,
            description=_opt_str(accept.get("description")) or result.description,
            mime_type=_opt_str(accept.get("mimeType")) or result.mime_type,
            extra=extra,
            error=extra_error,
        )
        return offer, None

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
        raw_extra = kind.get("extra")
        raw_extra = raw_extra if isinstance(raw_extra, dict) else {}
        version = kind.get("x402Version")
        supported = raw_extra.get("supportedAssets")
        extra, extra_error = _cap_extra(raw_extra)
        return X402Kind(
            x402_version=version if isinstance(version, int) else None,
            scheme=kind["scheme"],
            network=kind["network"],
            extensions=_string_list(raw_extra.get("extensions")),
            default_asset=cls._parse_asset(raw_extra.get("defaultAsset")),
            supported_assets=[
                asset
                for asset in map(cls._parse_asset, supported or [])
                if asset is not None
            ]
            if isinstance(supported, list)
            else [],
            facilitator_address=_opt_str(raw_extra.get("facilitatorAddress")),
            extra=extra,
            error=extra_error,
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


class _PinnedTransport(httpx.AsyncBaseTransport):
    """Send every request to the address that was vetted for its host.

    The URL's host is swapped for the pinned address while the Host header and
    TLS server name stay on the hostname, so DNS cannot answer differently
    between the check and the connect, and the certificate is still verified
    against the hostname. A request for any other host is refused.
    """

    def __init__(
        self, inner: httpx.AsyncBaseTransport, host: str, address: str
    ) -> None:
        self._inner = inner
        self._host = host
        self._address = address

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        if request.url.host != self._host:
            raise ValueError(f"Request for unvetted host {request.url.host}")
        if request.url.port not in (None, HTTPS_PORT):
            raise ValueError(f"Request for unvetted port {request.url.port}")
        if self._address != self._host:
            # Named host: connect to the pinned address, keep the name for
            # Host and SNI. Literal IPs are already what they resolve to.
            request.headers["Host"] = self._host
            request.extensions["sni_hostname"] = self._host
            request.url = request.url.copy_with(host=self._address)
        return await self._inner.handle_async_request(request)

    async def aclose(self) -> None:
        await self._inner.aclose()


async def _vet_url(url: str) -> tuple[str, str]:
    """Check a URL is safe to fetch; return its host and the address to use.

    Only HTTPS on port 443, no credentials, and a host that is (or resolves
    only to) public addresses. Error messages never echo the URL itself, so
    nothing a caller put in it can leak through the log or the result.
    """
    parts = urlsplit(url)
    if parts.scheme.lower() != "https":
        raise ValueError(
            f"Only HTTPS URLs are fetched, got scheme {parts.scheme or 'none'!r}. "
            "Payment terms over plain HTTP could be tampered with in transit."
        )
    if "@" in parts.netloc:
        raise ValueError("URLs with credentials (user:password@host) are not fetched")
    host = parts.hostname
    if not host:
        raise ValueError("URL has no host")
    try:
        port = parts.port
    except ValueError:
        raise ValueError("URL has an invalid port") from None
    if port not in (None, HTTPS_PORT):
        raise ValueError(f"Only port {HTTPS_PORT} is fetched, got {port}")

    try:
        literal: IPAddress | None = ipaddress.ip_address(host)
    except ValueError:
        literal = None
    if literal is not None:
        if not _is_public(literal):
            raise ValueError(f"{host} is not a public address")
        return host, host

    addresses = await _resolve(host)
    for address in addresses:
        if not _is_public(address):
            raise ValueError(f"{host} resolves to a non-public address ({address})")
    return host, str(addresses[0])


async def _resolve(host: str) -> list[IPAddress]:
    """All addresses a hostname resolves to, IPv4 first."""
    loop = asyncio.get_running_loop()
    try:
        infos = await loop.getaddrinfo(host, HTTPS_PORT, type=socket.SOCK_STREAM)
    except socket.gaierror as e:
        raise ValueError(
            f"Could not resolve {host}: {e.strerror or type(e).__name__}"
        ) from e
    addresses: list[IPAddress] = []
    for _family, _type, _proto, _canon, sockaddr in infos:
        try:
            address = ipaddress.ip_address(sockaddr[0])
        except ValueError:
            continue
        if address not in addresses:
            addresses.append(address)
    if not addresses:
        raise ValueError(f"{host} does not resolve to any address")
    return sorted(addresses, key=lambda a: a.version)


def _is_public(address: IPAddress) -> bool:
    """Whether an address is routable on the public internet.

    IPv4 addresses carried inside IPv6 (v4-mapped, NAT64) are judged by the
    embedded IPv4 address, so ::ffff:10.0.0.1 is as private as 10.0.0.1.
    """
    if isinstance(address, ipaddress.IPv6Address):
        if address.ipv4_mapped is not None:
            address = address.ipv4_mapped
        elif address in _NAT64:
            address = ipaddress.IPv4Address(int(address) & 0xFFFFFFFF)
    if (
        address.is_loopback
        or address.is_private
        or address.is_link_local
        or address.is_reserved
        or address.is_multicast
        or address.is_unspecified
    ):
        return False
    return address.is_global


def _b64decode(value: str) -> bytes:
    """Decode standard or URL-safe base64, with or without padding."""
    value = value.strip()
    padded = value + "=" * (-len(value) % 4)
    try:
        return base64.b64decode(padded, validate=True)
    except binascii.Error:
        return base64.urlsafe_b64decode(padded)


def _cap_extra(value: Any) -> tuple[dict[str, Any], str | None]:
    """Keep ``extra`` if it is an object of sane size, else drop it and say so."""
    if not isinstance(value, dict):
        return {}, None
    try:
        size = len(json.dumps(value, separators=(",", ":")))
    except (TypeError, ValueError):
        return {}, "extra dropped: not serialisable as JSON"
    if size > MAX_EXTRA_BYTES:
        return {}, f"extra dropped: {size} bytes exceeds the {MAX_EXTRA_BYTES} byte cap"
    return value, None


def _is_negative(amount: str) -> bool:
    try:
        return int(amount) < 0
    except ValueError:
        return amount.lstrip().startswith("-")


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


def _parse_seller_record(payload: dict[str, Any]) -> X402SellerRecord:
    """Reduce vet402's response to the whitelisted, bounded fields.

    status is allow, warn or block only when vet402 gives that recommendation
    for a URL that is in its catalog; otherwise it is unknown.
    """
    not_in_catalog = payload.get("not_in_catalog") is True
    recommendation = payload.get("recommendation")
    status = "unknown"
    if not not_in_catalog and isinstance(recommendation, str):
        if recommendation.lower() in _SELLER_STATUSES:
            status = recommendation.lower()

    reason_codes = [
        code
        for code in (payload.get("reason_codes") or [])
        if isinstance(code, str)
        and len(code) <= MAX_REASON_CODE_LENGTH
        and _REASON_CODE.fullmatch(code)
    ][:MAX_REASON_CODES]

    delivery = payload.get("delivery")
    terms = payload.get("verified_terms")
    return X402SellerRecord(
        status=status,
        not_in_catalog=not_in_catalog,
        reason_codes=reason_codes,
        delivery=X402SellerDelivery(
            paid_attempts=_count(delivery.get("paid_attempts")),
            delivered=_count(delivery.get("delivered")),
            settled_not_delivered=_count(delivery.get("settled_not_delivered")),
            window_days=_count(delivery.get("window_days")),
            last_attempt_at=_short_string(delivery.get("last_attempt_at")),
        )
        if isinstance(delivery, dict)
        else None,
        verified_terms=X402SellerTerms(
            network=_short_string(terms.get("network")),
            pay_to=_short_string(terms.get("pay_to")),
            asset=_short_string(terms.get("asset")),
            amount=_short_string(terms.get("amount")),
        )
        if isinstance(terms, dict)
        else None,
        record_url=_record_url(payload.get("record_url")),
    )


def _count(value: Any) -> int | None:
    """A non-negative integer, or None."""
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        return None
    return value


def _short_string(value: Any) -> str | None:
    """A bounded single-line string; integers become decimal strings."""
    if isinstance(value, int) and not isinstance(value, bool):
        value = str(value)
    if not isinstance(value, str) or not value:
        return None
    if len(value) > MAX_SELLER_FIELD_LENGTH or not value.isprintable():
        return None
    return value


def _record_url(value: Any) -> str | None:
    """vet402's own record link, or None for anything not on vet402.com."""
    if (
        not isinstance(value, str)
        or len(value) > MAX_RECORD_URL_LENGTH
        or not value.startswith(VET402_RECORD_URL_PREFIX)
        or not value.isprintable()
        or any(c.isspace() for c in value)
    ):
        return None
    return value
