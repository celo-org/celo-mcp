"""x402 facilitator endpoints, keyed by network.

Celo runs one facilitator per network. The service never pays through them; it
only reads their ``/supported`` list to tell an agent which assets a seller on
Celo can be paid in and how many decimals each has.
"""

MAINNET = "mainnet"
TESTNET = "testnet"

FACILITATOR_URLS = {
    MAINNET: "https://api.x402.celo.org",
    TESTNET: "https://api.x402.sepolia.celo.org",
}

# vet402, a third-party catalog of paid x402 purchases, read by
# check_x402_seller. One key-less GET; a record link is passed through only
# when it points back at vet402.
VET402_CHECK_URL = "https://vet402.com/api/v1/check"
VET402_RECORD_URL_PREFIX = "https://vet402.com/"

# How each network appears in a payment offer: CAIP-2 in x402 v2, a bare name
# in v1. Both forms show up in the facilitator's own /supported list.
NETWORK_IDS = {
    MAINNET: ("eip155:42220", "celo"),
    TESTNET: ("eip155:11142220", "celo-sepolia"),
}

_ALIASES = {
    "mainnet": MAINNET,
    "celo": MAINNET,
    "testnet": TESTNET,
    "celo-sepolia": TESTNET,
    "sepolia": TESTNET,
}


def normalize_network(network: str) -> str:
    """Map a user-facing network name onto mainnet or testnet."""
    try:
        return _ALIASES[network.lower()]
    except KeyError:
        raise ValueError(
            f"Unsupported x402 network: {network}. Use one of "
            f"{', '.join(FACILITATOR_URLS)}."
        ) from None


def get_facilitator_url(network: str = MAINNET) -> str:
    """Base URL of the Celo x402 facilitator for a network."""
    return FACILITATOR_URLS[normalize_network(network)]


def network_for_offer(offer_network: str) -> str | None:
    """Which Celo facilitator, if any, serves the network named in an offer."""
    for name, ids in NETWORK_IDS.items():
        if offer_network.lower() in ids:
            return name
    return None
