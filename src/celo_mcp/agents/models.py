"""Data models for ERC-8004 agent identity and reputation reads."""

from typing import Any

from pydantic import BaseModel, Field


class AgentIdentity(BaseModel):
    """An agent's registration in the ERC-8004 Identity Registry."""

    agent_id: str = Field(..., description="Agent id (ERC-721 token id) as a string")
    network: str = Field(..., description="Network the registry was read on")
    registry_address: str = Field(..., description="Identity Registry address")
    owner: str = Field(..., description="Address that owns the agent token")
    agent_wallet: str | None = Field(
        None,
        description=(
            "Wallet the agent receives payments at, or null when the registry "
            "holds the zero address (no wallet set)."
        ),
    )
    agent_uri: str | None = Field(
        None,
        description=(
            "The agent's registration URI (tokenURI), or null when the "
            "registry returns an empty string."
        ),
    )
    registration: dict[str, Any] | None = Field(
        None,
        description=(
            "The registration JSON fetched from agent_uri. Only https:// URIs "
            "on public hosts and ipfs:// URIs (through the configured gateway) "
            "are fetched, without following redirects; null otherwise or when "
            "the fetch failed."
        ),
    )
    registration_error: str | None = Field(
        None,
        description="Why registration is null when agent_uri is set",
    )


class FeedbackEntry(BaseModel):
    """One piece of feedback a client left for an agent."""

    client: str = Field(..., description="Address that gave the feedback")
    feedback_index: int | str = Field(
        ..., description="The client's feedback index for this agent"
    )
    value: int | str = Field(
        ..., description="Raw feedback value; a string when above 2^53"
    )
    value_decimals: int = Field(..., description="Decimals of value")
    value_formatted: str = Field(
        ..., description="value divided by 10**value_decimals, as a decimal string"
    )
    tag1: str = Field("", description="First tag, empty when unset")
    tag2: str = Field("", description="Second tag, empty when unset")
    revoked: bool = Field(..., description="Whether the client revoked it")


class AgentReputation(BaseModel):
    """Feedback summary for an agent from the ERC-8004 Reputation Registry."""

    agent_id: str = Field(..., description="Agent id as a string")
    network: str = Field(..., description="Network the registry was read on")
    registry_address: str = Field(..., description="Reputation Registry address")
    tag1: str = Field("", description="tag1 filter applied, empty for none")
    tag2: str = Field("", description="tag2 filter applied, empty for none")
    clients: list[str] = Field(
        default_factory=list,
        description="Every address that has given this agent feedback",
    )
    feedback_count: int | str = Field(
        0, description="Number of feedback entries matching the tag filters"
    )
    summary_value: int | str | None = Field(
        None,
        description=(
            "Average feedback value as returned by getSummary, scaled by "
            "summary_value_decimals; a string when above 2^53, null when "
            "there are no clients"
        ),
    )
    summary_value_decimals: int | None = Field(
        None, description="Decimals of summary_value, null when there are no clients"
    )
    summary_value_formatted: str | None = Field(
        None,
        description=(
            "The average feedback value: summary_value divided by "
            "10**summary_value_decimals, as a decimal string; null when there "
            "are no clients"
        ),
    )
    feedback: list[FeedbackEntry] = Field(
        default_factory=list,
        description="Feedback entries matching the tag filters, revoked ones excluded",
    )
