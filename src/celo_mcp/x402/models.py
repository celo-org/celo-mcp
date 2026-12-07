"""Data models for x402 discovery.

Offers and facilitator kinds are normalised into these shapes from the wire
formats of x402 v1 and v2, so a client sees one model whichever version the
seller speaks. Fields the protocol may add later are kept in ``extra``.
"""

from typing import Any, Literal

from pydantic import BaseModel, Field


class X402Asset(BaseModel):
    """A token the facilitator settles payments in."""

    address: str = Field(..., description="ERC-20 contract address")
    symbol: str | None = Field(None, description="Token symbol, e.g. USDC")
    decimals: int | None = Field(None, description="Token decimals")
    name: str | None = Field(None, description="EIP-712 domain name of the token")
    version: str | None = Field(None, description="EIP-712 domain version of the token")
    asset_transfer_method: str | None = Field(
        None,
        description="How the facilitator moves the token: eip3009 or permit2",
    )


class X402Kind(BaseModel):
    """One (version, scheme, network) combination the facilitator supports."""

    x402_version: int | None = Field(None, description="x402 protocol version")
    scheme: str = Field(..., description="Payment scheme, e.g. exact or upto")
    network: str = Field(
        ..., description="Network id: CAIP-2 (eip155:42220) in v2, a name in v1"
    )
    extensions: list[str] = Field(
        default_factory=list,
        description="Protocol extensions this kind supports",
    )
    default_asset: X402Asset | None = Field(
        None, description="Asset a seller gets when it does not name one"
    )
    supported_assets: list[X402Asset] = Field(
        default_factory=list, description="Assets sellers can price in"
    )
    facilitator_address: str | None = Field(
        None, description="Facilitator signer address, where the kind reports one"
    )
    extra: dict[str, Any] = Field(
        default_factory=dict,
        description=(
            "The kind's raw extra object, for fields not modelled here. "
            "Dropped (empty) when it exceeds the size cap; see error."
        ),
    )
    error: str | None = Field(
        None, description="Set when part of the kind was dropped, and why"
    )


class X402FacilitatorSupport(BaseModel):
    """What the Celo x402 facilitator will settle on one network."""

    network: str = Field(..., description="mainnet or testnet")
    facilitator_url: str = Field(..., description="URL the list was read from")
    kinds: list[X402Kind] = Field(
        default_factory=list, description="Supported scheme/network combinations"
    )
    extensions: list[str] = Field(
        default_factory=list, description="Extensions advertised at the top level"
    )
    signers: dict[str, list[str]] = Field(
        default_factory=dict,
        description="Facilitator signer addresses by network id",
    )


class X402Offer(BaseModel):
    """One way a seller accepts payment for a resource."""

    scheme: str = Field(..., description="Payment scheme, e.g. exact")
    network: str = Field(..., description="Network id as the seller stated it")
    pay_to: str | None = Field(None, description="Address the payment goes to")
    asset: str | None = Field(None, description="ERC-20 contract address")
    amount: str | None = Field(
        None,
        description=(
            "Price in the asset's atomic units, as a decimal string "
            "(v2 amount, v1 maxAmountRequired)"
        ),
    )
    amount_formatted: str | None = Field(
        None,
        description=(
            "Price in whole tokens, using the decimals from the facilitator's "
            "asset list. Null when the asset or network is not one the Celo "
            "facilitator knows."
        ),
    )
    asset_symbol: str | None = Field(
        None, description="Symbol from the facilitator's asset list, if matched"
    )
    asset_decimals: int | None = Field(
        None, description="Decimals from the facilitator's asset list, if matched"
    )
    max_timeout_seconds: int | None = Field(
        None, description="How long the seller holds the offer open"
    )
    resource: str | None = Field(None, description="URL of the paid resource")
    description: str | None = Field(
        None, description="Seller's description of the resource"
    )
    mime_type: str | None = Field(None, description="Content type of the resource")
    extra: dict[str, Any] = Field(
        default_factory=dict,
        description=(
            "Scheme-specific data, e.g. the asset's EIP-712 name and version "
            "and the assetTransferMethod. Dropped (empty) when it exceeds the "
            "size cap; see error."
        ),
    )
    error: str | None = Field(
        None, description="Set when part of the offer was dropped, and why"
    )


class X402PaymentRequirements(BaseModel):
    """What a URL asked for when requested without payment."""

    url: str = Field(..., description="URL that was requested")
    method: str = Field(..., description="HTTP method used")
    status_code: int = Field(..., description="HTTP status the server returned")
    is_x402: bool = Field(
        ...,
        description=(
            "Whether the server answered 402 with at least one decodable x402 offer"
        ),
    )
    x402_version: int | None = Field(None, description="x402 protocol version")
    resource: str | None = Field(None, description="URL of the paid resource")
    description: str | None = Field(
        None, description="Seller's description of the resource"
    )
    mime_type: str | None = Field(None, description="Content type of the resource")
    offers: list[X402Offer] = Field(
        default_factory=list, description="Ways the seller accepts payment"
    )
    error: str | None = Field(
        None,
        description=(
            "Set when the response was a 402 whose payment terms could not be "
            "decoded or had no usable offer, when some offers were skipped, or "
            "when the seller included an error message"
        ),
    )


class X402SellerDelivery(BaseModel):
    """vet402's count of its own paid attempts on a URL."""

    paid_attempts: int | None = Field(
        None, description="Paid attempts vet402 made in the window"
    )
    delivered: int | None = Field(
        None, description="Attempts where the payment settled and content came back"
    )
    settled_not_delivered: int | None = Field(
        None, description="Attempts where the payment settled but no content came back"
    )
    window_days: int | None = Field(None, description="Length of the window in days")
    last_attempt_at: str | None = Field(
        None, description="ISO 8601 time of the last paid attempt"
    )


class X402SellerTerms(BaseModel):
    """The terms vet402 actually paid on its last verified purchase."""

    network: str | None = Field(None, description="Network id, e.g. eip155:42220")
    pay_to: str | None = Field(None, description="Address the payment went to")
    asset: str | None = Field(None, description="ERC-20 contract address")
    amount: str | None = Field(
        None, description="Price in the asset's atomic units, as a decimal string"
    )


class X402SellerRecord(BaseModel):
    """vet402's record for an x402 URL, reduced to a fixed set of fields.

    Only the fields below are read from vet402's response; everything else it
    sends (free text, links, offers) is dropped before it reaches the agent.
    """

    status: Literal["allow", "warn", "block", "unknown"] = Field(
        ...,
        description=(
            "allow, warn or block as vet402 recommends; unknown when vet402 "
            "has not paid this URL. unknown says nothing about the seller."
        ),
    )
    not_in_catalog: bool = Field(
        ..., description="True when the URL is in none of the catalogs vet402 reads"
    )
    reason_codes: list[str] = Field(
        default_factory=list,
        description="Short machine codes behind the status, e.g. l1_delivered",
    )
    delivery: X402SellerDelivery | None = Field(
        None, description="vet402's paid attempts on this URL"
    )
    verified_terms: X402SellerTerms | None = Field(
        None,
        description=(
            "Terms vet402 paid; compare with get_x402_payment_requirements "
            "before paying"
        ),
    )
    record_url: str | None = Field(
        None, description="The public record on vet402.com, when there is one"
    )
