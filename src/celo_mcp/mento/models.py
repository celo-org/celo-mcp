"""Mento exchange data models."""

from pydantic import BaseModel, Field


class MentoQuote(BaseModel):
    """A read-only swap quote from the on-chain Mento Broker.

    Raw amounts are decimal strings because token amounts routinely exceed
    2^53. When ``available`` is false every quote field is null and ``reason``
    says why: no Broker on this network, or no single Mento exchange that
    lists both tokens.
    """

    network: str = Field(..., description="Network the quote was read from")
    available: bool = Field(..., description="Whether Mento quoted this pair")
    reason: str | None = Field(None, description="Why no quote is available")

    token_in: str = Field(..., description="Address of the token sold")
    token_in_symbol: str | None = Field(None, description="Symbol of the token sold")
    token_in_decimals: int = Field(..., description="Decimals of the token sold")
    token_out: str = Field(..., description="Address of the token bought")
    token_out_symbol: str | None = Field(None, description="Symbol of the token bought")
    token_out_decimals: int = Field(..., description="Decimals of the token bought")

    amount_in: str = Field(..., description="Amount sold, raw (smallest unit)")
    amount_in_formatted: str = Field(..., description="Amount sold, human-readable")
    amount_out: str | None = Field(None, description="Amount bought, raw")
    amount_out_formatted: str | None = Field(
        None, description="Amount bought, human-readable"
    )
    rate: str | None = Field(
        None, description="Implied price: units of token_out per 1 token_in"
    )

    broker: str | None = Field(None, description="Mento Broker address, from Registry")
    exchange_provider: str | None = Field(
        None, description="Exchange provider (BiPoolManager) that holds the pair"
    )
    exchange_id: str | None = Field(None, description="Mento exchange id, 0x hex")
