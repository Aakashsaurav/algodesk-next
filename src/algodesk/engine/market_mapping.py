"""Single-source mapping from InstrumentId (exchange, segment) to market session keys.

Bridges structured InstrumentId segments (EQ, FUT, OPT, IDX, COM, CDS, etc.)
to the market-hours parameter registry and exchange calendar segments
(eq, fno, cds, com).
"""

from __future__ import annotations

from algodesk.api.market import InstrumentId, parse_id

# Every segment parse_id / Instrument can produce.
KNOWN_SEGMENTS: frozenset[str] = frozenset(
    {
        "EQ",
        "EQUITY",
        "FUT",
        "FUTURE",
        "OPT",
        "OPTION",
        "IDX",
        "INDEX",
        "COM",
        "CDS",
        "FNO",
    }
)

# Maps (EXCHANGE, SEGMENT) -> calendar/registry segment name, or None when that
# exchange has no market for that segment (explicit "no market" decision).
_SEGMENT_TO_MARKET: dict[tuple[str, str], str | None] = {
    # NSE
    ("NSE", "EQ"): "eq",
    ("NSE", "EQUITY"): "eq",
    ("NSE", "IDX"): "eq",
    ("NSE", "INDEX"): "eq",
    ("NSE", "FUT"): "fno",
    ("NSE", "FUTURE"): "fno",
    ("NSE", "OPT"): "fno",
    ("NSE", "OPTION"): "fno",
    ("NSE", "FNO"): "fno",
    ("NSE", "CDS"): "cds",
    ("NSE", "COM"): None,
    # BSE
    ("BSE", "EQ"): "eq",
    ("BSE", "EQUITY"): "eq",
    ("BSE", "IDX"): "eq",
    ("BSE", "INDEX"): "eq",
    ("BSE", "FUT"): "fno",
    ("BSE", "FUTURE"): "fno",
    ("BSE", "OPT"): "fno",
    ("BSE", "OPTION"): "fno",
    ("BSE", "FNO"): "fno",
    ("BSE", "CDS"): "cds",
    ("BSE", "COM"): None,
    # MCX
    ("MCX", "COM"): "com",
    ("MCX", "FUT"): "com",
    ("MCX", "FUTURE"): "com",
    ("MCX", "OPT"): "com",
    ("MCX", "OPTION"): "com",
    ("MCX", "FNO"): "com",
    ("MCX", "EQ"): None,
    ("MCX", "EQUITY"): None,
    ("MCX", "IDX"): None,
    ("MCX", "INDEX"): None,
    ("MCX", "CDS"): None,
}


def resolve_market_segment(exchange: str, segment: str) -> str | None:
    """Map an exchange and instrument segment to a calendar/registry segment.

    Returns ``None`` when the (exchange, segment) pair has no market.
    """
    key = (exchange.strip().upper(), segment.strip().upper())
    return _SEGMENT_TO_MARKET.get(key)


def market_param_prefix(exchange: str, segment: str) -> str | None:
    """Return the parameter registry prefix ``market.<exch>.<seg>`` or ``None``."""
    exch = exchange.strip().lower()
    seg = resolve_market_segment(exch, segment)
    if seg is None:
        return None
    return f"market.{exch}.{seg}"


def resolve_instrument_market(instrument: InstrumentId | str) -> tuple[str, str | None]:
    """Parse *instrument* and return ``(EXCHANGE, mapped_segment_or_None)``."""
    parts = parse_id(instrument)
    return parts.exchange, resolve_market_segment(parts.exchange, parts.segment)
