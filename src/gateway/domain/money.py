"""Exact cost arithmetic.

Prices are decimals. Totals are integer nano-dollars, because Redis scripts compute
with doubles, which are exact only up to 2**53: about $9M in nano-dollars.
"""

from dataclasses import dataclass
from decimal import ROUND_CEILING, Decimal

from gateway.domain.chat import Usage

NANO_PER_USD = 1_000_000_000
_NANO_PER_USD_PER_MTOK = Decimal(NANO_PER_USD) / Decimal(1_000_000)


@dataclass(frozen=True, slots=True)
class Prices:
    """US dollars per million tokens."""

    input: Decimal
    cache_read: Decimal
    cache_write: Decimal
    output: Decimal


def cost_nano(usage: Usage, prices: Prices) -> int:
    """Price one attempt, rounding up once at the end."""
    per_mtok = (
        usage.input * prices.input
        + usage.cache_read * prices.cache_read
        + usage.cache_write * prices.cache_write
        + usage.output * prices.output
    )
    return int((per_mtok * _NANO_PER_USD_PER_MTOK).to_integral_value(ROUND_CEILING))


def worst_case_nano(input_tokens: int, output_tokens: int, prices: Prices) -> int:
    """Price input at its dearest rate, since caching is not known in advance."""
    dearest = max(prices.input, prices.cache_write)
    return int(
        (
            (input_tokens * dearest + output_tokens * prices.output) * _NANO_PER_USD_PER_MTOK
        ).to_integral_value(ROUND_CEILING)
    )


def usd_to_nano(usd: Decimal) -> int:
    return int((usd * NANO_PER_USD).to_integral_value(ROUND_CEILING))


def nano_to_usd(nano: int) -> Decimal:
    return Decimal(nano) / NANO_PER_USD
