from decimal import Decimal

from gateway.domain.chat import Usage
from gateway.domain.money import Prices, cost_nano, nano_to_usd, usd_to_nano, worst_case_nano

PRICES = Prices(Decimal("2.00"), Decimal("0.20"), Decimal("2.50"), Decimal("10.00"))


def test_each_kind_of_token_has_its_own_price() -> None:
    million = 1_000_000
    usage = Usage(input=million, cache_read=million, cache_write=million, output=million)
    assert nano_to_usd(cost_nano(usage, PRICES)) == Decimal("14.70")


def test_fractions_of_a_nano_dollar_round_up() -> None:
    prices = Prices(Decimal("0.0001"), Decimal(0), Decimal(0), Decimal(0))
    assert cost_nano(Usage(input=1), prices) == 1


def test_worst_case_covers_the_dearest_input_price() -> None:
    worst = worst_case_nano(1000, 500, PRICES)
    assert worst == cost_nano(Usage(cache_write=1000, output=500), PRICES)
    assert worst >= cost_nano(Usage(input=1000, output=500), PRICES)


def test_dollars_convert_exactly() -> None:
    assert usd_to_nano(Decimal("0.1")) == 100_000_000
