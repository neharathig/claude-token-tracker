"""The things a device limit is made of. The policy gist stores them as plain dicts."""
from dataclasses import dataclass, field

DEFAULT_PERCENT = 30
DEFAULT_MARGIN  = 5   # warn this many percentage points before a limit


@dataclass(frozen=True)
class Window:
    """One of Claude's usage windows."""
    key: str          # name in the policy and reports
    label: str        # name shown to people
    seconds: int
    pct_field: str    # field in rate_state.json with the account-wide percentage
    reset_field: str  # field in rate_state.json with the reset time


FIVE_HOUR = Window("h5", "5-hour", 5 * 3600, "official_pct", "resets_at")
WEEKLY    = Window("d7", "weekly", 7 * 86400, "seven_day_pct", "seven_day_resets_at")
WINDOWS   = (FIVE_HOUR, WEEKLY)


@dataclass
class Limit:
    """A device's share of the account limit for one window."""
    on: bool = False
    percent: float = DEFAULT_PERCENT

    @classmethod
    def from_dict(cls, data):
        data = data or {}
        return cls(bool(data.get("on")), data.get("limit", DEFAULT_PERCENT))

    def to_dict(self):
        return {"on": self.on, "limit": self.percent}

    def status(self, used, margin):
        """'off', 'ok', 'warning' or 'blocked' for `used` percent of the account."""
        if not self.on:
            return "off"
        if used >= self.percent:
            return "blocked"
        if used >= self.percent - margin:
            return "warning"
        return "ok"


@dataclass
class Device:
    name: str
    os: str = ""
    admin: bool = False
    limits: dict = field(default_factory=lambda: {w.key: Limit() for w in WINDOWS})

    @classmethod
    def from_dict(cls, data):
        return cls(data.get("name", ""), data.get("os", ""), bool(data.get("admin")),
                   {w.key: Limit.from_dict(data.get(w.key)) for w in WINDOWS})

    def to_dict(self):
        return {"name": self.name, "os": self.os, "admin": self.admin,
                **{key: limit.to_dict() for key, limit in self.limits.items()}}
