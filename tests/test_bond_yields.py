"""get_bond_yields must not report a failed fetch as an empty success.

In December 2026 doviz.com changed its bond page. The provider logged three failures and
the tool answered successfully with no yields in it.
"""
from unittest.mock import patch

import pytest
from fastmcp import Client

from unified_mcp_server import app


class _Bond:
    failing: set = set()

    def __init__(self, maturity):
        if maturity in self.failing:
            raise RuntimeError("Bond table not found on page")
        self.yield_rate = {"2Y": 41.59, "5Y": 39.45, "10Y": 37.62}[maturity]
        self.yield_decimal = self.yield_rate / 100
        self.change_pct = 0.08


async def _call(failing=()):
    bond = type("Bond", (_Bond,), {"failing": set(failing)})
    with patch("providers.borsapy_bond_provider.bp.Bond", bond):
        async with Client(app) as client:
            return (await client.call_tool("get_bond_yields", {})).content[0].text


async def test_yields_and_risk_free_rate_are_returned():
    text = await _call()
    assert "41.59" in text and "37.62" in text
    assert "risk_free_rate: 0.38" in text or "risk_free_rate: 0.3762" in text


async def test_a_total_failure_is_an_error():
    with pytest.raises(Exception, match="Bond table not found"):
        await _call(failing=("2Y", "5Y", "10Y"))


async def test_a_partial_failure_is_mentioned():
    text = await _call(failing=("10Y",))
    assert "41.59" in text
    assert "10Y: Bond table not found" in text
