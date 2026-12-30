"""Who is calling, and what they may do."""

from dataclasses import dataclass

ALL_ROUTES = "*"


@dataclass(frozen=True, slots=True)
class Team:
    id: str
    name: str
    requests_per_minute: int
    tokens_per_minute: int
    monthly_budget_nano: int
    allowed_routes: frozenset[str]

    def may_use(self, route: str) -> bool:
        return ALL_ROUTES in self.allowed_routes or route in self.allowed_routes


@dataclass(frozen=True, slots=True)
class Principal:
    key_id: str
    team: Team
