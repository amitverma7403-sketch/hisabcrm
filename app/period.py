"""The All / Today / Yesterday / Tomorrow / This month / Custom filter."""
from datetime import date, timedelta
from urllib.parse import urlencode

from . import teams
from .util import now

CHOICES = [("all", "All"), ("today", "Today"), ("yesterday", "Yesterday"), ("tomorrow", "Tomorrow"),
           ("month", "This month"), ("custom", "Custom")]


def valid(text) -> str:
    try:
        return date.fromisoformat(str(text or "")).isoformat()
    except ValueError:
        return ""


class Period:
    def __init__(self, request, default="all", download=False):
        query = request.query_params
        self.path = request.url.path
        self.default = default
        # everything else in the address (view, search, member…) is kept when the date changes
        self.keep = {k: v for k, v in query.items() if k not in ("period", "from", "to", "page_no", "msg", "err")}
        self.key = query.get("period", default)
        if self.key not in dict(CHOICES):
            self.key = default
        today = now().date()
        self.start, self.end = "0000-00-00", "9999-99-99"
        if self.key in ("today", "yesterday", "tomorrow"):
            step = {"today": 0, "yesterday": -1, "tomorrow": 1}[self.key]
            self.start = self.end = (today + timedelta(days=step)).isoformat()
        elif self.key == "month":
            self.start = today.isoformat()[:8] + "01"
            self.end = today.isoformat()[:8] + "31"
        elif self.key == "custom":
            first, last = valid(query.get("from")), valid(query.get("to"))
            first, last = first or last or today.isoformat(), last or first or today.isoformat()
            self.start, self.end = min(first, last), max(first, last)
        # free plan: only the last 90 days can be seen (Pro sees everything)
        self.cutoff = teams.history_cutoff(download)
        if self.cutoff:
            self.start = max(self.start, self.cutoff)

    @property
    def active(self) -> bool:
        return self.key != "all"

    @property
    def params(self) -> dict:
        """What to add to another link so it shows the same dates."""
        if self.key == self.default:
            return {}
        if self.key == "custom":
            return {"period": "custom", "from": self.start, "to": self.end}
        return {"period": self.key}

    @property
    def query(self) -> str:
        return urlencode(self.params)

    @property
    def label(self) -> str:
        if self.key != "custom":
            return dict(CHOICES)[self.key]
        show = lambda d: date.fromisoformat(d).strftime("%d %b %Y")
        return show(self.start) if self.start == self.end else f"{show(self.start)} to {show(self.end)}"

    @property
    def chips(self) -> list:
        found = []
        for key, label in CHOICES:
            extra = {} if key == self.default else {"period": key}
            query = urlencode({**self.keep, **extra})
            found.append((key, label, self.path + ("?" + query if query else "")))
        return found
